# Browser Bots — Minimal Single-llama.cpp + 4-Browser QA Harness

**Date:** 2026-12-16 (rev 3 — host capability audit, generic public config + gitignored host specialization, OpenCode V2 integration)
**Target repo:** `/home/bartosz/workshop/browser-bots` (currently only `.context/ref.md`)
**Reference architecture:** `/home/bartosz/workshop/browser-bots/.context/ref.md`
**Companion docs (this directory):**
- `browser-bots-guidelines.md` — binding engineering, security, operations, OpenCode rules
- `browser-bots-tests-autotune.md` — behavioral test matrix + auto-tune spec
- `browser-bots-implementer-prompt.md` — copy-paste prompt for the implementing OpenCode instance

---

## 1. Executive decision

Build the harness in its smallest complete, publishable form:

- **ONE** llama.cpp app: `llamacpp-qwen4` in `llm-inference`, tensor-split over **all available GPUs** (4× RX 7900 XTX on this host), UD-Q8_K_XL + mmproj-BF16, NodePort **30080** only.
- **FOUR** Chromium pods: `chromium-0..3` in `qa-browsers` (Selkies, unbranded Chromium), driven 1:1 from the host through loopback `kubectl port-forward`.
- **FOUR** OpenCode slot workspaces: `.worktrees/qa-0..3`, wired to CDP `9220..9223`, Live GUI `3010..3013`, and the single `http://127.0.0.1:30080/v1`.
- **Nothing else:** no dual-2GPU overlay, no second pool, no NodePort 30081, no `LLM_MODE`, no Kustomize, no shell scripts, no Makefile.

### Design principles (the minimization)

1. **One generic config, gitignored specializations.**
   `config/defaults.env` (generic, tracked, commented, publishable) → `config/host.env` (machine specialization, **gitignored**) → `.state/tuned.env` (auto-tune winner, **gitignored**).
   `config/host.env` may override *any* generic key for another machine (e.g., `BOTS=2`, `NODE_PORT=...`, another quant) **and** carries the host-only keys (`GPU_COUNT`, `HOST_DATA_ROOT`, `HOST_LAN_IP`, optional `LOCAL_APP_PORTS`). `config/host.env.example` and `config/README.md` show the pattern to public users.
2. **One language, one entrypoint.** All tooling is Python 3 (`./bb`, `lib/*.py`, PyYAML) plus one tiny Node helper (`lib/cdp_probe.mjs`, Node 22 built-in WebSocket). No Bash scripts, no Kustomize, no templated YAML with duplicated args.
3. **One manifest builder.** `lib/manifests.py` builds the entire Kubernetes stack as Python dicts from config; `./bb render` validates via `lib/guardrails.py` and writes `.render/manifests.yaml` (gitignored); `./bb deploy` applies it. Auto-tune rewrites `.state/tuned.env` and re-renders — no YAML patching.
4. **All available GPUs always used.** `./bb init-host` detects the node's allocatable `amd.com/gpu` count and InternalIP into `config/host.env`. `GPU_COUNT` drives `--device ROCm0..N-1`, `--tensor-split 1,..,1`, `--mmproj-device ROCm{N-1}`, and the pod's `amd.com/gpu` request/limit. Preflight FAILs if `GPU_COUNT` differs from allocatable GPUs.
5. **Derive, never duplicate.** Slots, total context, device list, tensor split, ports, worktrees, extension flags, browser window size all come from config keys through `lib/config.py`. Guardrails validate derived consistency (not hard-coded counts), so other users can adapt by editing one tracked file + one local file.
6. **Host-specific files never enter git.** `config/host.env`, `.state/`, `.render/`, `.worktrees/` are gitignored.

### Why single server + 4 bots on this host

| Effect | 4-slot single server |
|---|---|
| Concurrent LLM streams | 4 (= 4 browser agents; MoE batch B ≤ 4 keeps unique-expert reads ≤ 30.5) |
| KV cache total | 6.81 GiB (4 × 128K q8_0) vs 13.62 GiB at 8 slots |
| Busiest GPU (ROCm3, mmproj) | **14.58 GiB** expected, **16.28 GiB** worst case (KV heads replicated pairwise); headroom 9.42 / 7.72 GiB of 24 GiB |
| llama pod host RAM | **~28.3 GiB modeled** (20.27 GiB locked PLE + 4 GiB `--cache-ram` + ~2 GiB overhead + 2 GiB `/dev/shm`) vs 34.3 GiB |
| llama processes | 1 (one PLE table locked once, one prompt-prefix cache, one model load) |
| Browser capacity | ≤ 8 GiB / 8 CPU across 4 pods (typical ~5.4 GiB) instead of 20 GiB cap |

---

## 2. Delta from `.context/ref.md`

| Area | Reference | This plan |
|---|---|---|
| Inference topology | 1×4-GPU + optional 2×2-GPU overlay (`pool-b`, NodePort 30081) | single 1×N-GPU Deployment only; all dual/pool-b artifacts removed |
| Config | paths/ports/counts hard-coded across manifests and scripts | `config/defaults.env` (generic, tracked) + gitignored `config/host.env` (overrides + host keys) + gitignored `.state/tuned.env` (4 tunables) |
| Manifests | 10 hand-maintained YAML files + 2 overlays | `lib/manifests.py` builds all resources from config → `.render/manifests.yaml` |
| Entry points | `host/*.sh`, `tests/*.sh`, `tune/*.sh`, Makefile | one Python CLI `./bb` (`lib/*.py`), one Node CDP probe |
| Slots / context | 8 / 1048576 | **4 / 524288** (derived: `BOTS`, `BOTS × SLOT_CTX`) |
| Cache / shm | 8192 / 4Gi | **4096 / 2Gi** |
| Devices | hard-coded `ROCm0..3` | derived from `GPU_COUNT` (4 here) → devices, split, mmproj device, GPU resource |
| Browsers | 10 | **4** (derived from `BOTS`); CDP `9220..9223`, GUI `3010..3013`; window size from config |
| Worktrees | `qa-0..9`, `LLM_MODE` | `qa-0..3`, single LLM URL |
| Model download | Q8 + commented Q6 | only configured quant + `mmproj-BF16.gguf` |
| OpenCode config | `skills` array, flattened agent frontmatter | V2-native: agents in `.opencode/agents/*.md` with `model: ...#low`, `steps`, ordered `permissions`; skills auto-discovered from `.opencode/skills/<id>/SKILL.md`; no `skills` array needed |
| Agent prompts | one-line agent instructions, short skill | layered prompts: concise `AGENTS.md` contract + role-specific agent bodies (loop, delegation brief, report schema, stop rules) + workflow-rich wallet skill |
| Tests | none | `./bb test static` + `./bb test live [--deep]` |
| Auto-tune | manual guidance | `./bb tune check|dry-run|run|restore` via `.state/tuned.env` + `.state/tune/` artifacts |

---

## 3. Host capability snapshot (observed 2026-12-16, read-only)

Re-verified by `./bb preflight`; never assumed.

