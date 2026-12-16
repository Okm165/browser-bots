# Browser Bots — Engineering, Security and Operations Guidelines

**Date:** 2026-12-16 (rev 3 — matches minimal `./bb` architecture, generic config + gitignored host specialization, OpenCode V2 integration)
**Scope:** Binding rules for anyone (human or agent) changing `/home/bartosz/workshop/browser-bots`.
**Parent plan:** `browser-bots-plan.md`. **Tests/autotune spec:** `browser-bots-tests-autotune.md`.

If a change violates a rule here, it is out of scope until this document and the plan are amended. Never "temporarily" relax guardrails.

---

## 1. Architecture invariants

1. **One llama.cpp app only.** Exactly one `Deployment/llamacpp-qwen4` in `llm-inference`, one Service `llamacpp-qwen4` on **NodePort 30080** (port/targetPort 8080, `externalTrafficPolicy: Local`), alias `qwen4-35b-a3b` by default. No second LLM pod/pool, no second NodePort, no router/WebUI/Easy Dataset, no proxy.
2. **One bot per LLM slot.** `BOTS` (default 4) drives Chromium replicas, `--parallel`, `--ctx-size = BOTS × SLOT_CTX`, slot port ranges, and worktrees. Do not introduce a second count. This deployment defaults to 4 bots; other hosts may override `BOTS` in gitignored `config/host.env` (bounds 1..8).
3. **Slot mapping** for defaults (`BOTS=4`, CDP/GUI port bases 9220/3010):

| Slot | Pod | Host CDP (Playwright MCP) | Live GUI (Selkies) | Worktree |
|---|---|---|---|---|
| 0 | `chromium-0` | `http://127.0.0.1:9220` | `https://127.0.0.1:3010` | `.worktrees/qa-0` |
| 1 | `chromium-1` | `http://127.0.0.1:9221` | `https://127.0.0.1:3011` | `.worktrees/qa-1` |
| 2 | `chromium-2` | `http://127.0.0.1:9222` | `https://127.0.0.1:3012` | `.worktrees/qa-2` |
| 3 | `chromium-3` | `http://127.0.0.1:9223` | `https://127.0.0.1:3013` | `.worktrees/qa-3` |

   All slots use the single LLM URL `http://127.0.0.1:30080/v1`.
4. **All available GPUs are always used.** `GPU_COUNT` in `config/host.env` must equal the node's allocatable `amd.com/gpu` (4 on this host). It derives `--device ROCm0..N-1`, `--tensor-split 1,..,1`, `--mmproj-device ROCm{N-1}`, and the `amd.com/gpu` request/limit. Preflight fails on mismatch; `./bb init-host --force` refreshes. Never hard-code device lists, tensor splits, host paths, ports, or counts inside `lib/manifests.py`/`lib/guardrails.py` — derive them in `lib/config.py`.
5. **Model and image are pinned by defaults:** `unsloth/Qwen4-35B-A3B-GGUF`, `UD-Q8_K_XL` shard 1 + `mmproj-BF16.gguf`; image `ghcr.io/stew675/llama-cpp-rdna-boosts:full-rocm-10.2-v19-8e821c729-r483`. Never ROCm 10.1 or retired `server-rocm-*`/`light-rocm-*` tags. If the pinned tag or a pinned flag cannot be verified, stop and report; do not silently substitute.
6. **Minimal stack rule:** all tooling lives in `./bb` + `lib/*.py` (+ `lib/cdp_probe.mjs`). No shell scripts, no Makefile, no Kustomize overlays, no per-command wrapper files, no duplicated arg lists. One config chain feeds config, manifests, fleet, tests, and auto-tune.

---

## 2. Config and gitignored specializations

