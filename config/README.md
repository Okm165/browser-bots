# Configuration

Three small layers, one strict parser (`lib/config.py`). Everything else in the
deployment is derived from these keys — there are no duplicated paths, ports or
arg lists elsewhere.

| Layer | File | In git? | May contain |
|---|---|---|---|
| Generic | `config/defaults.env` | yes | complete reference-deployment defaults |
| Host specialization | `config/host.env` | **no** (gitignored) | any generic key override + host-only keys |
| Tuned | `.state/tuned.env` | **no** (gitignored) | only `THREADS`, `THREADS_HTTP`, `CACHE_RAM_MB`, `REASONING_BUDGET` |

Precedence: `defaults.env` < `config/host.env` < `.state/tuned.env`.
Format: `KEY=VALUE`, `#` comments, no shell evaluation; unknown keys per layer
are rejected. Run `./bb init-host` to create `config/host.env` and
`./bb config` to print the effective merged values, derivation and sources.

## Key reference (`config/defaults.env`)

| Key | Default | Meaning |
|---|---|---|
| `LLM_NAMESPACE` | `llm-inference` | namespace for the single llama.cpp pod (PSA privileged for `IPC_LOCK`) |
| `QA_NAMESPACE` | `qa-browsers` | namespace for Chromium pods + NetworkPolicy |
| `LLM_NAME` | `llamacpp-qwen4` | Deployment/Service name |
| `LLM_ALIAS` | `qwen4-35b-a3b` | served model alias (OpenAI API) |
| `NODE_PORT` | `30080` | NodePort for the LLM Service (30000..32767) |
| `BOTS` | `4` | Chromium pods = LLM slots (1..8) |
| `SLOT_CTX` | `131072` | per-slot context (65536..262144) |
| `CDP_PORT_BASE` / `GUI_PORT_BASE` | `9220` / `3010` | host port for slot `i` = base + `i` |
| `BROWSER_WIDTH` / `BROWSER_HEIGHT` | `1440` / `900` | Chromium window + Selkies desktop size |
| `MODEL_REPO` | `unsloth/Qwen4-35B-A3B-GGUF` | Hugging Face repo |
| `MODEL_QUANT` | `UD-Q8_K_XL` | quant subdirectory |
| `MODEL_FILE` | `Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf` | shard 1 filename |
| `MMPROJ_FILE` | `mmproj-BF16.gguf` | vision projector filename |
| `LLAMA_IMAGE` | pinned `ghcr.io/stew675/llama-cpp-rdna-boosts:...r483` | llama.cpp ROCm image |
| `CHROMIUM_IMAGE` | `lscr.io/linuxserver/chromium:latest` | unbranded Chromium + Selkies |
| `INIT_IMAGE` | `busybox:1.36.1` | golden-profile seeding init container |
| `WALLETS` | `metamask,rabby` | unpacked extension dirs under `EXT_ROOT` |
| `THREADS` / `THREADS_HTTP` | `16` / `8` | llama tunables (auto-tune grid) |
| `CACHE_RAM_MB` | `4096` | prompt prefix cache MiB (grid 2048/4096/8192) |
| `REASONING_BUDGET` | `8192` | reasoning token budget (grid 4096/8192) |

## Host-only keys (`config/host.env`)

| Key | Example (this host) | Meaning |
|---|---|---|
| `GPU_COUNT` | `4` | GPUs to shard across (2..8); must equal allocatable `amd.com/gpu` |
| `HOST_DATA_ROOT` | `/home/bartosz/workshop/k8s-gpu-cluster` | parent of `.models`, `.extensions`, `.browser-golden-profile` |
| `HOST_LAN_IP` | `10.4.4.102` | node/workstation IPv4 |
| `LOCAL_APP_PORTS` | *(unset)* `3000,5173,8545` | optional: allow browser egress to `HOST_LAN_IP/32` on these TCP ports |

## Derivation (`lib/config.py`)

- `SLOTS = BOTS`; `TOTAL_CTX = BOTS × SLOT_CTX`
- `GPU_DEVICES = ROCm0,...,ROCm{GPU_COUNT-1}`; `TENSOR_SPLIT = 1,...,1` (same count)
- `MMPROJ_DEVICE = ROCm{GPU_COUNT-1}` (last GPU)
- `MODELS_ROOT = HOST_DATA_ROOT/.models`; `EXT_ROOT = HOST_DATA_ROOT/.extensions`;
  `GOLDEN_ROOT = HOST_DATA_ROOT/.browser-golden-profile`
- `MODEL_DIR = basename(MODEL_REPO)`; container paths `/models/${MODEL_DIR}/...`
- `LLM_URL = http://127.0.0.1:${NODE_PORT}/v1`
- slot `i`: pod `chromium-${i}`, CDP `127.0.0.1:${CDP_PORT_BASE+i}`,
  GUI `https://127.0.0.1:${GUI_PORT_BASE+i}`, worktree `.worktrees/qa-${i}`
- `EXTENSION_FLAGS = /extensions/<wallet>` for each wallet in `WALLETS`
- `WINDOW_SIZE = ${BROWSER_WIDTH},${BROWSER_HEIGHT}`

The llama args (`lib/guardrails.py`) are built from these derivations; preflight
fails if `GPU_COUNT` differs from the node's allocatable GPUs.

## Porting example (another host)

`config/host.env` on a 2-GPU / 2-bot workstation with 64K slots and different ports:

```dotenv
GPU_COUNT=2
HOST_DATA_ROOT=/srv/browser-bots-data
HOST_LAN_IP=192.168.1.50
BOTS=2
SLOT_CTX=65536
NODE_PORT=31080
CDP_PORT_BASE=9320
GUI_PORT_BASE=3110
BROWSER_WIDTH=1280
BROWSER_HEIGHT=800
# LOCAL_APP_PORTS=3000,5173,8545
```

That renders `--device ROCm0,ROCm1 --tensor-split 1,1 --mmproj-device ROCm1`,
`amd.com/gpu: "2"`, `--parallel 2 --ctx-size 131072`, two Chromium replicas,
and host ports `9320..9321` / `3110..3111`. Validate any host with
`./bb config && ./bb render && ./bb preflight`.

## Why gitignored

Host paths, GPU counts, LAN IPs, tuned results, rendered manifests, port-forward
state and slot worktrees are machine-specific or runtime artifacts. Keeping them
out of git makes the public repo portable and safe to share; only generic
defaults, the documented example and the config guide are tracked.

## Auto-tune

`./bb tune run` benchmarks `.state/tuned.env` candidates (four tunables only),
validates every render through `lib/guardrails.py`, applies the winner, and
writes `.state/tune/{runs.jsonl,latest.json,report.md}`. `./bb tune restore`
removes `.state/tuned.env`, re-renders, applies and smoke-verifies the baseline.