| Capability | Observed |
|---|---|
| OS / kernel | Fedora Linux 44 (Server), kernel `7.3.8-200.fc44.x86_64`, AMD-V |
| Kubernetes | single-node k3s `v1.36.4+k3s1`, containerd `2.3.4-k3s1`, node `localhost.localdomain`, zone label `p620`, label `gpu.amd.com/present=true`, no taints; StorageClasses `local-path` (default), `mirror-retain` |
| Network | `enp4s0` `10.4.4.102/24` (node InternalIP), `tailscale0`, flannel CNI (`cni0` `10.42.0.1/24`); k3s ships kube-router NetworkPolicy controller |
| CPU | AMD Ryzen Threadripper PRO 5975WX, 32 cores / 64 threads, single socket, 128 MiB L3, max 4.56 GHz; allocatable `cpu: 64` |
| Memory | 94 GiB RAM (`98680288Ki` allocatable), 94 GiB zram swap, 0 hugepages, THP `[madvise]`; host `ulimit -l` = 8192 KiB (tiny → `CAP_IPC_LOCK` required for the 20.3 GiB PLE lock) |
| GPUs | 4× AMD Radeon RX 7900 XTX, `gfx1100`, device `0x744c`, driver `amdgpu`, VRAM `25,753,026,560 B` (~23.98 GiB) each; PCIe `16 GT/s` x16 on all four |
| GPU topology | two PCIe root domains: `0000:40` (card2 `43:00.0`, card3 `46:00.0`), `0000:60` (card0 `63:00.0`, card1 `66:00.0`); `rocm-smi --showtopo`: all pairs 2 hops, weight 40, link PCIE, all NUMA node 0 → uniform topology |
| GPU clocks | `power_dpm_force_performance_level = high` on all 4 cards already; max sclk 2304/2482/2526/2482 MHz; idle P-state shows `S: 0Mhz *` |
| GPU in k8s | `amd.com/gpu: 4` allocatable via `rocm/k8s-device-plugin:1.31.0.12`; no GPU workloads running |
| Disk | 4 TB NVMe (Lexar NM790) hosts `/home` and host data root (2.6 TB free); 1 TB NM620 OS disk |
| Host tools | Python 3.14 + PyYAML 6.0.3, `kubectl`, `node` 22.23, `npx` 10.9.8, `hf`, `jq`, `curl`, `openssl`, `ss`, `rocm-smi`, `amd-smi`, `lspci`; `shellcheck` absent |
| OpenCode | **v2.4.1**; subcommands include `run`, `serve`, `api`, `mcp`, `plugin`, `debug {config,agents,paths}`, `reload`, `service`; `--standalone` runs a private server |
| OpenCode schema verified live | project `opencode.jsonc` `providers`/`mcp.servers`/`skills` parsed; `.opencode/agents/<id>.md` frontmatter `mode`, `model: local-rocm/qwen4-35b-a3b#low` (becomes `variant: low`), `steps`, ordered `permissions` parsed; base policy starts `* allow` and agent rules append; MCP action name is `<server>_<tool>`; skills auto-discovered by directory ID from `.opencode/skills/<id>/SKILL.md` |
| MCP servers | Playwright MCP exposes `--cdp-endpoint`; `chrome-devtools-mcp` exposes `--browserUrl` (both confirmed via `--help`) |
| State | namespaces `llm-inference`/`qa-browsers` absent; NodePort 30080 free; Qwen4-35B-A3B-GGUF not downloaded (~62 GB); `.extensions` and `.browser-golden-profile` absent (operator-provided) |

### Design consequences

- **Equal 4-way tensor split is topology-neutral** (all GPU pairs identical in ROCm topology); mmproj stays on the last device (`ROCm3`), which carries the smallest load otherwise.
- **Clocks**: this host already pins DPM `high` (`amdgpu-perf-high`), so no root clock change is needed here; auto-tune still warms up and requires active sclk ≥ 2000 MHz after warm-up, and `./bb gpu-clock high` exists for other hosts/resets.
- **Memlock**: host default memlock is 8 MiB; the pod needs `IPC_LOCK` (namespace `llm-inference` PSA `privileged`) or the 20.27 GiB PLE lock silently fails — check `VmLck`.
- **Pod sizing** (see §5): llama pod request 40Gi/8 CPU/4 GPU, limit 80Gi/24 CPU; 4 browsers request 4Gi/2 CPU, limit 8Gi/8 CPU; combined requests 44 GiB / 10 CPU of 94 GiB / 64 CPU; combined limits 88 GiB / 32 CPU — fits the node with headroom, cgroup `memory.max` 80Gi contains llama spikes.
- **OpenCode**: use V2-native agent markdown, pin agent model variant `#low` for routine QA, `steps` caps, ordered permissions with real MCP action names (`playwright_*`, `chrome-devtools_*`); validate with `opencode --standalone debug config` / `debug agents` (the shared background service can lag project agent discovery); `opencode reload`/`/reload` refreshes interactive sessions; headless runs use `opencode run --format json`.
- **One NIC / single node**: all data paths stay host-local (NodePort 30080, loopback port-forwards); no pod-to-pod bridge traffic.

---

## 4. Config model

Three small layers, one strict parser (`lib/config.py`, `KEY=VALUE`, no shell evaluation, comments allowed):

| Layer | File | In git? | Keys allowed |
|---|---|---|---|
| Generic | `config/defaults.env` | yes | complete reference-deployment defaults (table below) |
| Host specialization | `config/host.env` | **no (gitignored)** | **any generic key** (override) plus host-only `GPU_COUNT`, `HOST_DATA_ROOT`, `HOST_LAN_IP`, `LOCAL_APP_PORTS` |
| Tuned | `.state/tuned.env` | **no (gitignored)** | only `THREADS`, `THREADS_HTTP`, `CACHE_RAM_MB`, `REASONING_BUDGET` |
| Runtime output | `.render/`, `.state/`, `.worktrees/` | **no (gitignored)** | rendered manifests, logs/pids/tune results, slot worktrees |

Precedence: generic < host < tuned. `config/host.env.example` (tracked) is the documented template; `config/README.md` (tracked) is the public config guide (layering, key reference, derivation formulas, porting examples).

### 4.1 `config/defaults.env` (generic, checked in)

Heavily commented, publishable defaults for the reference deployment:

```dotenv
# Identity
LLM_NAMESPACE=llm-inference
QA_NAMESPACE=qa-browsers
LLM_NAME=llamacpp-qwen4
LLM_ALIAS=qwen4-35b-a3b
NODE_PORT=30080

# Fleet: one bot per LLM slot. Everything else derives from BOTS.
BOTS=4
SLOT_CTX=131072                 # per-slot context (64K..256K)
CDP_PORT_BASE=9220
GUI_PORT_BASE=3010
BROWSER_WIDTH=1440
BROWSER_HEIGHT=900

# Model / images
MODEL_REPO=unsloth/Qwen4-35B-A3B-GGUF
MODEL_QUANT=UD-Q8_K_XL
MODEL_FILE=Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf
MMPROJ_FILE=mmproj-BF16.gguf
LLAMA_IMAGE=ghcr.io/stew675/llama-cpp-rdna-boosts:full-rocm-10.2-v19-8e821c729-r483
CHROMIUM_IMAGE=lscr.io/linuxserver/chromium:latest
INIT_IMAGE=busybox:1.36.1
WALLETS=metamask,rabby

# Tunables (baseline; ./bb tune run may override via .state/tuned.env)
THREADS=16
THREADS_HTTP=8
CACHE_RAM_MB=4096
REASONING_BUDGET=8192
```

