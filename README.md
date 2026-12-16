# Browser Bots — Local Visual Frontend & Web3 QA Harness

Minimal single-node Kubernetes harness for local visual frontend and Web3 dApp
QA: **one** llama.cpp server (Qwen4-35B-A3B with vision) tensor-split across
**all available GPUs**, **one Chromium bot per LLM slot** (4 by default), and
**one OpenCode V2 worktree per bot**.

```text
                 single-node k3s (host)
  ┌──────────────────────────────────────────────────────────────────┐
  │  llm-inference namespace                                         │
  │  Deployment/llamacpp-qwen4  ── NodePort 30080 ──► 127.0.0.1:30080 │
  │    all GPUs (equal tensor split), 4 slots × 128K, q8_0 KV        │
  │    PLE table in host RAM (locked), no speculative decoding       │
  │                                                                  │
  │  qa-browsers namespace                                           │
  │  StatefulSet/chromium (replicas = BOTS = 4)                      │
  │    chromium-0..3 : Chromium + Selkies live GUI, CDP on loopback  │
  │    NetworkPolicy: deny-all ingress, DNS + public egress only     │
  └───────────────▲──────────────────────────────▲──────────────────┘
                  │ kubectl port-forward         │
        host loopback: CDP 9220..9223   GUI https 3010..3013
                  │                              │
        .worktrees/qa-0..3  (OpenCode V2 agents + Playwright MCP)
```

## Requirements

- Single-node Kubernetes/k3s with a NetworkPolicy-enforcing CNI (k3s kube-router, Calico, or Cilium).
- AMD GPUs exposed as `amd.com/gpu` (or raw `/dev/kfd` + `/dev/dri` with a customized pod spec).
- Python 3.10+ with PyYAML; `kubectl`; `hf` (or `huggingface-cli`) for model download; optional Node 22+ for CDP probes and OpenCode V2 + `npx` for agents/MCP.
- Disk for the configured model (~62 GB for the default `UD-Q8_K_XL` + `mmproj-BF16.gguf`) and roughly 24 GiB free VRAM per GPU across all cards.

## Quickstart

```bash
./bb init-host                 # detects GPU_COUNT + node IP -> gitignored config/host.env
./bb config                    # effective config + derived devices/slots/ports + sources
./bb preflight                 # environment gate (fails if GPUs mismatch or model missing)
./bb models download           # configured quant + mmproj into HOST_DATA_ROOT/.models (~62 GB)
./bb render                    # validate guardrails + write .render/manifests.yaml
./bb deploy                    # apply manifests + wait for rollouts
./bb fleet up                  # loopback port-forwards: CDP 9220..9223, GUI 3010..3013
./bb worktrees                 # .worktrees/qa-0..3 with slot opencode.jsonc + agents + skill
```

Live GUI takeover for each slot: `https://127.0.0.1:3010` through `https://127.0.0.1:3013`.
OpenCode worktrees are under `.worktrees/qa-0` .. `.worktrees/qa-3`; validate
project config and agents from a worktree with a private server:

```bash
cd .worktrees/qa-0
opencode --standalone debug config
opencode --standalone debug agents
```

## Configuration

The public repo ships one generic config (`config/defaults.env`) plus a
documented host template (`config/host.env.example`). Machine-specific
specializations are **gitignored**: `config/host.env` (any generic override plus
host-only `GPU_COUNT`, `HOST_DATA_ROOT`, `HOST_LAN_IP`, optional
`LOCAL_APP_PORTS`) and `.state/tuned.env` (auto-tune winner). See
[`config/README.md`](config/README.md) for every key, derivation formulas,
precedence and porting examples (for example a 2-GPU / 2-bot host with 64K
slots and different ports).

Everything else is derived: `GPU_COUNT` drives `--device`, `--tensor-split`,
`--mmproj-device` and `amd.com/gpu`; `BOTS` drives Chromium replicas, llama
`--parallel`, `--ctx-size = BOTS × SLOT_CTX`, slot ports, and worktrees.

## Slots and ports (defaults)

| Slot | Chromium pod | Host CDP (Playwright MCP) | Live GUI (Selkies) | Worktree | LLM endpoint |
|---|---|---|---|---|---|
| 0 | `chromium-0` | `http://127.0.0.1:9220` | `https://127.0.0.1:3010` | `.worktrees/qa-0` | `http://127.0.0.1:30080/v1` |
| 1 | `chromium-1` | `http://127.0.0.1:9221` | `https://127.0.0.1:3011` | `.worktrees/qa-1` | `http://127.0.0.1:30080/v1` |
| 2 | `chromium-2` | `http://127.0.0.1:9222` | `https://127.0.0.1:3012` | `.worktrees/qa-2` | `http://127.0.0.1:30080/v1` |
| 3 | `chromium-3` | `http://127.0.0.1:9223` | `https://127.0.0.1:3013` | `.worktrees/qa-3` | `http://127.0.0.1:30080/v1` |

## OpenCode agents, skill and prompting