- **`config/defaults.env`** (tracked): generic, complete, commented reference-deployment defaults. Edit only for plan-approved changes; it is the public face of the config model.
- **`config/host.env`** (**gitignored, never commit**): machine specialization. May override **any generic key** for another host (`BOTS`, `NODE_PORT`, model/image keys, browser dims, etc.) and owns the host-only keys: `GPU_COUNT`, `HOST_DATA_ROOT`, `HOST_LAN_IP`, optional `LOCAL_APP_PORTS`. Created by `./bb init-host`; this host's file sets only `GPU_COUNT=4`, `HOST_DATA_ROOT=/home/bartosz/workshop/k8s-gpu-cluster`, `HOST_LAN_IP=10.4.4.102`.
- **`config/host.env.example`** + **`config/README.md`** (tracked): public documentation of the host layer, every key, derivation formulas, and porting examples (other GPU counts, smaller fleets, other data roots, local dev ports).
- **`.state/tuned.env`** (**gitignored**): only the four tunables, written only by `./bb tune run`; `./bb tune restore` removes it. Never hand-edit.
- **`.state/`, `.render/`, `.worktrees/`** are runtime products and gitignored. Never commit rendered manifests, fleet pids/logs, tune results, or worktrees.
- Config parser is strict: `KEY=VALUE`, no shell evaluation, comments allowed, unknown keys rejected per layer (host layer = generic keys ∪ host-only keys; tuned layer = four tunables). Adding a key requires updating `lib/config.py`, `defaults.env`/example, `config/README.md`, docs, and static checks together.
- Bounds enforced in `lib/config.py`: `BOTS` 1..8; `SLOT_CTX` 65536..262144; `GPU_COUNT` 2..8; `NODE_PORT` 30000..32767; tunables in `TUNABLE_GRID`; port bases valid and non-overlapping; `LOCAL_APP_PORTS` only with valid IPv4 `HOST_LAN_IP`.
- `./bb worktrees` requires a git repo; `agent/opencode.jsonc` is the slot-0 template (`9220`, `30080`) and static checks assert those defaults match `CDP_PORT_BASE`/`NODE_PORT`.
- Do not modify `/home/bartosz/workshop/k8s-gpu-cluster` code/manifests. Only write inside configured `${MODELS_ROOT}/${MODEL_DIR}`, `${EXT_ROOT}` (+ lock), and `${GOLDEN_ROOT}` via `./bb` commands.

---

## 3. Inference guardrails

### 3.1 Pinned llama-server args (single source of truth: `lib/guardrails.py`)

| Area | Pinned value | Why |
|---|---|---|
| Devices / split | `--device ROCm0..N-1` (derived), `--split-mode tensor`, `--tensor-split 1,..,1` (derived), `--fit off` | `--fit on` produced lopsided splits/OOM; names prevent library-order flips; all GPUs used; uniform topology here |
| Offload | `-ngl 99 --n-cpu-moe 0 -ot per_layer_token_embd=CPU` | MoE trunk on GPU; 20.27 GiB PLE table on CPU |
| Load / memory | `--load-mode dio --lazy-mode mlock` + `IPC_LOCK` | DIO avoids ~37.75 GiB page-cache charge to pod cgroup; mlock pins PLE (~20.3 GiB VmLck). Host memlock is 8 MiB, so `IPC_LOCK` is mandatory. Legacy `--mmap/--no-mmap/--mlock/--direct-io` and `LLAMA_ARG_MLOCK`/`LLAMA_ARG_MMAP` are removed/broken — never use |
| Vision | `--mmproj .../mmproj-BF16.gguf --mmproj-device ROCm{N-1} -b 2048 -ub 1024 --image-max-tokens 1024` | Keeps QSA vision scratchpad O(n_kv×n_ub) bounded; 1024 image tokens max |
| Attention / KV | `-fa on -ctk q8_0 -ctv q8_0` | Native FA q8_0 kernels, F16-equivalent quality; q4_0/iq4_nl stage via f16 and slow decode |
| Concurrency / ctx | `--parallel BOTS --ctx-size BOTS × SLOT_CTX --no-kv-unified` | Default 4 slots × 128K = 524288; per-slot KV isolation (unified KV caused 38% decode loss on qwen4exp) |
| Prompt cache | `--cache-ram` ∈ {2048, 4096, 8192} MiB, default 4096 | Shared prefix cache across all agents; tunable via auto-tune only |
| Batch / threads | `-b 2048`, `--threads` ∈ {8,12,16} (16), `--threads-http` ∈ {4,8} (8) | Tunable via auto-tune only |
| Reasoning | `--jinja --reasoning auto --reasoning-format deepseek --reasoning-preserve`, `--chat-template-kwargs '{"reasoning_effort":"low","preserve_thinking":true}'`, `--reasoning-budget` ∈ {4096, 8192} (8192) | Template accepts only `off/low/high/xhigh`; `medium` → HTTP 400. Low effort + budget + presence penalty curbs loops. Budget tunable only via canary-gated auto-tune |
| Sampling defaults | `--temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.01 --presence-penalty 0.5 --repeat-penalty 1.0` | Reference baseline; penalties > 1.5 risk multilingual leakage |
| Ops surface | `--metrics --slots`, `--host 0.0.0.0 --port 8080`, `--alias ${LLM_ALIAS}` | Observability |