### 4.2 `config/host.env` (machine specialization, **gitignored**)

This host's file (written by `./bb init-host`):

```dotenv
GPU_COUNT=4
HOST_DATA_ROOT=/home/bartosz/workshop/k8s-gpu-cluster
HOST_LAN_IP=10.4.4.102
# Optional: let browser pods reach a local dev server / chain on the workstation
# (renders one extra egress rule to HOST_LAN_IP/32 on exactly these TCP ports)
# LOCAL_APP_PORTS=3000,5173,8545
```

Other users may additionally override any generic key here without touching tracked files (e.g., `BOTS=2`, `NODE_PORT=31080`, `MODEL_QUANT=...`, `BROWSER_WIDTH=1280`, `BROWSER_HEIGHT=800`). `config/README.md` shows examples (2-GPU laptop/workstation, custom data root, local dApp ports, smaller fleet).

`./bb init-host [--force] [--gpu-count N] [--data-root PATH] [--host-lan-ip IP]` detects `amd.com/gpu` allocatable and the node InternalIP via kubectl, defaults `--data-root` to `$HOME/workshop/k8s-gpu-cluster`, writes `config/host.env` with comments, refuses to overwrite without `--force`.

### 4.3 `.state/tuned.env` (auto-tune winner, **gitignored**)

Exactly the four tunable keys; written only by `./bb tune run`, removed by `./bb tune restore`.

### 4.4 Derivation and validation (`lib/config.py`)

| Derived | Formula |
|---|---|
| `SLOTS` | `BOTS` |
| `TOTAL_CTX` | `BOTS × SLOT_CTX` |
| `GPU_DEVICES` | `ROCm0,ROCm1,...,ROCm{GPU_COUNT-1}` |
| `TENSOR_SPLIT` | `1,1,...,1` (`GPU_COUNT` entries) |
| `MMPROJ_DEVICE` | `ROCm{GPU_COUNT-1}` (last GPU) |
| `MODELS_ROOT` / `EXT_ROOT` / `GOLDEN_ROOT` | `${HOST_DATA_ROOT}/.models`, `/.extensions`, `/.browser-golden-profile` |
| `MODEL_DIR` (derived, not a key) | `basename(MODEL_REPO)` = `Qwen4-35B-A3B-GGUF` |
| `MODEL_CONTAINER_DIR` | `/models/${MODEL_DIR}`; shard `${MODEL_QUANT}/${MODEL_FILE}`, mmproj `${MMPROJ_FILE}`; host download dir `${MODELS_ROOT}/${MODEL_DIR}` |
| `LLM_URL` | `http://127.0.0.1:${NODE_PORT}/v1` |
| Slot `i` (0..BOTS-1) | pod `chromium-${i}`, CDP `127.0.0.1:${CDP_PORT_BASE+i}`, GUI `https://127.0.0.1:${GUI_PORT_BASE+i}`, worktree `.worktrees/qa-${i}` |
| `EXTENSION_FLAGS` | `/extensions/<wallet>` joined for each wallet in `WALLETS` |
| `WINDOW_SIZE` | `${BROWSER_WIDTH},${BROWSER_HEIGHT}` |