- `agent/AGENTS.md` — concise shared contract copied to each worktree root:
  tool routing (`playwright_*` for DOM/interaction, `chrome-devtools_*` only via
  `perf-debugger`), evidence rules, at most 4 screenshots, testnet-only chain
  guardrail, human-takeover protocol, loop discipline.
- `.opencode/agents/web3-visual-qa.md` — primary agent (`steps: 50`, model
  variant `#low`, denies `edit`/`shell`/`chrome-devtools_*`, allows only the
  `perf-debugger` subagent) with a structured operating loop, visual QA
  checklist, delegation brief template and report schema.
- `.opencode/agents/perf-debugger.md` — read-only subagent (`steps: 25`, model
  variant `#low`, `chrome-devtools_*` + `read` only) for traces, Core Web
  Vitals, heap and CDP network diagnosis on the same Chromium.
- `.opencode/skills/web3-wallet-mv3/SKILL.md` — auto-discovered wallet playbook
  (popup discovery via `browser_tabs`, direct extension pages, unlock,
  chain/network/EVM-vs-Solana checks, approval checklist, MetaMask re-lock
  recovery, failure table, reset via `./bb fleet reset <slot>`).

Escalate reasoning depth for deep investigations with the model variant
override `local-rocm/qwen4-35b-a3b#high` (never `medium`; the Qwen4 template
rejects it). Headless runs:

```bash
opencode run --format json --agent web3-visual-qa "Smoke test: open data:text/html,<title>ok</title> and report the title"
```

## Tests and auto-tune

```bash
./bb test static                          # offline: unit tests + static checks + tune check/dry-run
./bb preflight                            # environment gate (--strict fails on WARN)
./bb test live                            # live LLM, browsers, isolation, fleet, OpenCode suites
./bb test live --suite llm                # one suite: llm|browsers|isolation|fleet|opencode
./bb test live --deep                     # optional long-context / MCP / headless OpenCode checks
./bb tune check && ./bb tune dry-run      # offline auto-tune validation and candidate plan
./bb tune run                             # live coordinate-descent tuning -> .state/tuned.env + reports
./bb tune restore                         # remove tuned env, re-apply and verify baseline
```

Auto-tune changes only four guardrailed tunables (`THREADS`, `THREADS_HTTP`,
`CACHE_RAM_MB`, `REASONING_BUDGET`); everything else is pinned and validated by
`lib/guardrails.py`. Results live in gitignored `.state/tuned.env` and
`.state/tune/{runs.jsonl,latest.json,report.md}`.

## Operations

```bash
./bb status                    # stack resources + fleet status
./bb extensions verify         # verify operator-supplied extensions + lock file
./bb fleet status
./bb fleet reset 3             # delete/recreate chromium-3, wait Ready + CDP reconnect
./bb fleet down                # stop supervisors, no orphan port-forwards
./bb gpu-clock status          # DPM level + sclk per card (root required for high/auto)
./bb delete                    # delete only this stack and its namespaces
```

Host data (`HOST_DATA_ROOT/.models`, `.extensions`, `.browser-golden-profile`)
lives outside the repository. Extensions are operator-supplied, version-pinned
and SHA-256-verified via `${EXT_ROOT}/extensions.lock.json`; the golden profile
must contain only a disposable testnet wallet vault.

## Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| `missing config/host.env` | fresh clone | `./bb init-host` |
| Preflight GPU count mismatch | host has more/fewer GPUs than `GPU_COUNT` | `./bb init-host --force` |
| Model files missing/small | weights not downloaded | `./bb models download` |
| `VmLck: 0 kB` in llama pod | `IPC_LOCK` capability denied | keep `IPC_LOCK` + `--lazy-mode mlock`; documented fallback `--lazy-mode on` |
| HTTP 400 from chat | `reasoning_effort: "medium"` | use `low`, `high`, `xhigh`, or `off` |
| Browser pod CrashLoop | `runAsNonRoot: true` or missing s6 capabilities | keep baseline securityContext |
| Playwright MCP cannot connect | port-forward missing or wrong slot | `./bb fleet status`, `./bb fleet up` |
| Extension missing | extensions/lock not supplied or wrong image | `./bb extensions verify`; use the bundled unbranded Chromium image |
| Isolation test fails | CNI does not enforce NetworkPolicy | fix CNI before running QA |
| `opencode debug agents` misses custom agents | shared service has stale project state | use `opencode --standalone debug agents`; `opencode reload` |
| Noisy auto-tune or low clocks | host busy or DPM not `high` | run idle; `./bb gpu-clock status`; `sudo ./bb gpu-clock high` |
| NodePort busy | another stack uses `NODE_PORT` | free it or override `NODE_PORT` in `config/host.env` |

## Non-goals

Multiple LLM pods or overlays, second NodePorts, more bots than LLM slots,
speculative decoding / MTP, a GUI-grounding sidecar, router/WebUI, or modifying
external host manifests. See `docs/plan.md`, `docs/guidelines.md` and
`docs/tests-autotune.md` for the full contract.
