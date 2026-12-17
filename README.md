# Browser Bots — Live Browser QA Harness

[![CI](https://github.com/Okm165/browser-bots/actions/workflows/ci.yml/badge.svg)](https://github.com/Okm165/browser-bots/actions/workflows/ci.yml)

Minimal single-node Kubernetes harness for live browser QA: **one** llama.cpp
server (Qwen4-35B-A3B vision, all GPUs, 4 slots x 128K), **four** isolated
Chromium + Selkies GUI pods, and **one generated OpenCode V2 project per slot**.
It is task-agnostic — visual QA, multi-step exploration, performance triage,
regression recording, and long-horizon missions — with optional Web3 wallet and
dApp coverage. Browser data stays inside the pods; host slot dirs hold only
generated OpenCode config, agents and skills (no git worktrees). `bin/bb.py` is
the CLI entrypoint.

## Contents

- [Requirements](#requirements)
- [Quickstart](#quickstart)
- [Repository layout](#repository-layout)
- [Use with OpenCode](#use-with-opencode)
- [Live workflow](#live-workflow)
- [Example prompts](#example-prompts)
- [Configuration and scope](#configuration-and-scope)
- [Operations](#operations)
- [Tests](#tests)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Requirements

- Single-node k8s/k3s with NetworkPolicy enforcement (k3s kube-router, Calico,
  or Cilium).
- AMD GPUs exposed as `amd.com/gpu` (4 default), ~24 GiB VRAM per GPU.
- Python 3.10+ with PyYAML (`python3 -m pip install -r requirements.txt`),
  `kubectl`, `hf` (or `huggingface-cli`), Node 22+ with `npx`, and OpenCode V2
  (verified v2.4.1) on `PATH`; `just` is optional for the shortcut recipes.
- ~62 GB disk for the default `UD-Q8_K_XL` model plus `mmproj-BF16.gguf`.

## Quickstart

Fresh clone, from the repository root — one command:

```bash
./bin/bb.py up --download-models
```

It auto-detects host values (`config/host.env`) if missing, verifies/downloads
the quant + vision projector (~62 GB, skipped when complete), runs preflight,
deploys and waits for rollouts, brings up the CDP/GUI fleet, generates
`.state/slots/qa-0..3`, and prints the live desktop URLs + OpenCode command.
Later starts/repairs are just `./bin/bb.py up` (idempotent). The `justfile` wraps
the common flows (`just --list` shows all recipes):

- `just setup` — from-scratch setup: deps, host config, deploy, fleet, slots, tests
- `just build` / `just test` — regenerate slots + lint + render / static tests
- `just roll` — clean, rebuild, deploy, recreate all pods, verify health
- `just clean` — remove `.state`, `.render`, and Python caches

Selective service control: `just llm up|down|restart|status` (free the GPUs with
`just llm-down`), `just browsers up|down|restart|status` (Chromium pods + fleet),
`just fleet up|down|status`, and `just stack up|down|status` for both together.
Shorthands: `llm-up`, `llm-down`, `browsers-up`, `browsers-down`, `fleet-up`,
`fleet-down`, `stack-up`, `stack-down`.

Individual commands remain available when needed: `./bin/bb.py init-host`,
`./bin/bb.py models download`, `./bin/bb.py config` (effective config +
derivations), `./bin/bb.py preflight`, `./bin/bb.py render`,
`./bin/bb.py deploy`, `./bin/bb.py fleet up`, `./bin/bb.py slots`,
`./bin/bb.py status`. `config` and `slots` work offline before `init-host`
using `host.env.example` (with a warning).

Open a live desktop in your browser (HTTPS, self-signed cert — accept warning):

| Slot | OpenCode project dir | Live GUI | CDP (MCP) |
|---|---|---|---|
| 0 | `.state/slots/qa-0` | `https://127.0.0.1:3010` | `http://127.0.0.1:9220` |
| 1 | `.state/slots/qa-1` | `https://127.0.0.1:3011` | `http://127.0.0.1:9221` |
| 2 | `.state/slots/qa-2` | `https://127.0.0.1:3012` | `http://127.0.0.1:9222` |
| 3 | `.state/slots/qa-3` | `https://127.0.0.1:3013` | `http://127.0.0.1:9223` |

All slots use the local LLM at `http://127.0.0.1:30080/v1` (alias
`qwen4-35b-a3b`). `./bin/bb.py fleet status` should report `4/4 slots healthy`.

## Repository layout

| Path | Purpose |
|---|---|
| `bin/bb.py` | CLI entrypoint (config, render, deploy, fleet, slots, tests) |
| `agent/` | OpenCode templates: agents, skills, capabilities, `AGENTS.md`, `opencode.jsonc` |
| `lib/` | Config, manifests, fleet supervisors, `qa_sidecar.py` MCP server, checks |
| `tools/` | `mission.py` long-horizon supervisor, `check_capabilities.py` prompt linter |
| `config/` | `defaults.env`, `host.env.example`, configuration guide |
| `justfile` | Shortcut recipes for clean/build/setup/test/roll and selective services |
| `.state/slots/qa-<slot>/` | Generated runtime OpenCode projects (gitignored) |
| `.render/` | Rendered Kubernetes manifests (gitignored) |

## Use with OpenCode

Configuration is project-local in `.state/slots/qa-<slot>`; a fresh OpenCode
install needs no global auth/model config. Always `cd` into a slot dir first
(the repo root has no OpenCode config):

```bash
cd .state/slots/qa-0
opencode --standalone
```

- Default primary agent: `web3-visual-qa`; subagent: read-only `perf-debugger`;
  skills auto-discovered under `agent/.opencode/skills/` (browser QA, regression
  recording, wallet, dApp QA, performance triage, long-horizon missions).
- Long-running missions and harness helpers live in `tools/` (mission supervisor, capability linter).
- `--standalone` uses a private server and avoids stale shared service state.
  First run fetches pinned MCP packages via `npx` (`@playwright/mcp@0.0.87`,
  `chrome-devtools-mcp@1.16.0`), so Node/npx and host network are required.
- Validate project discovery from the slot dir:

```bash
opencode --standalone debug config
opencode --standalone debug agents
```

- Watch the matching live desktop URL while the agent works; Chromium updates
  in real time as tools run.
- Headless JSON stream:

```bash
cd .state/slots/qa-0
opencode --standalone run --agent web3-visual-qa --auto --format json \
  'Orient on the live browser first. Open https://example.com, verify title/H1, check console and network errors, take one screenshot, and report Verdict and Evidence. Call playwright_browser_* tools directly.' \
  | tee /tmp/qa-run.jsonl
```

- Deep investigations: add `--model local-rocm/qwen4-35b-a3b#high` (valid
  efforts: `low`, `high`, `xhigh`; `medium` is rejected).
- From scripts/Python set both `cwd` and `PWD` to the slot dir. Do not pass
  `--worktree`; slots are runtime dirs, not worktrees.

## Live workflow

1. `./bin/bb.py fleet up && ./bin/bb.py fleet status && ./bin/bb.py slots`.
2. Open `https://127.0.0.1:301<slot>` in one window.
3. Run OpenCode from that slot dir and watch terminal tool calls + desktop.
4. The agent starts with live tab/snapshot orientation, acts from fresh
   DOM/console/network evidence, and calls `playwright_browser_*` directly
   (or `chrome-devtools_*` through `perf-debugger`).
5. CAPTCHA/security/OAuth/hardware-wallet blockers produce
   `HUMAN_TAKEOVER_REQUIRED | Live Browser: https://127.0.0.1:301<slot> | Reason: ...`
   for you to take over in the GUI.
6. Reset a disposable browser pod (discards pod-local profile/cache/downloads):
   `./bin/bb.py fleet reset <slot>`.

Agent screenshots/scratch belong under the ignored slot runtime dir; browser
data stays in the pod. Optional wallet extensions/golden profile are
operator-supplied read-only inputs (`./bin/bb.py extensions verify`); web QA works
without them.

## Example prompts

**1. Wikipedia visual QA**

```text
Orient on the live browser first: call playwright_browser_tabs (action list) and snapshot the active page. Run a concise QA pass on https://en.wikipedia.org/wiki/Web3: verify title and H1, check console and network errors, test the search box with "Web3" then Escape, check overflow at 1440x900 and 390x844 with one screenshot each, restore 1440x900, and report Verdict, Evidence, Console/Network Errors, Visual Defects, Setup/Tooling Problems. Call playwright_browser_* tools directly.
```

**2. Multi-step exploration**

```text
Orient on the live browser first. Run a multi-step exploration: (1) navigate to https://en.wikipedia.org/wiki/Web3; (2) use the search box to search for "Ethereum" and open the Ethereum article from the suggestions; (3) verify title and H1; (4) click a "History" link in the Contents sidebar and verify the URL hash/section; (5) return to the top; (6) check console and network errors; (7) report Verdict, Steps, Evidence, Errors, Blockers. Call playwright_browser_* tools directly.
```

**3. Skill + live browser awareness**

```text
Use the skill tool with id web3-wallet-mv3. Then orient on the live browser: call playwright_browser_tabs with action list and report the current tab count/URL/title plus the skill's 5-item approval checklist. Do not navigate or sign anything.
```

**4. Performance diagnosis (read-only subagent)**

```text
Use the perf-debugger subagent on the active page: capture a performance trace and Core Web Vitals/network diagnostics, then report Metrics, Findings, Root Cause, Recommendations. Do not edit files.
```

**5. Local app QA template**

```text
Orient on the live browser first. QA http://HOST_LAN_IP:PORT/ at 1440x900 and 390x844: verify load/heading, exercise the primary interaction, check console and network errors, capture desktop/mobile screenshots, and report Verdict, Steps, Evidence, Console/Network Errors, Visual Defects, Setup/Tooling Problems.
```

Set `LOCAL_APP_PORTS=3000,5173,8545` in `config/host.env` and redeploy for
local dev ports; otherwise public URLs only.

## Configuration and scope

Two strict `KEY=VALUE` layers (`lib/config.py`, no shell evaluation):
`config/defaults.env` < gitignored `config/host.env`. Run `./bin/bb.py config` to
print effective values/derivations/sources. See
[`config/README.md`](config/README.md) for every key, host-only keys
(`GPU_COUNT`, `HOST_DATA_ROOT`, `HOST_LAN_IP`, optional `LOCAL_APP_PORTS`),
derivation formulas and porting examples.

`GPU_COUNT` derives all-GPU `--device`, equal `--tensor-split`, last-GPU
`--mmproj-device`, and `amd.com/gpu`; `BOTS` derives Chromium replicas, llama
`--parallel`, `--ctx-size = BOTS * SLOT_CTX`, slot ports and slot dirs. Edit
`agent/` templates then run `./bin/bb.py slots` to regenerate projects.

Essential guardrails: single llama.cpp Deployment, all GPUs, 4 slots x 128K,
q8_0 KV, `--load-mode mmap+mlock --lazy-mode mlock` + `IPC_LOCK` (no
speculative/MTP or unified KV). LLM requests `8 CPU / 40 GiB / 1 GiB ephemeral`
+ all GPUs, limits `24 CPU / 80 GiB / 4 GiB ephemeral`, `/dev/shm` 2 GiB.
Chromium pods: requests `500m / 1 GiB / 1 GiB ephemeral`, limits `2 CPU / 2 GiB
/ 4 GiB ephemeral`; `/config` 2 GiB `emptyDir` (profile/cache/downloads/logs,
`TMPDIR=/config/tmp`), `/dev/shm` 512 MiB memory-backed; `seed-profile` init
bounded `50m/64Mi` -> `250m/256Mi`; reset discards pod data. NetworkPolicy
denies ingress and allows DNS + public TCP 80/443/8545/8546 (plus optional
`LOCAL_APP_PORTS` to `HOST_LAN_IP/32`) while blocking LLM NodePort, metadata and
private LAN. CDP binds loopback only; container caps dropped to `ALL` plus
minimal required caps, `RuntimeDefault` seccomp, no SA token. QA agents deny
`edit`/`shell`; wallet skill is testnet-only; extensions are operator-supplied
and SHA-256-verified (`./bin/bb.py extensions verify`), never auto-downloaded.
Never commit `config/host.env`, `.state/`, `.render/`, `.playwright-mcp/`,
browser data, screenshots, logs, or secrets.

## Operations

```bash
./bin/bb.py up                     # start/repair stack (idempotent)
./bin/bb.py status                 # stack resources + fleet status
./bin/bb.py slots                  # regenerate .state/slots/qa-<slot> projects
./bin/bb.py fleet status           # slots/CDP/GUI reachability
./bin/bb.py fleet reset 3          # delete/recreate chromium-3, wait Ready + CDP reconnect
./bin/bb.py fleet down             # stop supervisors, no orphan port-forwards
./bin/bb.py extensions verify      # verify operator-supplied extensions + lock file
./bin/bb.py delete                 # delete only this stack and its namespaces
```

Manual port-forward fallback for one slot:

```bash
kubectl port-forward -n qa-browsers --address 127.0.0.1 pod/chromium-2 9222:9222 3012:3001
```

## Tests

```bash
./bin/bb.py test static                       # offline unit + static checks
./bin/bb.py preflight                         # environment gate (--strict fails on WARN)
./bin/bb.py test live                         # LLM, browsers, isolation, fleet, OpenCode suites
./bin/bb.py test live --suite opencode        # one suite: llm|browsers|isolation|fleet|opencode
./bin/bb.py test live --deep --allow-reset    # deep long-context/MCP/OpenCode + slot-3 reset
```

Expected SKIPs are missing operator inputs (extensions/lock/golden profile),
optional tools, or not passing `--allow-reset`/`--deep`. `--strict` turns SKIP
into FAIL.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `missing config/host.env` | `./bin/bb.py init-host` (or just run `./bin/bb.py up`) |
| `init-host` cannot detect GPU/IP | pass `--gpu-count N --host-lan-ip A.B.C.D --data-root /abs/path` |
| Preflight GPU mismatch | `./bin/bb.py init-host --force` after checking host GPUs |
| `VmLck: 0 kB` | keep `IPC_LOCK` and `--load-mode mmap+mlock --lazy-mode mlock` |
| `Agent not found` in scripts | set both `cwd` and `PWD` to `.state/slots/qa-N` |
| Playwright MCP cannot connect | `./bin/bb.py fleet status`; `./bin/bb.py fleet up` |
| Chromium ready but CDP absent | extension dirs need `manifest.json`; `./bin/bb.py extensions verify` |
| HTTP 400 from chat | never use `reasoning_effort: medium`; use `low`/`high`/`xhigh`/`off` |
| Isolation test fails | CNI must enforce NetworkPolicy; fix before QA |
| MCP packages missing on fresh machine | ensure Node/npx and host network; packages fetch pinned on first run |

## License

[MIT](LICENSE) © 2026 Bartosz Nowak