`validate_config(cfg)` (bounds keep the reference deployment's safety envelope while allowing other hosts): `BOTS` integer 1..8; `SLOT_CTX` 65536..262144; `GPU_COUNT` integer 2..8; `NODE_PORT` 30000..32767; tunables inside `TUNABLE_GRID`; `WALLETS` non-empty safe dir names; port bases valid (`base+BOTS-1 ≤ 65535`, no overlap between CDP and GUI ranges); `BROWSER_WIDTH/HEIGHT` integers 640..3840 / 480..2160; `LOCAL_APP_PORTS` only with valid IPv4 `HOST_LAN_IP`; unknown keys rejected per layer (host layer = defaults keys ∪ host-only keys; tuned layer = 4 tunables).

---

## 5. Pod and resource design (why this is the best elegant config)

### 5.1 GPU VRAM at 4 GPUs / 4 slots (24 GiB usable per RX 7900 XTX)

- Trunk UD-Q8_K_XL shard 1 = 40.53 GB = 37.75 GiB (includes unused embedded MTP head) → **9.44 GiB/card** at 4-way tensor split.
- PLE shard 2 = 21.76 GB = **20.27 GiB** on CPU (`-ot per_layer_token_embd=CPU`), never VRAM.
- Vision on `ROCm3`: mmproj-BF16 0.841 GiB + 0.80 GiB scratch = **1.64 GiB**.
- HIP/compute overhead: **1.80 GiB/card**.
- KV: per-slot 128K = 1.70 GiB (QSA KV q8_0 1.328 + indexer K f16 0.3125 + GDN state 62.81 MiB) → 4 slots = **6.81 GiB** total.

| Card | Weights | HIP/compute | Vision | KV (standard) | **Total** | Headroom | KV (pairwise-replicated worst case) | **Total (worst)** | Headroom |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| ROCm0 | 9.44 | 1.80 | 0 | 1.70 | **12.94** | 11.06 | 3.40 | **14.64** | 9.36 |
| ROCm1 | 9.44 | 1.80 | 0 | 1.70 | **12.94** | 11.06 | 3.40 | **14.64** | 9.36 |
| ROCm2 | 9.44 | 1.80 | 0 | 1.70 | **12.94** | 11.06 | 3.40 | **14.64** | 9.36 |
| ROCm3 | 9.44 | 1.80 | 1.64 | 1.70 | **14.58** | 9.42 | 3.40 | **16.28** | 7.72 |

### 5.2 Host RAM / CPU (llama pod)

| Component | GiB |
|---|---:|
| Locked PLE (`--lazy-mode mlock`, Q8_0) | 20.27 |
| `--cache-ram 4096` | 4.00 |
| Process/compute/HTTP overhead (estimate) | ~2.0 |
| `/dev/shm` memory emptyDir (2Gi) | 2.00 |
| **Modeled total** | **~28.3** |

Requests `cpu 8 / memory 40Gi / amd.com/gpu ${GPU_COUNT}`; limits `cpu 24 / memory 80Gi / amd.com/gpu ${GPU_COUNT}`. Verify lock: `VmLck` ≈ 21,250,000 kB (~20.27 GiB); `0 kB` = silent memlock failure (on this host host memlock is only 8 MiB, so `IPC_LOCK` is mandatory). Only fallback if `IPC_LOCK` is denied: `--lazy-mode on` (recorded deviation, VmLck gate waived with explicit SKIP).

### 5.3 Browsers and node fit

4 pods × (request 500m/1Gi, limit 2 CPU/2Gi) → ≤ 8 GiB / 8 CPU, typical ~5.4 GiB; desktop 1440×900 from config. Node (94 GiB / 64 threads) worst case: llama ~28.3 GiB + browsers ≤ 8 GiB ≈ 36.3 GiB used; scheduling requests 44 GiB / 10 CPU; combined limits 88 GiB / 32 CPU. Why not other shapes:

- **2× 2-GPU replicas** need two model servers (double PLE/page cache/overhead, dual endpoints, agent split) for throughput that 4 agents cannot use (max batch B = 4).
- **4× 1-GPU replicas** exceed 24 GiB with vision + ≥ 64K context.
- **More than 4 bots** raises MoE unique-expert reads (B = 4 → 30.5; B = 8 → 57.4) and Chromium RAM with no GPU bandwidth to spare.

### 5.4 Concurrency physics

Unique experts per MoE step: `256 × (1 − (1 − 8/256)^B)` → B=4: **30.5** (3.82× single) vs B=8: 57.4 (7.18×). With 4 bots batch never exceeds 4, so per-stream decode should be at least as good as the reference's modeled 70–88 tok/s/stream at 8 streams. Tests do not hard-code tok/s; auto-tune records the measured baseline.

---

## 6. Repository layout

```text
/home/bartosz/workshop/browser-bots/
├── .context/ref.md                 # existing reference (untouched)
├── .gitignore                      # config/host.env, .state/, .render/, .worktrees/, __pycache__/
├── README.md                       # quickstart + architecture + commands + troubleshooting
├── bb                              # single executable CLI (python3)
├── config/
│   ├── README.md                   # public config guide: layers, keys, derivation, porting examples
│   ├── defaults.env                # generic defaults (checked in)
│   ├── host.env.example            # host specialization template (checked in)
│   └── host.env                    # THIS host (gitignored; ./bb init-host)
├── docs/
│   ├── plan.md                     # copy of browser-bots-plan.md
│   ├── guidelines.md               # copy of browser-bots-guidelines.md
│   └── tests-autotune.md           # copy of browser-bots-tests-autotune.md
├── agent/
│   ├── AGENTS.md                   # shared QA harness contract (copied to each worktree)
│   ├── opencode.jsonc              # slot-0 OpenCode V2 template (CDP 9220, LLM 30080)
│   └── .opencode/
│       ├── agents/web3-visual-qa.md
│       ├── agents/perf-debugger.md
│       └── skills/web3-wallet-mv3/SKILL.md
├── lib/
│   ├── __init__.py
│   ├── config.py                   # env layers, derivation, validation
│   ├── guardrails.py               # canonical llama args builder + validator + tunable grid
│   ├── manifests.py                # build(cfg) -> k8s resource dicts; render_yaml()
│   ├── fleet.py                    # port-forward supervisor, status, reset, worktrees
│   ├── preflight.py                # read-only environment gate
│   ├── static_checks.py            # offline test layer
│   ├── live_checks.py              # live test layer + deep tests
│   ├── autotune.py                 # benchmark, scoring, select, apply, rollback, reports
│   ├── extid.py                    # deterministic extension ID + lock verification
│   ├── gpuclock.py                 # sysfs sclk/DPM status (+ root set high/auto)
│   └── cdp_probe.mjs               # Node 22 WebSocket CDP navigation probe
├── tests/
│   ├── __init__.py
│   ├── test_guardrails.py          # config/guardrail/manifest/agent unit tests
│   └── test_autotune.py            # scoring/selection/env-apply/rollback unit tests
├── .render/                        # gitignored: manifests.yaml
├── .state/                         # gitignored: tuned.env, fleet/, tune/
└── .worktrees/                     # gitignored: qa-0..qa-3
```

`.gitignore`:

```gitignore
/config/host.env
/.state/
/.render/
/.worktrees/
__pycache__/
*.pyc
```

No root `AGENTS.md` (so worktrees can receive `agent/AGENTS.md` as `AGENTS.md` without conflicting with a tracked file). No Makefile, no shell scripts, no Kustomize, no `deploy/` tree.

---

## 7. Architecture and component specs

### 7.1 Pipeline

```text
config/defaults.env ─┐
config/host.env     ─┼─► lib/config.py (load, derive, validate) ─► ./bb config (print effective, --json)
.state/tuned.env    ─┘          │
                                ├─► lib/guardrails.py validate_args(cfg)
                                ├─► lib/manifests.py build(cfg) ─► ./bb render ─► .render/manifests.yaml ─► kubectl apply -f
                                ├─► lib/fleet.py slots/worktrees (opencode.jsonc per slot from agent/)
                                ├─► lib/autotune.py (renders/applies candidates via .state/tuned.env)
                                └─► lib/preflight.py / lib/live_checks.py (same derived config)
```

### 7.2 `./bb` CLI (single entrypoint, Python 3 + PyYAML)

| Command | Behavior |
|---|---|
| `./bb init-host [--force] [--gpu-count N] [--data-root PATH] [--host-lan-ip IP]` | Detect allocatable `amd.com/gpu` + node InternalIP; write `config/host.env` (refuses overwrite without `--force`) |
| `./bb config [--json]` | Print effective merged config, derivation (devices/split/slots/ports/roots), and source layer for each key; no cluster needed (uses example host fallback offline if `config/host.env` absent) |
| `./bb preflight [--strict]` | Read-only checks (§7.4); PASS/WARN/FAIL lines; exit non-zero on FAIL (or WARN with `--strict`) |
| `./bb render` | Load config, validate, build manifests, write `.render/manifests.yaml`; print one-screen summary |
| `./bb deploy` | `render` → `kubectl apply -f .render/manifests.yaml` → wait rollout of LLM Deployment and Chromium StatefulSet → print endpoints |
| `./bb delete` | `render` → `kubectl delete -f .render/manifests.yaml --ignore-not-found --wait=true` (namespaces are owned by this stack; deleting removes them and everything inside — only this stack) |
| `./bb status` | Stack resources (from manifests) + fleet status summary |
| `./bb models download` | Idempotent `hf download` (fallback `huggingface-cli`) of configured quant + mmproj into `MODELS_ROOT/MODEL_DIR`; chmod a+rX; print sizes |
| `./bb extensions verify` | Validate `${EXT_ROOT}/extensions.lock.json` + archive SHA-256 + unpacked manifest versions + deterministic IDs via `lib/extid.py`; exit non-zero on mismatch/missing lock |
| `./bb fleet up|down|status|reset <slot|all>` | Port-forward supervisor for slots 0..BOTS-1, health/status table, pod reset |
| `./bb worktrees` | Requires git repo; creates `.worktrees/qa-0..BOTS-1` detached at HEAD, renders slot `opencode.jsonc` (substitutes `127.0.0.1:9220`→slot CDP and `127.0.0.1:30080`→`NODE_PORT`), copies `agent/AGENTS.md` and `agent/.opencode/` verbatim |
| `./bb test static` | Offline test layer: unit tests + static checks + `tune check` + `tune dry-run` |
| `./bb test live [--suite all|llm|browsers|isolation|fleet|opencode] [--deep] [--strict] [--allow-reset]` | Live behavioral suites (`tests-autotune.md` §3–4) |
| `./bb tune check|dry-run|run [--fast] [--skip-behavior] [--strict-clocks] [--rounds N] [--resume]|restore` | Auto-tune (`tests-autotune.md` §5) |
| `./bb gpu-clock status|high|auto` | Read sysfs `pp_dpm_sclk` + `power_dpm_force_performance_level`; writes require root |

Offline commands (`config`, `test static`, `tune check`, `tune dry-run`) fall back to `config/host.env.example` when `config/host.env` is absent and print a note; live/deploy commands require `config/host.env`.

### 7.3 Manifests (`lib/manifests.py`)

`build(cfg)` returns resource dicts in apply order: Namespace ×2, LLM Deployment, LLM Service, browser ConfigMap, browser headless Service, browser StatefulSet, browser NetworkPolicy. Names, ports, counts, paths, devices, args, window size, and extension flags all come from `cfg`.

**LLM Deployment `llamacpp-qwen4`** (namespace `llm-inference`, labels `app: llamacpp-qwen4`):
- `replicas: 1`, `strategy.type: Recreate`, `automountServiceAccountToken: false`, `terminationGracePeriodSeconds: 30`.
- Container `llama-server`, image `cfg.LLAMA_IMAGE`, `imagePullPolicy: IfNotPresent`, capability add `["IPC_LOCK"]` only (documented fallback if denied: remove capability + `--lazy-mode on`), env `GGML_CUDA_P2P=1`.
- **Args built by `lib/guardrails.py:build_args(cfg)`** (canonical order; derived values from `cfg`, defaults shown):

```text
--model /models/Qwen4-35B-A3B-GGUF/UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf
--mmproj /models/Qwen4-35B-A3B-GGUF/mmproj-BF16.gguf
--mmproj-device ROCm3                      # last GPU (ROCm{GPU_COUNT-1})
--alias qwen4-35b-a3b
--host 0.0.0.0 --port 8080
--device ROCm0,ROCm1,ROCm2,ROCm3          # ROCm0..ROCm{GPU_COUNT-1}
--split-mode tensor
--tensor-split 1,1,1,1                     # GPU_COUNT entries of 1
--fit off
-ngl 99
--n-cpu-moe 0
-ot per_layer_token_embd=CPU
--load-mode dio
--lazy-mode mlock
-fa on
-ctk q8_0 -ctv q8_0
--parallel 4                               # BOTS
--ctx-size 524288                          # BOTS × SLOT_CTX
--no-kv-unified
-b 2048 -ub 1024
--image-max-tokens 1024
--cache-ram 4096
--threads 16
--threads-http 8
--jinja
--reasoning auto --reasoning-format deepseek --reasoning-preserve
--reasoning-budget 8192
--chat-template-kwargs {"reasoning_effort":"low","preserve_thinking":true}
--temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.01
--presence-penalty 0.5 --repeat-penalty 1.0
--metrics --slots
```

- Resources: requests `cpu "8"`, `memory "40Gi"`, `amd.com/gpu: "${GPU_COUNT}"`; limits `cpu "24"`, `memory "80Gi"`, `amd.com/gpu: "${GPU_COUNT}"`.
- Probes: httpGet `/health` on 8080 (startup 15/10/30, readiness 10/5, liveness 30/5).
- Volumes: `models` hostPath `cfg.MODELS_ROOT` type `Directory` readOnly at `/models`; `dshm` emptyDir Memory `2Gi` at `/dev/shm`.

**LLM Service `llamacpp-qwen4`**: NodePort `cfg.NODE_PORT`, port/targetPort 8080, `externalTrafficPolicy: Local`, selector `app: llamacpp-qwen4`.

**Browser ConfigMap `chromium-managed-policies`** (namespace `qa-browsers`): `policies.json` with `DeveloperToolsAvailability: 1`, `ExtensionDeveloperModeSettings: 0`, `PasswordManagerEnabled: false`, `AutofillAddressEnabled: false`, `AutofillCreditCardEnabled: false`, `MetricsReportingEnabled: false`, `DefaultNotificationsSetting: 2`, `BackgroundModeEnabled: false`.

**Browser headless Service `chromium-headless`**: `clusterIP: None`, `publishNotReadyAddresses: true`, selector `app: qa-chromium`, port 3001 → 3001 `selkies-https`.

**Browser StatefulSet `chromium`** (namespace `qa-browsers`):
- `replicas: cfg.BOTS`, `podManagementPolicy: Parallel`, `serviceName: chromium-headless`, selector/labels `app: qa-chromium`, `automountServiceAccountToken: false`, `terminationGracePeriodSeconds: 10`, pod `seccompProfile: RuntimeDefault`.
- `initContainers[seed-profile]`: image `cfg.INIT_IMAGE`; `sh -ec` copies `/golden-profile/.` to `/config/` when non-empty, `chown -R 1000:1000 /config`; securityContext `allowPrivilegeEscalation: false`, caps drop ALL + add `[CHOWN, DAC_OVERRIDE, FOWNER]`; mounts `/config`, `/golden-profile` (ro).
- Container `chromium`: image `cfg.CHROMIUM_IMAGE`, `imagePullPolicy: IfNotPresent`; securityContext `allowPrivilegeEscalation: false`, caps drop ALL + add exactly `[CHOWN, DAC_OVERRIDE, SETGID, SETUID]`; **no** `runAsNonRoot`.
- Env: `PUID=1000`, `PGID=1000`, `TZ=Etc/UTC`, `HARDEN_DESKTOP=true`, `SELKIES_USE_CPU=true|locked`, `SELKIES_ENCODER=h264enc,jpeg`, `SELKIES_FRAMERATE=15,5-30`, `SELKIES_MANUAL_WIDTH=${BROWSER_WIDTH}`, `SELKIES_MANUAL_HEIGHT=${BROWSER_HEIGHT}`, `SELKIES_AUDIO_ENABLED=false|locked`, `CHROME_CLI="--remote-debugging-port=9222 --remote-allow-origins=* --no-first-run --no-default-browser-check --disable-background-networking --disable-sync --window-size=${BROWSER_WIDTH},${BROWSER_HEIGHT} --load-extension=${EXTENSION_FLAGS} about:blank"` (no `--remote-debugging-address`).
- Port `selkies-https` 3001; resources requests `cpu 500m / memory 1Gi`, limits `cpu "2" / memory 2Gi`.
- Probes (`exec` `sh -c`): readiness `curl -sf http://127.0.0.1:9222/json/version >/dev/null && curl -skf https://127.0.0.1:3001/ >/dev/null` (8/5/3/12); liveness `curl -sf http://127.0.0.1:9222/json/version >/dev/null` (20/15/5).
- Mounts: `/config` (`profile-ephemeral` emptyDir `sizeLimit: 2Gi`), `/dev/shm` (`dshm` emptyDir Memory `sizeLimit: 512Mi`), `/extensions` (hostPath `cfg.EXT_ROOT`, `DirectoryOrCreate`, ro), managed policies file (configMap key `policies.json`, subPath, ro). Volume `golden-profile` hostPath `cfg.GOLDEN_ROOT` `DirectoryOrCreate`.

**NetworkPolicy `qa-chromium-isolation`** (namespace `qa-browsers`):
- Selector `app: qa-chromium`; `policyTypes: [Ingress, Egress]`; `ingress: []`.
- Egress 1: DNS → namespace `kube-system` label `kubernetes.io/metadata.name: kube-system` + pod `k8s-app: kube-dns`, UDP/TCP 53.
- Egress 2: public `0.0.0.0/0` except `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `100.64.0.0/10`, TCP 80/443/8545/8546.
- Egress 3 (only when `cfg.LOCAL_APP_PORTS` non-empty): to `cfg.HOST_LAN_IP/32`, TCP ports from the list.
- Nothing else; never an allow to 30080.

### 7.4 Host operations inside `lib/`

- `preflight.py` checks: kubectl reachable + node Ready; `amd.com/gpu` allocatable **equals** `GPU_COUNT` (fail with `./bb init-host --force` hint if more GPUs are available; if device plugin absent, check local `/dev/kfd` + `/dev/dri` and WARN raw-device mode not configured); no other pod requesting GPUs; NodePort `NODE_PORT` unclaimed by other namespaces; if `LOCAL_APP_PORTS` set, `HOST_LAN_IP` valid IPv4 and equals node InternalIP (WARN if different); node memory/CPU headroom (informational); CNI NetworkPolicy capability (k3s → PASS; calico/cilium detection; else WARN); model files present with minimum sizes (shard1 ≥ 40e9 B, shard2 ≥ 21e9 B in same dir, mmproj ≥ 9e8 B) else FAIL pointing to `./bb models download`; each wallet's `manifest.json` + `${EXT_ROOT}/extensions.lock.json` (WARN if absent); golden profile non-empty (WARN); host slot ports free (or owned by fleet pids); tools (`python3`+`yaml`, `kubectl`, `hf`/`huggingface-cli`, `node`≥22 optional, `opencode` optional — record version); GPU clocks state (`gpuclock`: report DPM level + active sclk; PASS/WARN if DPM ≠ high, never fail).
- `fleet.py`: `up` starts one supervised loop per slot (`kubectl port-forward -n qa-browsers --address 127.0.0.1 pod/chromium-<i> <cdp>:9222 <gui>:3001`), each in its own process group (`start_new_session=True`), pid/log files in `.state/fleet/`; kills stale pid first; waits up to 30 s for CDP readiness and prints the slot table. `down` kills each supervisor process group, waits for ports to close, removes pid files, verifies no orphan port-forward remains. `status` prints per-slot pod Ready + pid alive + CDP reachable + GUI reachable; non-zero exit if any slot down. `reset <i|all>` validates `0 <= i < BOTS` (or all), deletes pod(s), waits Ready, then polls CDP readiness through the existing forward (≤ 90 s) and reports reconnect time. `worktrees` as in CLI table; validates `agent/opencode.jsonc` has the slot-0 port defaults before substitution, copies `agent/AGENTS.md` → `$wt/AGENTS.md`, renders `$wt/opencode.jsonc`, copies `agent/.opencode/**` → `$wt/.opencode/**`.
- `extid.py`: Chrome extension ID = first 32 hex chars of `sha256(base64decode(manifest["key"]))` mapped `0-9a-f → a-p`. `verify` checks lock schema, archive SHA-256, unpacked manifest version, computed ID.
- `gpuclock.py`: reads `/sys/class/drm/card*/device/pp_dpm_sclk` and `power_dpm_force_performance_level`; `status` prints per-card DPM level, active sclk, max state; `high`/`auto` write only when euid 0, else exit with a clear message. Never invoked automatically.
- `models download`: `hf download "$MODEL_REPO" --include "$MODEL_QUANT/*" "$MMPROJ_FILE" --local-dir "$MODELS_ROOT/$MODEL_DIR"` (fallback `huggingface-cli`), idempotent, `chmod -R a+rX`.

### 7.5 OpenCode V2 workspace and prompting (`agent/`)

Grounded in OpenCode V2 docs and verified against installed **v2.4.1** (`opencode --standalone debug config` / `debug agents`).

**`agent/opencode.jsonc`** (slot-0 template; slot CDP/LLM ports substituted per worktree):
- `$schema`, `model: "local-rocm/qwen4-35b-a3b"`, `default_agent: "web3-visual-qa"`.
- `providers.local-rocm`: `package: "@opencode/ai/providers/openai-compatible"`, `settings.baseURL: "http://127.0.0.1:30080/v1"`, `compatibility.reasoningField: "reasoning_content"`, model `qwen4-35b-a3b` with `capabilities: {tools: true, input: ["text","image"], output: ["text"], reasoning: {supported: true, effort: ["low","high","xhigh"]}}`, `limit: {context: 131072, output: 32768}`.
- `mcp.servers.playwright`: `type: "local"`, `codemode: false`, `command: ["npx","-y","@playwright/mcp@latest","--cdp-endpoint","http://127.0.0.1:9220","--caps","vision,testing,network,devtools"]`.
- `mcp.servers.chrome-devtools`: `type: "local"`, `codemode: false`, `command: ["npx","-y","chrome-devtools-mcp@latest","--browserUrl","http://127.0.0.1:9220","--no-usage-statistics"]` (remote flag verified present).
- **No `skills` array**: V2 auto-discovers project `.opencode/skills/<skill-id>/SKILL.md` (directory name = skill ID, case-sensitive). No legacy V1 keys (`provider`, `npm`, top-level `mcp.<name>`).

**`agent/AGENTS.md`** (auto-loaded project instruction file; concise, shared by all agents in the worktree):
- Identity/slot: you drive one isolated Chromium pod bound to this slot; live GUI URL from slot mapping; LLM is local Qwen4-35B-A3B vision (low reasoning effort).
- Tool routing table: Playwright MCP (`playwright_*`) = all navigation, DOM/a11y-tree interaction, wallet popup switching, screenshots; Chrome DevTools MCP (`chrome-devtools_*`) = performance traces/CWV/heap/network waterfalls, only via `perf-debugger` subagent; `skill` tool = load `web3-wallet-mv3` for wallet flows.
- Hard rules: accessibility-tree-first (`browser_snapshot`) with element refs; screenshots only for visual truth; never > 4 screenshots in context (write pixel/CSS findings as text and discard stale images); zero fabricated passes — every verdict needs direct tool evidence; testnet-only chain guardrail (never approve Ethereum mainnet chainId 1 or Solana mainnet-beta; verify chainId/network/amount before signing); never export/print private keys or seed phrases; stop and escalate with `HUMAN_TAKEOVER_REQUIRED | Live Browser: https://127.0.0.1:301<slot> | Reason: ...` on CAPTCHA/security prompt/broken auth.
- Loop discipline: if the same action fails twice, change approach or escalate; never repeat an identical failing tool call; prefer short reasoning.

**`agent/.opencode/agents/web3-visual-qa.md`** (primary agent; markdown body = system prompt):
```yaml
---
description: Primary visual frontend and Web3 dApp QA engineer driving Playwright MCP on the assigned Chromium slot.
mode: primary
model: local-rocm/qwen4-35b-a3b#low
steps: 50
permissions:
  - { action: edit, resource: "*", effect: deny }
  - { action: shell, resource: "*", effect: deny }
  - { action: "chrome-devtools_*", resource: "*", effect: deny }
  - { action: subagent, resource: "*", effect: deny }
  - { action: subagent, resource: perf-debugger, effect: allow }
---
```
Body prompt structure: role & scope; operating loop (restate task → load wallet skill when wallet auth/signing involved → navigate → snapshot → act by ref → verify state via snapshot + console/network + screenshot only when visual truth needed → record evidence); visual QA checklist (desktop 1440×900 + mobile viewport, clipped/overlapping elements, contrast, garbled token decimals, modal focus, zero uncaught console errors, zero failed 4xx/5xx/RPC responses); delegation brief template for `perf-debugger` (URL, scenario, what to measure, time window, ask for metrics + trace summary + root cause with file:line); report schema (verdict PASS/FAIL per check, exact repro steps, console/RPC errors, visual defects with evidence, optional Playwright regression test snippet); stop conditions.

**`agent/.opencode/agents/perf-debugger.md`** (subagent; fresh context, background, reports back to parent):
```yaml
---
description: Read-only Chrome DevTools MCP specialist for performance traces, Core Web Vitals, and CDP network/heap diagnosis on the already-open slot browser.
mode: subagent
model: local-rocm/qwen4-35b-a3b#low
steps: 25
permissions:
  - { action: edit, resource: "*", effect: deny }
  - { action: shell, resource: "*", effect: deny }
  - { action: "playwright_*", resource: "*", effect: deny }
  - { action: subagent, resource: "*", effect: deny }
  - { action: "chrome-devtools_*", resource: "*", effect: allow }
  - { action: read, resource: "*", effect: allow }
---
```
Body prompt structure: read-only analyst on the same Chromium (no competing browser, no navigation that changes app state, no wallet actions); procedure (confirm target URL/title → capture trace while reproducing → record LCP/CLS/INP, long tasks, failed RPC/WS frames, heap snapshot if leak suspected); return format (metrics table, findings with file:line, root cause, concrete recommendations, evidence/trace paths); stop when brief answered.

**`agent/.opencode/skills/web3-wallet-mv3/SKILL.md`** (skill ID `web3-wallet-mv3` from directory; auto-discovered and advertised via `description`):
- Frontmatter: `name: Web3 Wallet MV3 Playbook`, trigger-rich `description: Use when a Web3 dApp flow involves connecting a wallet, SIWE sign-in, switching networks, token approvals, or signing/confirming transactions in MetaMask, Rabby, or Phantom on the assigned Chromium slot.`
- Body: when-to-load rule; popup discovery via `playwright_browser_tabs (list)` → switch to `chrome-extension://<id>/notification.html|popup.html`; direct extension page (`chrome-extension://<id>/home.html`) for unlock/network; deterministic IDs come from pinned manifests (`./bb extensions verify`); unlock with disposable testnet password; chain/network verification table (EVM vs Solana disambiguation for Phantom, chainId allowlist = local Anvil/Hardhat/Surfpool or designated testnet, reject mainnet); approval checklist (origin, spender, amount, network, gas) before Confirm; MetaMask re-lock recovery (if password field appears inside notification, unlock and re-check pending queue); failure handling table (popup missing → list tabs, disabled button → snapshot, chain mismatch → switch/ask, CAPTCHA → human takeover); post-test hygiene (reset via `./bb fleet reset <slot>` from repo root, never patch IndexedDB by hand); concise final checklist.

**Validation/ops rules:** after editing configs, watcher reloads; `/reload` or `opencode reload` forces; deterministic CLI validation uses `opencode --standalone debug config` and `opencode --standalone debug agents` (the shared service can show stale project agents); headless runs use `opencode run --format json --agent web3-visual-qa` (avoid `ask` permission effects in QA agents so headless runs never block); escalation to deeper reasoning uses model variant override `local-rocm/qwen4-35b-a3b#high` (never `medium`).

### 7.6 Public-facing README and config guide

- `README.md` sections (concise, publishable): what it is + text architecture diagram; requirements (single-node k8s/k3s with NetworkPolicy CNI, AMD device plugin or raw devices, model download size, OpenCode V2); quickstart (`init-host → preflight → models download → deploy → fleet up → worktrees → validate opencode`); configuration summary linking `config/README.md`; slot map + live GUI URLs; OpenCode agents/skills usage + `#high` escalation + validation commands; tests & auto-tune commands; troubleshooting table (from guidelines §10); non-goals.
- `config/README.md` sections: config layers (generic / host / tuned), precedence, full key reference table with defaults and meaning, derivation formulas (devices, split, slots, ctx, ports, paths, window size), host-only keys, porting examples (2-GPU/2-bot workstation with 64K slots and different data root/ports; local dApp egress via `LOCAL_APP_PORTS`), what is gitignored and why, how auto-tune writes `.state/tuned.env`.

---

## 8. Behavioral tests (summary — full matrix in `browser-bots-tests-autotune.md`)

- **L0+L1 static (`./bb test static`, no cluster):** generic config tests (defaults derive 4 GPUs/4 bots/4 slots/524288/ports/dims; generic variants with `GPU_COUNT=2`, `BOTS=2`, `SLOT_CTX=65536` derive correctly; host layer may override generic keys; unknown keys and out-of-bounds rejected); manifest builder assertions (single LLM Deployment/Service 30080, StatefulSet replicas `BOTS`, security context/probes/volumes, NetworkPolicy, derived devices/split/mmproj/GPU resource, BROWSER dims, optional local-app egress); guardrail arg validation; forbidden-token scan; `agent/opencode.jsonc` V2 semantics (no skills array, no V1 keys); agent/skill markdown validation (valid V2 frontmatter, model variant `#low`, `steps`, allow/deny-only permission rules, required phrases); gitignore + git check-ignore; `./bb config` output; extid known-answer; autotune unit tests; `./bb tune check` + `dry-run`.
- **L2 live (`./bb test live`, cluster required):**
  - `llm`: rollout/health/models/slots=4, VmLck + memory + restarts, text/streaming/tool-call, tiny + window-size vision, 4-way concurrent nonce isolation ×3 rounds, informational `medium` effort check, prefix-cache soft check, single-server assertion.
  - `browsers`: 4 pods Ready; CDP ports report Chromium; loopback-bound proof via `/proc/net/tcp` listener `127.0.0.1:9222` and pod-IP unreachable; Selkies HTTPS 200; `cdp_probe.mjs` `data:` page navigation; deterministic extension ID page load when extensions+lock exist (else SKIP); `fleet reset 3` only with `--allow-reset`.
  - `isolation`: from `chromium-0`, blocked to host:30080, RFC1918, metadata, service CIDR, LLM pod IP; DNS resolves; public 443 allowed (`ALLOW_PUBLIC_EGRESS=0` to SKIP); explicit CNI failure message.
  - `fleet`: `./bb fleet down` leaves no orphan processes/ports; `up`/`status`; `./bb worktrees` produces exactly `qa-0..3` with slot configs + AGENTS.md + `.opencode`; invalid reset rejected; restores initial forward state.
  - `opencode`: `opencode --standalone debug config` in `.worktrees/qa-0` exit 0 with project config values; `opencode --standalone debug agents` lists `web3-visual-qa` (primary, variant low) and `perf-debugger` (subagent) with expected permission entries; MCP help flags informational.
- **L3 deep (`./bb test live --deep`):** ~100K-token long-context slot isolation without cross-slot slowdown; Playwright MCP smoke; headless OpenCode `opencode run --format json` end-to-end; wallet unlock flow.

Every probe prints `PASS|FAIL|SKIP <ID> <name> — <detail>`; SKIPs need reasons and become failures under `--strict`; timeouts are explicit; no fabricated passes.

---

## 9. Auto-tune (summary — full spec in `browser-bots-tests-autotune.md` §5)

- **Pinned:** everything except `THREADS`, `THREADS_HTTP`, `CACHE_RAM_MB`, `REASONING_BUDGET`; `lib/guardrails.py` validates the complete rendered args list (required values incl. derived devices/split/ctx, forbidden flags, unknown/duplicate flags).
- **Grid:** `THREADS ∈ {8,12,16}` (baseline 16), `THREADS_HTTP ∈ {4,8}` (8), `CACHE_RAM_MB ∈ {2048,4096,8192}` (4096), `REASONING_BUDGET ∈ {4096,8192}` (8192, behavior-canary stage only).
- **Flow:** preflight (health, slots, VmLck, memory, clock warm-up/record) → baseline bench → coordinate descent over perf axes (≤ 7 restarts incl. baseline) → cache-ram rule → canary-gated reasoning-budget → write all four winning keys to `.state/tuned.env` (if all four equal `defaults.env`, remove the file instead) → re-render via `./bb render` → `kubectl apply -f .render/manifests.yaml` → rollout → smoke verify. Any failure or interrupt restores last-good `.state/tuned.env` (or removes it), re-applies, verifies, exits non-zero with report. `./bb tune restore` returns to baseline. `--resume` reuses recorded results, recomputes selection, re-applies/verifies winner without re-benchmarking.
- **Benchmark:** solo decode, 4-concurrent-stream with unique nonces (primary metric aggregate decode tok/s, nonce gate), ~16K prefill, mixed TTFT p95, repeated 8K prefix-reuse ratio, window-size vision gate, tool-call gate, 10-check canary suite for reasoning budget. GPU clock gate: active sclk ≥ 2000 MHz after warm-up (DPM level recorded; this host is DPM `high` already).
- **Artifacts (gitignored):** `.state/tuned.env`, `.state/tune/runs.jsonl`, `latest.json`, `report.md`.

---

## 10. Implementation order

| Milestone | Work | Gate |
|---|---|---|
| **M0** | Read all four docs; inspect cluster read-only (GPUs 4, IP 10.4.4.102, namespaces absent, 30080 free, DPM high); confirm OpenCode v2.4.1 behavior via `opencode --standalone debug config/agents`; expected `config/host.env` values | notes recorded; no silent deviations |
| **M1** | `lib/config.py`, `lib/guardrails.py`, `lib/manifests.py`, `bb` (`init-host`, `config`, `render`, `preflight`), `lib/static_checks.py`, `tests/test_guardrails.py`, `config/README.md`, `config/host.env.example` | `./bb init-host`; `./bb config`; `./bb render` valid; static checks for config/manifests/guardrails pass |
| **M2** | `lib/fleet.py`, `extid.py`, `gpuclock.py`, `preflight.py`, `live_checks.py`, `agent/**` (AGENTS.md, opencode.jsonc, agents, skill), `lib/autotune.py` + `tests/test_autotune.py`, README, docs copies | `./bb test static` fully passes (incl. tune unit tests/dry-run) |
| **M3** | `./bb preflight`; `./bb models download` if missing; `./bb deploy`; `./bb fleet up`; `./bb worktrees`; `./bb test live`; fix real issues | live suite passes with only documented SKIPs; measured outputs recorded |
| **M4** | Live `./bb tune run`; verify `.state/tuned.env` + reports + smoke; verify `./bb tune restore`; finish with `./bb tune run --resume` to restore/verify winner | unit tests + dry-run pass; final state verified winner or baseline |
| **M5** | Final docs, `git init` + initial commit, final report | all acceptance criteria below |

If cluster/model unavailable at M3–M4, finish M1/M2/M4-offline/M5 and report exact blocked commands — never fabricate live/tuned results.

---

## 11. Definition of done

1. `./bb test static` exits 0 on a fresh clone with only `config/defaults.env` + `config/host.env.example` (and also passes with `config/host.env` present).
2. `./bb config` clearly shows merged values, derivation, and sources; `./bb render` produces `.render/manifests.yaml` with one LLM Deployment (`llamacpp-qwen4`, GPU resource = `GPU_COUNT`, derived device list/split/mmproj, args pass guardrails), one Service on NodePort 30080, Chromium StatefulSet `replicas: 4`, NetworkPolicy, namespaces; other configs (GPU_COUNT=2/BOTS=2) derive cleanly in unit tests.
3. `./bb test live` passes with only operator-dependent SKIPs (extensions/golden profile, optional tools, reset not allowed, deep-only), each listed with reason.
4. `./bb fleet up/status/down/reset` and `./bb worktrees` work for slots 0..3; `down` leaves no orphan port-forward; `.worktrees/qa-0..3` contain `opencode.jsonc` (slot CDP + 30080), `AGENTS.md`, `.opencode/agents/*.md`, `.opencode/skills/web3-wallet-mv3/SKILL.md`; `opencode --standalone debug agents` lists both custom agents with expected permissions/variant.
5. `./bb tune check`, `dry-run`, live `run` complete with `.state/tuned.env` effective or cleanly absent, `.state/tune/{runs.jsonl,latest.json,report.md}` written, post-apply smoke passed; `./bb tune restore` verified.
6. `config/host.env`, `.state/`, `.render/`, `.worktrees/` are ignored by git; `config/host.env.example` + `config/README.md` explain every key and host-layer override.
7. Docs (`docs/plan.md`, `docs/guidelines.md`, `docs/tests-autotune.md`), README exist and match implementation; git repo initialized with initial commit (no push).
8. Final report: files, PASS/FAIL/SKIP counts with reasons, measured numbers (VmLck, memory, decode/prefill, vision/tool-call), deviations with justification, remaining operator actions (extensions + lock, golden profile).

---

## 12. Risks, assumptions, non-goals

| Risk / assumption | Handling |
|---|---|
| Qwen4 weights absent (~62 GB) | `./bb models download`; preflight FAIL until present |
| Extensions absent/unverified | operator supplies archives + `${EXT_ROOT}/extensions.lock.json`; tests SKIP; never auto-download extensions |
| OpenCode shared service stale project agents | validate with `opencode --standalone debug config/agents`; `opencode reload`/`/reload` for interactive sessions |
| OpenCode schema drift beyond v2.4.1 | adapt keys preserving semantics; document in docs/guidelines |
| GPU clocks idle at zero load | DPM level already `high` on this host; autotune warms up and requires active sclk ≥ 2000 MHz; `./bb gpu-clock high` for other hosts |
| Image tag or pinned flags differ | stop and report; no silent substitution |
| NetworkPolicy not enforced | k3s kube-router expected; isolation suite fails with explicit CNI message |
| Auto-tune noise | medians over rounds, 3% threshold, gate failures reject, baseline fallback, idle host |
| `IPC_LOCK` denied | documented fallback `--lazy-mode on`; VmLck gate waived with SKIP |
| GPU count changes | `./bb preflight` fails when allocatable ≠ `GPU_COUNT`; `./bb init-host --force` |
| Test side effects | reset test only with `--allow-reset`, only slot 3; fleet suite restores prior forward state |

**Non-goals:** dual-2GPU overlay/pool-b, second LLM pod, 8/10-bot fleet, grounding sidecar, model/quant/context changes for this host, MTP, router/WebUI/Easy Dataset, modifying `/home/bartosz/workshop/k8s-gpu-cluster` (only writing configured data folders).

---

## 13. References

- `/home/bartosz/workshop/browser-bots/.context/ref.md`
- OpenCode V2 docs: `https://opencode.ai/docs/agents`, `/skills`, `/permissions`, `/config`, `/mcp-servers`
- `/home/bartosz/workshop/k8s-gpu-cluster/` (read-only conventions reference)
- Companion plan docs in `/home/bartosz/.opencode/plan/`: `browser-bots-guidelines.md`, `browser-bots-tests-autotune.md`, `browser-bots-implementer-prompt.md`.