### 3.2 Forbidden

- **MTP / speculative decoding in any form:** `--spec-type draft-mtp`, `--spec-draft-*`, `--model-draft`. Documented cross-slot contamination on qwen4exp at `--parallel > 1` (llama.cpp #28286) plus mmproj+MTP instability. No exceptions here.
- `--kv-unified`, `--fit on`, `--parallel` ≠ `BOTS`, `--ctx-size` ≠ `BOTS × SLOT_CTX`, per-slot context outside 64K..256K.
- Any second llama server, 1-GPU replicas, overlay/pool-b topology.
- `reasoning_effort: "medium"` in any config or test request (only the marked informational negative probe may send it).
- Unknown or duplicate flags: `validate_args` rejects anything outside the exact required + allowlisted set.

### 3.3 Changing tunables

Only `./bb tune run` may change `THREADS`, `THREADS_HTTP`, `CACHE_RAM_MB`, `REASONING_BUDGET` via `.state/tuned.env`, and every render validates with `validate_args`. Never hand-edit `.state/tuned.env` or put tuned values in `defaults.env`/`host.env`. `./bb tune restore` deletes `.state/tuned.env`, re-renders, applies, and smoke-verifies baseline.

### 3.4 Memory reality checks

- cgroup v2 counts anon + file cache + tmpfs + slab against `limits.memory: 80Gi`; never load shard 1 via mmap.
- After deploy: `kubectl exec -n llm-inference deploy/llamacpp-qwen4 -- grep VmLck /proc/1/status` ≈ 21,250,000 kB. `0 kB` = silent memlock failure (host memlock ulimit is only 8 MiB without the capability) → fix before benchmarking.
- `--lazy-mode on` is the only permitted fallback when admission forbids `IPC_LOCK`; document as deviation; VmLck gate is waived with explicit SKIP.

---

## 4. Security rules

### 4.1 Browser pods

- Never set `runAsNonRoot: true` on `lscr.io/linuxserver/chromium` (s6-overlay starts as root then drops to abc/1000). Hardening is: pod `seccompProfile: RuntimeDefault`; container `allowPrivilegeEscalation: false`; caps `drop: ["ALL"]`, `add: [CHOWN, DAC_OVERRIDE, SETGID, SETUID]` only; `automountServiceAccountToken: false`; `HARDEN_DESKTOP=true`; never `Unconfined`; never add `SYS_ADMIN`/`SYS_PTRACE`/privileged.
- `CHROME_CLI` never passes `--remote-debugging-address=0.0.0.0`; CDP stays `127.0.0.1:9222`; host access only via loopback `kubectl port-forward`.
- Probes are `exec` curl against `127.0.0.1:9222/json/version` (readiness also `https://127.0.0.1:3001/`), never `httpGet` on 9222.
- Browser image stays `lscr.io/linuxserver/chromium` (unbranded Chromium keeps `--load-extension`); never branded Chrome 137+ or selenium/steel images.
- `/config` (`emptyDir` 2Gi) and `/dev/shm` (`512Mi` memory) are ephemeral. Resets = delete pod (`./bb fleet reset <slot>`), not editing extension storage.
- Keep managed policies configmap mounted (`DeveloperToolsAvailability: 1`, `ExtensionDeveloperModeSettings: 0`, etc.).

### 4.2 NetworkPolicy

- `qa-chromium-isolation`: `ingress: []` (deny all) and egress only to cluster DNS (`kube-system` + `k8s-app: kube-dns`, 53) and public `0.0.0.0/0` minus `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `100.64.0.0/10` on TCP 80/443/8545/8546; plus optional single rule to `HOST_LAN_IP/32` on `LOCAL_APP_PORTS` (from `config/host.env`, default unset).
- Never allow egress to `llm-inference`, cluster/service CIDRs, NodePort 30080, metadata, or add ingress allow rules.
- CNI must enforce NetworkPolicy (k3s kube-router, Calico, Cilium). If the isolation suite shows reachable host/NodePort/LAN, treat as release blocker; never weaken the test.

### 4.3 Extensions, wallet keys, testnet-only

- Extensions are **operator-supplied, version-pinned, SHA-256-verified** unpacked CRX/ZIP under `${EXT_ROOT}/<wallet>` with original manifest `key` preserved for deterministic `chrome-extension://<id>/` URLs. No auto-download from third-party mirrors.
- Lock file lives with the extensions: `${EXT_ROOT}/extensions.lock.json`:
  `{ "<wallet>": { "version": "...", "archive": "_archives/<name>.crx|zip", "archive_sha256": "<hex>", "extension_id": "<32 chars>" } }`.
  `./bb extensions verify` checks archive digest, unpacked manifest version, and computed ID via `lib/extid.py` (SHA-256 of base64-decoded `key`, first 32 hex mapped `0-9a-f → a-p`).
- Golden profile may contain **only** a disposable testnet wallet vault (local Anvil/Hardhat/Surfpool or public testnets). Never mainnet keys, seed phrases, or funded wallets in repo, profile, fixtures, logs, or docs.
- QA agents refuse to import/sign/transact on Ethereum Mainnet (chainId 1) or Solana Mainnet-Beta; verify chainId before approving wallet prompts.
- No secrets in commits/output. The unauthenticated LLM endpoint is reachable only on the workstation (NodePort local / loopback forwards); never expose 30080/922x/301x beyond it.

### 4.4 OpenCode agent permissions

- QA agents are locked down with V2 `permissions`: `web3-visual-qa` denies `edit`, `shell`, `chrome-devtools_*`, and all subagents except `perf-debugger`; `perf-debugger` denies `edit`, `shell`, `playwright_*`, and all subagents. Base policy is `* allow`, so explicit denies are required.
- Use only `allow`/`deny` effects in QA agents (no `ask`) so headless `opencode run` never blocks on approvals. Never grant `shell` or `edit` to QA agents.

---

## 5. Resource budgets and host fit

| Resource | Budget | If exceeded |
|---|---|---|
| VRAM per GPU | 24 GiB usable; modeled 4-slot peak 14.58 GiB expected / 16.28 GiB worst case (last GPU) | Reduce slots/context or investigate; no KV/vision downgrade without re-plan |
| llama pod RAM | limit 80Gi; modeled ~28.3 GiB; auto-tune hard gate 60 GiB | Lower `--cache-ram` (min 2048), audit tmpfs, never mmap weights |
| Browser pods | each 500m/1Gi req → 2 CPU/2Gi lim; total ≤ 8 GiB / 8 CPU; typical ~5.4 GiB | Check node headroom before raising |
| Node (this host) | 64 threads, ~94 GiB allocatable, 4 GPUs; requests 44 GiB / 10 CPU, limits 88 GiB / 32 CPU | Preflight must show room before deploy |

Host capability reference (plan §3): Threadripper PRO 5975WX 32C/64T, 94 GiB RAM + 94 GiB zram swap, 4× RX 7900 XTX `gfx1100` 23.98 GiB VRAM, PCIe 16 GT/s x16, uniform ROCm topology, DPM already `high`, memlock ulimit 8 MiB (needs `IPC_LOCK`).

---

## 6. Change policy

**Allowed without plan amendment:** bug fixes in `lib/`/tests; docs/config-README clarifications; detector improvements in `preflight`/`init-host`; pinning Chromium image digest once verified; adding a documented public testnet port via plan note; adding a host-layer override example to `config/README.md`.

**Requires plan/guidelines update and re-review:**

- changing defaults for `BOTS`, `SLOT_CTX`, `NODE_PORT`, model/quant/image, KV type, `-b`/`-ub`, vision flags, or adding an overlay/second server/sidecar/router/ingress;
- enabling MTP/speculative decoding or unified KV;
- loosening NetworkPolicy, browser caps, seccomp, CDP binding, or QA agent permissions;
- changing the auto-tune allowlist/grid or guardrail rules;
- changing config layers/key sets.

**Never:** commit `config/host.env` or `.state/`; commit real keys/secrets; modify old `k8s-gpu-cluster` manifests; write outside allowed paths; fabricate PASS results.

---

## 7. Testing and auto-tune policy

1. After any change run `./bb test static`. It must pass before deploy.
2. Live acceptance: `./bb test live` passing with only listed SKIPs (operator inputs absent, optional tools, opt-in reset/deep). `--strict` turns SKIP into FAIL.
3. Every test prints PASS/FAIL/SKIP with reason; prerequisite failures produce SKIP for dependents, never PASS. No predicate-free "looks fine" checks.
4. Reset tests require `--allow-reset` and only touch `chromium-3`; fleet suite restores the operator's prior port-forward state.
5. Auto-tune:
   - `lib/guardrails.py` is the only validator, used by render, static tests, tune candidates, post-apply checks.
   - Candidates come only from `TUNABLE_GRID` in `lib/guardrails.py`; no ad-hoc flags.
   - Every candidate records gates, metrics, GPU clock state, memory, `metric_source`; gate failure rejects regardless of speed.
   - Thresholds/rules: perf ≥ 3% improvement; cache-ram smallest meeting reuse ≤ 0.85 and perf ≥ 98% of best; reasoning-budget 4096 only with 10/10 canary and ≥ 5% latency gain.
   - Flow: write `.state/tuned.env` → `./bb render` (guardrails validate) → apply → rollout → benchmark → restore last-good on any failure or interrupt (SIGINT) and verify.
   - Benchmark only on otherwise-idle host; warm up and verify active sclk ≥ 2000 MHz; record DPM level; `--strict-clocks` aborts; `./bb gpu-clock high` is an explicit root action, never automatic (this host already at `high`).
   - Auto-tune never touches browser pods or operator worktrees.

---

## 8. OpenCode V2 and prompting rules

Grounded in OpenCode V2 docs and verified against installed **v2.4.1**.

### 8.1 Configuration and validation

- Project config is `opencode.jsonc` in the worktree root. Provider semantics: OpenAI-compatible at `http://127.0.0.1:30080/v1`, model alias `qwen4-35b-a3b`, `capabilities.input` includes `image`, `compatibility.reasoningField: reasoning_content`, reasoning effort exactly `["low","high","xhigh"]` (never `medium`), `limit.context 131072`, `limit.output 32768`.
- MCP: one Playwright MCP per slot (`--cdp-endpoint http://127.0.0.1:922<slot>`, `--caps vision,testing,network,devtools`, `codemode: false`). Chrome DevTools MCP uses the same CDP endpoint (`--browserUrl`, verified) and is reserved for `perf-debugger`. Never mix V1 (`provider`, `npm`, top-level `mcp.<name>`) and V2 keys.
- **No `skills` array needed:** `.opencode/skills/<skill-id>/SKILL.md` is auto-discovered; skill ID = directory name (kebab-case), frontmatter `name` is display label, `description` is what advertises the skill to the model.
- Validate deterministically with `opencode --standalone debug config` and `opencode --standalone debug agents` from the worktree (private server; the shared background service can show stale project agents). Do not restart OpenCode just to apply config; the watcher reloads, `/reload` or `opencode reload` forces refresh; `opencode service restart` only if the shared service is unhealthy.
- Headless runs: `opencode run --format json --agent web3-visual-qa ...`. Escalate reasoning depth via model variant override `local-rocm/qwen4-35b-a3b#high` (or `#xhigh`), never `medium`.

### 8.2 Agent files (`.opencode/agents/<id>.md`)

- Valid V2 frontmatter only: `description`, `mode` (`primary`/`subagent`/`all`), `model: provider/model#variant`, `steps`, `permissions` (ordered `{action, resource, effect}` rules; last match wins), optional `hidden`, `color`. No deprecated V1 fields (`temperature`, `top_p`, `prompt`, `permission`, `tools`, `disable`, `maxSteps`). Markdown body = system prompt.
- `web3-visual-qa` (primary): model `local-rocm/qwen4-35b-a3b#low`, `steps: 50`, denies `edit`, `shell`, `chrome-devtools_*`, all subagents; allows only `perf-debugger` subagent.
- `perf-debugger` (subagent, fresh background context): model `local-rocm/qwen4-35b-a3b#low`, `steps: 25`, denies `edit`, `shell`, `playwright_*`, all subagents; allows `chrome-devtools_*` and `read`.
- MCP tool permission actions are `<server>_<tool>` with hyphens preserved: `playwright_*`, `chrome-devtools_*`.
- Prompt structure (keep bodies concise; rules already in AGENTS.md are not repeated verbatim): role/scope → operating loop → checklists → skill trigger → delegation brief template → stop/escalation rules → strict report schema (evidence-based, no fabricated passes).

### 8.3 Shared contract and skill

- `AGENTS.md` (auto-loaded): slot identity, tool-routing table, hard evidence/safety rules, context hygiene (≤ 4 screenshots; record findings as text), loop discipline (same action failing twice → change approach/escalate), `HUMAN_TAKEOVER_REQUIRED | Live Browser: https://127.0.0.1:301<slot> | Reason: ...`, testnet-only chain guardrail.
- Skill `web3-wallet-mv3`: frontmatter `name`, trigger-rich `description`; body = workflow (popup discovery via `browser_tabs`, direct extension page, unlock, chain/network/EVM-vs-Solana disambiguation, approval checklist, MetaMask re-lock recovery, failure table, reset via `./bb fleet reset <slot>` from repo root). Keep it a playbook, not prose.

---

## 9. Repo conventions

- Single language: Python 3.10+ (PyYAML required) in `bb` + `lib/`; static check runs `python3 -m compileall -q bb lib tests`. Only JS file is `lib/cdp_probe.mjs`.
- `bb` resolves repo root from its own location; runtime files under `.state/`, `.render/`, `.worktrees/`; scripts never depend on cwd.
- `lib/manifests.py` builds dicts; no YAML string templating. `lib/guardrails.py` builds/validates llama args; no args or host constants duplicated elsewhere.
- Tests/tune use stdlib (`urllib`, `concurrent.futures`, `unittest`); no pip installs beyond PyYAML.
- Docs are part of the deliverable; behavior changes update `docs/`, README, `config/README.md`.
- Keep diffs minimal relative to `.context/ref.md`; every deviation traceable to this plan.

---

## 10. Operations quick reference

```bash
./bb init-host                # detect GPU_COUNT + IP → config/host.env (gitignored)
./bb config                   # show effective merged config + derivation + sources
./bb preflight                # environment gate (--strict fails on WARN)
./bb models download          # configured quant + mmproj into MODELS_ROOT (~62 GB)
./bb extensions verify        # after operator supplies extensions + lock

./bb render && ./bb deploy    # writes .render/manifests.yaml, applies, waits rollout
./bb status
kubectl exec -n llm-inference deploy/llamacpp-qwen4 -- grep VmLck /proc/1/status
./bb delete                   # removes only this stack + its namespaces

./bb fleet up                 # loops: CDP 9220..9223, GUI 3010..3013 (127.0.0.1)
./bb fleet status
./bb fleet reset 3            # delete chromium-3; Ready + forward reconnect
./bb fleet down
./bb worktrees                # .worktrees/qa-0..3 + slot opencode.jsonc/AGENTS.md/.opencode
# Live GUI: https://127.0.0.1:3010 .. 3013

# Validate OpenCode project (run in a slot worktree; --standalone avoids stale shared service)
opencode --standalone debug config
opencode --standalone debug agents
opencode run --format json --agent web3-visual-qa "Smoke test: open data:text/html,<title>ok</title> and report the title"

./bb test static
./bb test live                # [--suite llm|browsers|isolation|fleet|opencode] [--deep] [--strict] [--allow-reset]

./bb tune check
./bb tune dry-run
./bb tune run                 # live tuning → .state/tuned.env + .state/tune/{runs.jsonl,latest.json,report.md}
./bb tune restore             # baseline: removes .state/tuned.env, re-render/apply/smoke
./bb gpu-clock status         # root: high | auto
```

### Common failures

| Symptom | Likely cause | Action |
|---|---|---|
| `missing config/host.env` | fresh clone | `./bb init-host` |
| Preflight GPU count mismatch | host has more/fewer GPUs than `GPU_COUNT` | `./bb init-host --force` |
| Image pull `manifest unknown` | retired tag / ROCm 10.1 | use pinned `full-rocm-10.2-v19-8e821c729-r483` |
| `VmLck: 0 kB` | `IPC_LOCK` missing/denied or legacy flags (host memlock is 8 MiB) | fix capability + `--lazy-mode mlock`; fallback `--lazy-mode on` documented |
| HTTP 400 from chat | `reasoning_effort: "medium"` or invalid | use `low`/`high`/`xhigh`/`off` |
| Pod cgroup memory ballooning at load | mmap load or wrong lazy-mode | ensure `--load-mode dio`; never re-add mmap flags |
| Browser pod CrashLoop | `runAsNonRoot: true` or missing s6 caps | restore baseline securityContext |
| Playwright MCP connects nowhere | forward missing / wrong slot | `./bb fleet status`, `./bb fleet up` |
| Extension missing | extensions dir empty/unverified or branded Chrome | `./bb extensions verify`; use lscr.io Chromium image |
| Isolation test fails | CNI without policy controller | install kube-router/Calico/Cilium; block QA until fixed |
| CDP probe fails | httpGet probe hitting pod IP vs loopback bind | exec probe against 127.0.0.1:9222 |
| `opencode debug agents` missing custom agents | shared background service holds stale project state | use `opencode --standalone debug agents`; `opencode reload` or `opencode service restart` |
| Noisy auto-tune / low clocks | host busy, DPM not high | run idle; `./bb gpu-clock status`; `./bb gpu-clock high` (root) or `--strict-clocks` |
| NodePort 30080 busy | old serving stack running | undeploy it; preflight flags |

---

## 11. Known limitations

- No GUI grounding sidecar (semantic visual QA only; opaque `<canvas>`/WebGL clicking unsupported).
- No MTP/speculative decoding (disabled deliberately for multi-slot vision reliability).
- Single LLM pod is a single point of failure; recovery = Deployment restart.
- Wallet automation works only when operator supplies verified extensions + lock; selectors drift with wallet versions.
- OpenCode semantics verified on v2.4.1; newer versions may add/rename keys — re-validate with `opencode --standalone debug config/agents`.
- Auto-tune grid is tiny and measures QA-like synthetic load, not full agent task success.
