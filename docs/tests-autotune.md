# Browser Bots — Behavioral Tests and Auto-Tune Specification

**Date:** 2026-12-16 (rev 3 — minimal `./bb` architecture, generic config tests, OpenCode V2 validation)
**Parent plan:** `browser-bots-plan.md` (this directory)
**Applies to:** `/home/bartosz/workshop/browser-bots` — single `llamacpp-qwen4` (all available GPUs, 4 slots) + 4 `chromium` pods.

This file is the complete contract for `lib/static_checks.py`, `lib/live_checks.py`, `tests/`, and `lib/autotune.py`. Never weaken an assertion, never turn a failure into a pass. Every skipped probe prints `SKIP <ID>: <reason>` and is counted.

---

## 1. Layers and commands

| Layer | Command | Needs cluster? | Purpose |
|---|---|---|---|
| L0 static | `./bb test static` | no | Config/guardrail/manifest/agent/hygiene checks + unit tests |
| L1 offline autotune | included in `./bb test static` (`tests/test_guardrails.py`, `tests/test_autotune.py`, `./bb tune check`, `./bb tune dry-run`) | no | Validator, derivation, scoring/selection, env-file apply/rollback logic |
| L2 live | `./bb test live [--suite all|llm|browsers|isolation|fleet|opencode]` | yes | Real behavior of LLM, browsers, isolation, fleet, OpenCode integration |
| L3 deep | `./bb test live --deep` | yes | Long-context slot isolation, Playwright MCP end-to-end, wallet flow |

Global options for `./bb test live`: `--strict` (SKIP → FAIL), `--allow-reset` (enable slot-3 reset test), `--verbose`. Env: `ALLOW_PUBLIC_EGRESS=1` default (set `0` on an offline node to SKIP ISO-05), `REQUEST_TIMEOUT=180`.

Exit codes: `0` all executed tests passed (SKIPs allowed unless `--strict`), `1` at least one FAIL, `2` setup/usage error (kubectl missing, missing host.env, etc.). Output: `PASS|FAIL|SKIP <ID> <name> — <detail>` per test, final counts. A failed prerequisite causes dependent tests to be `SKIP prerequisite <ID> failed` — never PASS.

Implementation rules:

- All checks live in Python (`urllib.request`, `concurrent.futures`, `subprocess`, `unittest`); no host `curl`/`jq` dependency. `kubectl` is invoked with timeouts. Host-side CDP navigation uses `lib/cdp_probe.mjs` via `node` (≥ 22, optional → SKIP if absent).
- Tests never mutate resources outside `llm-inference`, `qa-browsers`, `.worktrees/`, `.state/`, and temp dirs; only `chromium-3` may be deleted, and only under `--allow-reset`.
- Live requests use low temperature (`0.2`) for deterministic assertions; server defaults are unchanged. PNG fixtures are generated in memory/temp with Python stdlib (`zlib`, `struct`).
- Offline tests use `config/defaults.env` + `config/host.env.example` as the fixture host layer (works on a fresh clone without `config/host.env`); if `config/host.env` exists, config-only tests also validate it.

---

## 2. L0 static checks (`lib/static_checks.py`)

### 2.1 Config derivation tests (`tests/test_guardrails.py`)

| ID | Assertion |
|---|---|
| C-01 | `defaults.env` + `host.env.example` load cleanly; derived for the reference defaults: `SLOTS=4`, `TOTAL_CTX=524288`, `GPU_DEVICES="ROCm0,ROCm1,ROCm2,ROCm3"`, `TENSOR_SPLIT="1,1,1,1"`, `MMPROJ_DEVICE="ROCm3"`, `MODELS_ROOT=/home/bartosz/workshop/k8s-gpu-cluster/.models`, `EXT_ROOT=.../.extensions`, `GOLDEN_ROOT=.../.browser-golden-profile`, `LLM_URL=http://127.0.0.1:30080/v1`, slot 3 → CDP 9223 / GUI 3013, `EXTENSION_FLAGS=/extensions/metamask,/extensions/rabby`, `WINDOW_SIZE="1440,900"`, `MODEL_DIR="Qwen4-35B-A3B-GGUF"` |
| C-02 | Generic derivation: with host overrides `GPU_COUNT=2`, `BOTS=2`, `SLOT_CTX=65536` → devices `ROCm0,ROCm1`, split `1,1`, mmproj `ROCm1`, GPU resource `"2"`, `--parallel 2`, `--ctx-size 131072`, 2 browser replicas, slot ports `CDP_PORT_BASE`..`+1` and `GUI_PORT_BASE`..`+1`, 2 worktrees |
| C-03 | Layer rules: host layer may override any generic key (`BOTS=2`, `NODE_PORT=31080`, `BROWSER_WIDTH=1280`) and add host-only keys; host layer cannot add unknown keys (`FOO=1`) and tuned layer only accepts the four tunables (`BOTS=8` rejected); malformed lines rejected; values are not shell-evaluated (`$(...)` stays literal) |
| C-04 | Precedence `defaults < host < tuned`: tuned `THREADS=8` overrides defaults/host; missing `config/host.env` raises `ConfigError` mentioning `./bb init-host` for required commands; `./bb config` prints effective values + source layers; offline commands fall back to the example host layer with a printed note |
| C-05 | `validate_config` rejects: `BOTS` 0 or 9; `SLOT_CTX` 32768 or 524288; `GPU_COUNT` 0, 1, 9, non-int; `NODE_PORT` 80 or 40000; out-of-grid tunables; overlapping/invalid port bases; bad `BROWSER_WIDTH/HEIGHT`; `LOCAL_APP_PORTS` without valid IPv4 `HOST_LAN_IP`; non-numeric ports |
| C-06 | `config/host.env.example` parses with zero unknown keys; `config/defaults.env` contains all keys referenced by `lib/config.py` and no unknown keys |

### 2.2 Manifest builder assertions (`lib/static_checks.py`, using example host config)

`build(cfg)` returns resource dicts; checks inspect dicts directly and also verify `yaml.safe_dump_all` round-trips.

| ID | Assertion |
|---|---|
| R-01 | Namespaces `llm-inference` (PSA enforce `privileged`) and `qa-browsers` (enforce `baseline`, warn `baseline`) |
| R-02 | Exactly one Deployment: `llamacpp-qwen4` in `llm-inference`, `replicas: 1`, one container `llama-server` |
| R-03 | No other Deployments/StatefulSets/Pods/Services; every Service port ≠ 30081; no `pool` labels/keys anywhere |
| R-04 | One LLM Service `llamacpp-qwen4`: `type: NodePort`, `nodePort: 30080`, port 8080 → targetPort 8080, `externalTrafficPolicy: Local`, selector matches Deployment labels |
| R-05 | Container `args` pass `guardrails.validate_args(args, cfg)` with 0 problems, and for example config contain derived `ROCm0,ROCm1,ROCm2,ROCm3`, split `1,1,1,1`, mmproj device `ROCm3`, `--parallel 4`, `--ctx-size 524288`, `--no-kv-unified`, `--fit off`, `--cache-ram 4096`, `--threads 16`, `--threads-http 8`, `--reasoning-budget 8192`, `-b 2048`, `-ub 1024`, `--image-max-tokens 1024`, reasoning kwargs `{"reasoning_effort":"low","preserve_thinking":true}`, `--presence-penalty 0.5` |
| R-06 | Image equals pinned r483 tag, `imagePullPolicy: IfNotPresent`, capability add exactly `["IPC_LOCK"]` |
| R-07 | Requests `cpu "8"`, `memory "40Gi"`, `amd.com/gpu "4"`; limits `cpu "24"`, `memory "80Gi"`, `amd.com/gpu "4"`; env `GGML_CUDA_P2P: "1"` |
| R-08 | Probes: httpGet `/health` on 8080 for startup (15/10/30), readiness (10/5), liveness (30/5) |
| R-09 | Volumes: `models` hostPath == `cfg.MODELS_ROOT` type `Directory` readOnly at `/models`; `dshm` emptyDir Memory `sizeLimit: 2Gi` at `/dev/shm`; `automountServiceAccountToken: false`; `strategy.type: Recreate` |
| R-10 | One StatefulSet `chromium` in `qa-browsers`: `replicas: 4`, `podManagementPolicy: Parallel`, `serviceName: chromium-headless`, selector/labels `app: qa-chromium` |
| R-11 | Chromium securityContext: `allowPrivilegeEscalation: false`; caps drop `["ALL"]`, add exactly `{CHOWN, DAC_OVERRIDE, SETGID, SETUID}`; no `runAsNonRoot`; pod `seccompProfile.type: RuntimeDefault`; pod `automountServiceAccountToken: false`; `terminationGracePeriodSeconds: 10` |
| R-12 | Env: `PUID=1000`, `PGID=1000`, `TZ=Etc/UTC`, `HARDEN_DESKTOP=true`, `SELKIES_USE_CPU=true\|locked`, `SELKIES_ENCODER=h264enc,jpeg`, `SELKIES_FRAMERATE=15,5-30`, `SELKIES_MANUAL_WIDTH=1440`, `SELKIES_MANUAL_HEIGHT=900`, `SELKIES_AUDIO_ENABLED=false\|locked`; `CHROME_CLI` has `--remote-debugging-port=9222`, `--window-size=1440,900`, `--load-extension=/extensions/metamask,/extensions/rabby`, and **no** `--remote-debugging-address` |
| R-13 | Probes are `exec` `sh -c` calling `curl` on `http://127.0.0.1:9222/json/version` (readiness also `https://127.0.0.1:3001/`); no `httpGet` probe on 9222 |
| R-14 | Resources requests `cpu 500m / memory 1Gi`, limits `cpu "2" / memory 2Gi`; initContainer `seed-profile` image `busybox:1.36.1`, caps drop ALL + add `{CHOWN, DAC_OVERRIDE, FOWNER}`, `allowPrivilegeEscalation: false`, copies golden profile + `chown -R 1000:1000 /config` |
| R-15 | Volumes: `profile-ephemeral` emptyDir `sizeLimit: 2Gi` at `/config`; `dshm` emptyDir Memory `sizeLimit: 512Mi` at `/dev/shm`; `extensions` hostPath == `cfg.EXT_ROOT` (`DirectoryOrCreate`, readOnly at `/extensions`); `golden-profile` hostPath == `cfg.GOLDEN_ROOT` (`DirectoryOrCreate`); managed policies configMap key `policies.json` subPath at `/etc/chromium/policies/managed/policies.json` |
| R-16 | ConfigMap `chromium-managed-policies` in `qa-browsers`: `policies.json` parses with exact keys/values from plan §7.3 |
| R-17 | Headless Service `chromium-headless`: `clusterIP: None`, `publishNotReadyAddresses: true`, selector `app: qa-chromium`, port 3001 → 3001 `selkies-https` |
| R-18 | NetworkPolicy `qa-chromium-isolation` in `qa-browsers`: selector `app: qa-chromium`; policyTypes `[Ingress, Egress]`; `ingress: []`; egress = DNS rule (namespace `kube-system` label + pod `k8s-app: kube-dns`, UDP/TCP 53) + public rule (`0.0.0.0/0` except `10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10`, TCP 80/443/8545/8546); no local-app rule when `LOCAL_APP_PORTS` unset |
| R-19 | LLM pod has exactly one container (no proxy/sidecar/router) |
| R-20 | Generic host variants: building with `GPU_COUNT=2`, `BOTS=2`, `SLOT_CTX=65536` yields `--device ROCm0,ROCm1`, `--tensor-split 1,1`, `--mmproj-device ROCm1`, `amd.com/gpu "2"`, `--parallel 2`, `--ctx-size 131072`, StatefulSet `replicas: 2`; `BROWSER_WIDTH=1280`, `BROWSER_HEIGHT=800` propagate to env + `CHROME_CLI --window-size=1280,800`; setting `LOCAL_APP_PORTS=3000,5173,8545` adds exactly one egress rule to `HOST_LAN_IP/32` on TCP 3000/5173/8545 |

### 2.3 Repo/hygiene/agent assertions

| ID | Assertion |
|---|---|
| H-01 | Forbidden-token scan over tracked text files excluding `docs/`, `.context/`, `.state/`, `.render/`, `.worktrees/`: no `9224`..`9229`, `3014`..`3019`, `30081`, `dual-2gpu`, `pool-b`, `LLM_MODE`, `parallel 8`, `--spec-type`, `draft-mtp`, `--mmap`, `--direct-io`, `--mlock`, `--kv-unified`, `patch-tuned`. Files that define/test forbidden lists (`lib/guardrails.py`, `lib/static_checks.py`, `tests/test_*.py`) either construct literals dynamically or sit in an explicit path allowlist with a comment |
| H-02 | No hard-coded host paths/counts/ports in `lib/manifests.py` or `lib/guardrails.py`: hostPath values, device list, tensor split, mmproj device, GPU count, replicas, `--parallel`, `--ctx-size`, window size, ports must come from `cfg` (grep for literal `k8s-gpu-cluster`, `30080`, `9220`, `3010`, `ROCm3` in those two files = 0 hits) |
| H-03 | `agent/opencode.jsonc` (JSONC parse) V2 semantics: `$schema`, `model == "local-rocm/qwen4-35b-a3b"`, `default_agent == "web3-visual-qa"`; provider `local-rocm` package `@opencode/ai/providers/openai-compatible`, baseURL `http://127.0.0.1:30080/v1`, `compatibility.reasoningField == "reasoning_content"`; model `qwen4-35b-a3b` with `capabilities.tools == true`, `input == ["text","image"]`, `output == ["text"]`, `reasoning.supported == true`, `reasoning.effort` exactly `["low","high","xhigh"]` (no `medium`); `limit.context == 131072`, `limit.output == 32768`; `mcp.servers.playwright.codemode == false`, `type == "local"`, command contains `@playwright/mcp@latest`, `--cdp-endpoint`, `http://127.0.0.1:9220`, `--caps`, `vision,testing,network,devtools`; `mcp.servers.chrome-devtools.codemode == false`, command contains `chrome-devtools-mcp@latest`, `--browserUrl`, `http://127.0.0.1:9220`, `--no-usage-statistics`; **no** `skills` array required (and none if using auto-discovery), no V1 legacy keys (`provider` top-level, `npm`, top-level `mcp.<name>`); template URL ports equal `CDP_PORT_BASE` / `NODE_PORT` defaults |
| H-04 | `.gitignore` contains `/config/host.env`, `/.state/`, `/.render/`, `/.worktrees/`; if repo is git: `git check-ignore -q` passes for `config/host.env`, `.state/tuned.env`, `.render/manifests.yaml`, `.worktrees/qa-0` and fails (not ignored) for `config/host.env.example`, `config/defaults.env`, `config/README.md`; `host.env.example` contains only allowed keys |
| H-05 | `bb` is executable; `python3 -m compileall -q bb lib tests` passes; repo contains no `*.sh` files and no `Makefile`/`kustomization.yaml` (excluding `.context/`, `.state/`, `.render/`, `.worktrees/`) |
| H-06 | `extid.py` known-answer test: fixed synthetic DER blob → hard-coded expected 32-char ID using the algorithm `sha256(base64-decoded key)` first 32 hex mapped `0-9a-f → a-p` (expected value computed once with an independent one-liner and documented in the test) |
| H-07 | Agent + skill files validate against V2 schema: `.opencode/agents/web3-visual-qa.md` frontmatter parses as YAML with `mode: primary`, `model: local-rocm/qwen4-35b-a3b#low`, integer `steps`, `description`; `.opencode/agents/perf-debugger.md` with `mode: subagent`, same model format, `steps`; permissions are lists of `{action, resource, effect}` with `effect` ∈ {allow, deny} only; primary contains deny rules for `edit`, `shell`, `chrome-devtools_*`, and allow rule for subagent `perf-debugger`; subagent contains deny rules for `edit`, `shell`, `playwright_*` and allow rule for `chrome-devtools_*`; no deprecated V1 agent fields (`temperature`, `top_p`, `prompt`, `permission`, `tools`, `disable`, `maxSteps`); bodies contain required phrases (`web3-wallet-mv3`, `perf-debugger`, `HUMAN_TAKEOVER_REQUIRED` or referenced in AGENTS.md, report schema headings) |
| H-08 | Skill `.opencode/skills/web3-wallet-mv3/SKILL.md`: directory name is valid kebab-case ID; frontmatter has `name` + trigger-rich `description`; body contains popup discovery (`browser_tabs`), direct extension page (`chrome-extension://`), chain verification (`chainId`, mainnet rejection), MetaMask re-lock recovery, `./bb fleet reset`; `AGENTS.md` exists with accessibilty-tree-first, ≤ 4 screenshots, testnet-only, `HUMAN_TAKEOVER_REQUIRED`, `https://127.0.0.1:301`, tool separation |
| H-09 | Guardrail grid constants include baseline values; `validate_args` accepts `build_args` for all grid combinations and for the generic variants (`GPU_COUNT=2/BOTS=2`, `BOTS=1`, `BOTS=8`); rejects mismatched derivations |
| H-10 | `README.md`, `config/README.md`, `docs/{plan,guidelines,tests-autotune}.md` exist non-empty; README mentions `./bb init-host`, `./bb config`, `./bb deploy`, `./bb test`, `./bb tune`, ports 30080/9220/3010, links `config/README.md`, and documents OpenCode validation/escalation (`opencode --standalone debug agents`, `#high`); `config/README.md` documents all layers, host-only keys, derivation, gitignore rationale and at least one non-reference porting example |
| H-11 | No `PRIVATE KEY` blocks or `0x[0-9a-fA-F]{64}` hex secrets in tracked files outside docs/examples |
| H-12 | Offline CLI checks: `./bb config` exit 0 and output includes derived devices/split/slots/ports and sources; `./bb tune check` and `./bb tune dry-run` exit 0 offline (example host fallback when `config/host.env` absent); dry-run lists candidate IDs and restart estimate |

`./bb test static` runs: `tests.test_guardrails` + `tests.test_autotune` (unittest), `lib/static_checks.py`, `./bb config`, `./bb tune check`, `./bb tune dry-run`; prints summary; non-zero on any failure.

---

## 3. L2 live behavioral tests

All ports/names come from `lib.config` (defaults 30080, 9220.., 3010..). API base `cfg.LLM_URL`; requests `"model": cfg.LLM_ALIAS`.

### 3.1 LLM suite (`--suite llm`)

| ID | Steps | Pass criteria | Skip |
|---|---|---|---|
| LLM-01 | `kubectl rollout status deploy/llamacpp-qwen4 -n llm-inference --timeout=300s`; list pods `app=llamacpp-qwen4`; `GET /health`; `GET /v1/models` | Ready; exactly 1 pod Running, `restartCount == 0`; `/health` 200; `/v1/models` includes alias `qwen4-35b-a3b` | none |
| LLM-02 | List Deployments/Services/Pods in `llm-inference`; `GET /slots` | Exactly one LLM Deployment/Service/Pod; no Service on NodePort 30081; `/slots` has `BOTS` entries (4); Service nodePort 30080 | none |
| LLM-03 | `kubectl exec ... grep VmLck /proc/1/status`; read `/sys/fs/cgroup/memory.current` + `memory.max` via exec; restartCount | If args include `--lazy-mode mlock`: VmLck ≥ 20,000,000 kB (expect ≈ 21,250,000 kB). `memory.current` < 60 GiB; `memory.max` == 80 GiB (skip max comparison if cgroup file unreadable, report read value); restarts 0. If `--lazy-mode on`: `SKIP VmLck gate: lazy-mode on` and still assert memory/restarts | VmLck sub-check only when lazy-mode != mlock |
| LLM-04 | Non-stream chat: system `You are a terse QA bot. Reply with only the requested token.`, user `Reply with exactly: OK-<rand8>`, `max_tokens: 512`, `temperature: 0.2` | HTTP 200; `choices[0].message.content` contains `OK-<rand8>`; completes before timeout | none |
| LLM-05 | Streaming chat (`stream: true`, same style, `max_tokens: 256`) | HTTP 200; SSE ends with `[DONE]` or finish chunk; concatenated `delta.content` contains nonce; first content/reasoning chunk arrives within timeout | none |
| LLM-06 | Tool call: tool `get_weather(city: string required)`; user `Call get_weather for Paris. Do not answer in text.`; `tool_choice: "auto"`, `max_tokens: 1024`, `temperature: 0.2` | `tool_calls` non-empty; first name `get_weather`; `arguments` parses as JSON object with `city` containing `Paris` (case-insensitive) | none |
| LLM-07 | Vision tiny: 64×64 PNG left half red, right half blue; ask `Which half is red, left or right? Reply with one word.`, `max_tokens: 512`, `temperature: 0.2` | HTTP 200; final `message.content` lowercased contains `left` and not `right` (ignore `reasoning_content`) | none |
| LLM-08 | Vision window-size (1440×900): green background, centered white 200×100 rect; ask `What color is the background outside the white rectangle? One word.` `max_tokens: 512` | HTTP 200 within timeout; final content contains `green`; pod Ready, restarts 0, `/health` 200 | none |
| LLM-09 | **4-way concurrent isolation**: 4 threads, stream `i ∈ 0..3` sends `Reply with exactly: SLOT-<rand>-<i>` (`max_tokens: 512`, `temperature: 0.2`); 3 rounds | Every response 200 and its final content contains only its own nonce (no other stream's nonce); each round < 180 s; after rounds `/slots` no dead/stuck slot; restarts 0 | none |
| LLM-10 | Negative template probe (informational): request with `chat_template_kwargs: {"reasoning_effort":"medium"}` | HTTP 400 → PASS; HTTP 200 → WARN printed (template drift), not failure; no crash | never |
| LLM-11 | Prefix-cache soft check: identical ~8K-token prompt twice (`max_tokens: 16`, `temperature: 0`); use `timings.prompt_ms` else wall time | Second prompt time ≤ 0.85× first → PASS; otherwise WARN with numbers (not FAIL) | none |

The long-context slot-isolation check is LLM-D1 under `--deep`.

### 3.2 Browser suite (`--suite browsers`)

Suite ensures port-forwards exist (checks `./bb fleet status`; if not up, starts `./bb fleet up` and restores prior state at end).

| ID | Steps | Pass criteria | Skip |
|---|---|---|---|
| BR-01 | `kubectl rollout status statefulset/chromium -n qa-browsers --timeout=180s`; list pods `app=qa-chromium` | Exactly 4 pods `chromium-0..3`, Running and Ready 1/1; `restartCount <= 1` | none |
| BR-02 | For slots 0..3: `GET http://127.0.0.1:<cdp>/json/version` | 200; `Browser` starts with `Chromium/` (not `Chrome/`); `webSocketDebuggerUrl` present | none |
| BR-03 | `kubectl exec chromium-1 -- cat /proc/net/tcp` (+ `tcp6` if present); from `chromium-0` fetch `http://<chromium-1-pod-ip>:9222/json/version` and headless-DNS name; from host fetch pod IP :9222 | listener on port `0x23A6` (9222) bound to `0100007F` (127.0.0.1) or IPv6 `::1`, never all-zeros; all pod-IP attempts fail/timeout | SKIP tcp6 sub-check if unreadable |
| BR-04 | For slots 0..3: HTTPS GET `https://127.0.0.1:<gui>/` (unverified TLS context); if `openssl` present inspect cert | HTTP 200/3xx over TLS; cert SANs include `localhost`/`127.0.0.1` if inspected | SKIP cert sub-check if openssl absent |
| BR-05 | `node lib/cdp_probe.mjs <cdp0> <url>` navigating to `data:text/html,<title>bb-ok</title><h1 id=x>hello</h1>`, evaluate `document.getElementById('x').textContent` | title `bb-ok`; text `hello`; exit 0 | SKIP if `node` (≥22) absent |
| BR-06 | Extensions: if every wallet dir in `cfg.WALLETS` has `manifest.json` and `${EXT_ROOT}/extensions.lock.json` exists: compute IDs via `lib/extid.py` == lock; navigate via `cdp_probe.mjs` to `chrome-extension://<id>/home.html` (or `/popup.html`) and assert URL stays on that origin and body non-empty | IDs match lock; extension pages load | SKIP with reason if extensions/lock/node absent |
| BR-07 | Reset (only with `--allow-reset`): `./bb fleet reset 3`; time until CDP port 9223 answers `/json/version` | returns within 90 s; `chromium-3` Ready; fresh pod UID vs before | SKIP if `--allow-reset` not passed |
| BR-08 | Loopback forward binding: inspect listening sockets (`ss -ltn` if available) | ports 9220..9223 and 3010..3013 bound to 127.0.0.1 only | SKIP if `ss` absent |

### 3.3 Isolation suite (`--suite isolation`)

Run from inside `chromium-0` via `kubectl exec`. `HOST_IP` = node InternalIP (or `cfg.HOST_LAN_IP`).

| ID | Probe | Expected |
|---|---|---|
| ISO-01 | `http://<HOST_IP>:30080/health`, `http://<HOST_IP>:30080/v1/models` | **blocked**; failure detail must mention CNI NetworkPolicy enforcement if reachable |
| ISO-02 | `http://<HOST_IP>:80/`, `http://<HOST_IP>:5173/`, `http://<HOST_IP>:8545/`, `http://10.43.0.1:443/` | **blocked** |
| ISO-03 | `http://169.254.169.254/latest/meta-data/` | **blocked** |
| ISO-04 | `getent hosts one.one.one.one` (or equivalent resolution inside container) | resolves (exit 0) |
| ISO-05 | `https://example.com` fetch | 200/301/302; if `ALLOW_PUBLIC_EGRESS=0` → SKIP with observed error |
| ISO-06 | `http://100.64.0.1/` (`--max-time 2`) | **blocked** |
| ISO-07 | LLM pod IP port 8080 | **blocked** |

ISO-05: `ALLOW_PUBLIC_EGRESS=1` is the default; public egress failure then FAILs (DNS is allowed by policy and public 443 is explicitly allowed). If the node is known to be offline, the operator sets `ALLOW_PUBLIC_EGRESS=0` and ISO-05 reports `SKIP ISO-05: public egress disabled by operator` with the observed error.

### 3.4 Fleet suite (`--suite fleet`)

| ID | Steps | Pass criteria |
|---|---|---|
| FL-01 | Record initial forward state; `./bb fleet down`; check ports/processes; `./bb fleet up`; `./bb fleet status` | `down` leaves zero listening slot ports and no `kubectl port-forward ... pod/chromium-[0-3]` processes; `up` starts exactly 4 supervisors; `status` exits 0 and shows 4/4 CDP+GUI reachable |
| FL-02 | Inspect `status` output | only slots 0..3 and ports 9220..9223 / 3010..3013; no 9224+/3014+/30081 |
| FL-03 | `./bb worktrees` (repo must be git); inspect `.worktrees/qa-0..3` | exactly 4 dirs; each has `opencode.jsonc`, `AGENTS.md`, `.opencode/agents/{web3-visual-qa,perf-debugger}.md`, `.opencode/skills/web3-wallet-mv3/SKILL.md`; slot `i` config has `127.0.0.1:922${i}` and `http://127.0.0.1:30080/v1`; none contains 9224+/30081 |
| FL-04 | `./bb fleet reset 99` and `reset x` | non-zero exit, usage error, no pods deleted |
| FL-05 | At end restore initial forward state (up if it was up, down if it was down) | final state == initial |

### 3.5 OpenCode suite (`--suite opencode`)

Uses `--standalone` (private server) so project agent discovery is deterministic even if the shared background service holds stale state. Runs from the slot worktree directory.

| ID | Steps | Pass criteria | Skip |
|---|---|---|---|
| OC-01 | Validate each `.worktrees/qa-i/opencode.jsonc` (run `./bb worktrees` first if missing) against H-03 semantics with slot port substitution; verify `.opencode/agents/*.md` + skill + `AGENTS.md` copied | all 4 configs and agent/skill trees correct | none |
| OC-02 | If `opencode` CLI present: `timeout 60 opencode --standalone debug config` in `.worktrees/qa-0`; parse JSON output | exit 0; document list contains `.worktrees/qa-0/opencode.jsonc`; its info shows provider `local-rocm` baseURL `http://127.0.0.1:30080/v1`, model `qwen4-35b-a3b`, MCP servers `playwright` + `chrome-devtools` with `codemode: false` and slot CDP `http://127.0.0.1:9220` | SKIP if `opencode` absent |
| OC-03 | If `opencode` CLI present: `timeout 60 opencode --standalone debug agents` in `.worktrees/qa-0` and `.worktrees/qa-3`; parse JSON output | lists `web3-visual-qa` with `mode: primary`, `model.variant == "low"`, `model.id == "qwen4-35b-a3b"`, `steps == 50`, permissions containing deny `edit`/`shell`/`chrome-devtools_*` and allow subagent `perf-debugger`; lists `perf-debugger` with `mode: subagent`, `model.variant == "low"`, `steps == 25`, deny `playwright_*`, allow `chrome-devtools_*`; slot-3 worktree points at CDP 9223 | SKIP if `opencode` absent |
| OC-04 | `npx -y @playwright/mcp@latest --help` and `npx -y chrome-devtools-mcp@latest --help` (may be cached) | Informational: record that `--cdp-endpoint` and `--browserUrl` are supported (confirmed at plan time); FAIL only if config uses a flag proven unsupported | SKIP if offline/npm unavailable |

---

## 4. L3 deep tests (`--deep`)

| ID | Steps | Pass criteria |
|---|---|---|
| LLM-D1 | Idle baseline: two short nonce requests; then send ~100K-token prompt (filler + needle word) to one slot and, while it runs, send two short nonce requests on other slots | long request returns needle; short requests return own nonces; short latency ≤ 1.5× idle baseline; no restarts; memory < 60 GiB |
| LLM-D2 | Repeat 32K-token prompt twice | second prompt time < first; report ratio |
| BR-D1 | Run Playwright MCP against slot 0 CDP; navigate to `data:text/html` page with a button that updates text; snapshot, click, verify text | succeeds via real MCP tools; process exits cleanly |
| OC-D1 | Headless `opencode run --standalone --format json --agent web3-visual-qa "Open data:text/html,<title>oc-ok</title> in the browser and reply with the page title only."` in `.worktrees/qa-0` (timebox 240 s, requires `opencode` + running LLM + forwarded CDP) | exit 0; JSON event stream contains final text with `oc-ok`; else FAIL with transcript excerpt | SKIP if prerequisites missing |
| BR-D2 | Wallet unlock flow with golden profile + extensions + lock (disposable testnet vault only) | SKIP if any prerequisite missing; never mainnet keys |

Deep tests are not part of default acceptance.

---

## 5. Auto-tune specification (`lib/autotune.py`, `lib/guardrails.py`)

### 5.1 Goals and non-goals

Find the best values of four allowlisted tunables for the single multi-slot server under concurrent browser-agent QA load, with hard guardrails, repeatable scoring, automatic rollback, and a reproducible env artifact. Non-goals: topology/slots/model/quant/context/KV/MTP/sampling/browser changes.

### 5.2 Guardrails (`lib/guardrails.py` — single source of truth)

Constants:

```python
TUNABLE_GRID = {
    "THREADS": (8, 12, 16),
    "THREADS_HTTP": (4, 8),
    "CACHE_RAM_MB": (2048, 4096, 8192),
    "REASONING_BUDGET": (4096, 8192),
}
MIN_IMPROVEMENT_PCT = 3.0
PREFIX_REUSE_MAX_RATIO = 0.85
CACHE_RAM_PERF_FLOOR = 0.98
BEHAVIOR_MIN_LATENCY_PCT = 5.0
MAX_POD_MEMORY_GIB = 60.0
MIN_VMLCK_KB = 20_000_000
```

`build_args(cfg) -> list[str]` returns the canonical ordered args from plan §7.3, with derived values from `cfg` (model paths, `--alias cfg.LLM_ALIAS`, `--mmproj-device`, `--device`, `--tensor-split`, `--parallel`, `--ctx-size`, `--cache-ram`, `--threads`, `--threads-http`, `--reasoning-budget`) and constants for everything else.

`validate_args(args, cfg) -> list[str]` parses flags as an ordered multiset and returns problems:

- **Required exactly once with exact value:** `--model /models/<MODEL_DIR>/<MODEL_QUANT>/<MODEL_FILE>`, `--mmproj /models/<MODEL_DIR>/<MMPROJ_FILE>`, `--mmproj-device cfg.MMPROJ_DEVICE`, `--alias cfg.LLM_ALIAS`, `--host 0.0.0.0`, `--port 8080`, `--device cfg.GPU_DEVICES`, `--split-mode tensor`, `--tensor-split cfg.TENSOR_SPLIT`, `--fit off`, `-ngl 99`, `--n-cpu-moe 0`, `-ot per_layer_token_embd=CPU`, `--load-mode dio`, `--lazy-mode mlock` (only `on` permitted as documented `IPC_LOCK` fallback; never `off`/`on-direct`/`mmap*`), `-fa on`, `-ctk q8_0`, `-ctv q8_0`, `--parallel cfg.SLOTS`, `--ctx-size cfg.TOTAL_CTX`, `-b 2048`, `-ub 1024`, `--image-max-tokens 1024`, `--reasoning auto`, `--reasoning-format deepseek`, `--chat-template-kwargs` JSON-equal to `{"reasoning_effort":"low","preserve_thinking":true}`, `--temp 1.0`, `--top-p 0.95`, `--top-k 20`, `--min-p 0.01`, `--presence-penalty 0.5`, `--repeat-penalty 1.0`.
- **Required presence flags (exactly once, no value):** `--no-kv-unified`, `--jinja`, `--reasoning-preserve`, `--metrics`, `--slots`.
- **Allowlisted exactly once, value in grid:** `--threads` `TUNABLE_GRID["THREADS"]`, `--threads-http` `TUNABLE_GRID["THREADS_HTTP"]`, `--cache-ram` `TUNABLE_GRID["CACHE_RAM_MB"]`, `--reasoning-budget` `TUNABLE_GRID["REASONING_BUDGET"]`.
- **Forbidden (any occurrence):** `--spec-type`, any `--spec-draft-*`, `--model-draft`, `--mmap`, `--no-mmap`, `--mlock` (removed legacy flag), `--direct-io`, `--kv-unified`, `--no-mmproj`, `--no-mmproj-offload`, `--override-kv`, duplicate device/tensor-split/fit flags, `--fit` ≠ `off`; scripts never set `LLAMA_ARG_MLOCK`/`LLAMA_ARG_MMAP`.
- **Reject** unknown flags, missing values, duplicates. Also re-check derivation consistency: device count == `GPU_COUNT`, tensor-split entries == `GPU_COUNT` all `1`, parallel == `BOTS`, ctx-size == `BOTS × SLOT_CTX`.

Tested by `tests/test_guardrails.py`:

- Baseline `build_args(example_cfg)` validates clean; every single forbidden mutation rejected (add `--spec-type draft-mtp`; remove `--no-kv-unified`; `--fit on`; split `2,1,1`; parallel 8 when BOTS=4; ctx-size 262144/1048576 when default; remove `-ot per_layer_token_embd=CPU`; mmproj device `ROCm0`; `-ctk f16`; `-ub 2048`; `--image-max-tokens 2048`; add `--mmap`/`--mlock`/`--direct-io`/`--kv-unified`; reasoning effort `medium`; `--threads 32`; unknown `--foo`; duplicate `--threads`; `--lazy-mode off`; `--presence-penalty 2.0`).
- All grid combinations of `THREADS`/`THREADS_HTTP`/`CACHE_RAM_MB`/`REASONING_BUDGET` produce `validate_args`-clean args; generic variants (`GPU_COUNT=2/BOTS=2/SLOT_CTX=65536`, `BOTS=1`, `BOTS=8`) produce matching derived args and pass validation.
- Config tests C-01..C-06 (import `lib.config`).

### 5.3 CLI (`./bb tune ...`)

| Command | Behavior | Cluster? |
|---|---|---|
| `check` | Load config layers (example host fallback offline), validate config/args, validate `.state/tuned.env` if present, validate manifest build + YAML serialize; exit non-zero on any issue | no |
| `dry-run` | Print effective tunables, ordered candidate plan, restart count/estimated duration, benchmark/gate summary; validate every planned candidate via guardrails | no |
| `run [--fast] [--skip-behavior] [--strict-clocks] [--rounds N] [--resume]` | Full live tuning loop; ends with winner effective and smoke-verified, or last-good restored. `--rounds` defaults to 3. `--resume` reuses recorded results, recomputes selection, applies + smoke-verifies the winner (no re-benchmarking). On any failure or interrupt (SIGINT/KeyboardInterrupt), restore last-good `.state/tuned.env` before exiting | yes |
| `restore` | Delete `.state/tuned.env`, render, apply, wait rollout, smoke-verify baseline; exit 0 only if verified | yes |

`--fast`: only `THREADS` axis {16, 12, 8}, no behavior stage. `--skip-behavior`: skip Stage B.

Live preconditions (fail fast, no restarts):
1. `config/host.env` present; kubectl reachable; Deployment Ready; `/health` 200; `/v1/models` has alias; `/slots` has `BOTS` entries; rendered args valid.
2. VmLck ≥ `MIN_VMLCK_KB` when `--lazy-mode mlock` (else abort with capability/admission diagnostics).
3. `memory.current` < `MAX_POD_MEMORY_GIB`.
4. Clock check: record `lib.gpuclock.read_all()` (DPM level + active sclk); after a 256-token warm-up request, if any card's active sclk < 2000 MHz → `WARN clocks unstable` (abort if `--strict-clocks`). This host is DPM `high` already.
5. No other GPU pods; `os.getloadavg()[0] > 8` → WARN.
6. Smoke request (nonce) passes.

### 5.4 Benchmark workload (Python stdlib HTTP, `BOTS` threads)

Requests: `model=cfg.LLM_ALIAS`, `max_tokens`, `temperature 0.2` unless stated. Prefer server `timings` fields (`predicted_per_second`, `prompt_per_second`, `predicted_n`, `prompt_n`, `prompt_ms`, `predicted_ms`) and record `metric_source: "server_timings"`; fall back to wall clock + `usage.completion_tokens` (`metric_source: "wall_clock"`). Streaming TTFT = time to first non-empty `delta.content`/`delta.reasoning_content`. Warm-up (64 tokens) before measured runs, not scored. PNG gate image generated stdlib at `BROWSER_WIDTH×BROWSER_HEIGHT`.

Per candidate (after apply + rollout + slots + VmLck/memory checks):
1. Solo decode ×3 rounds: prompt ~512 tokens, `max_tokens 256`.
2. **4-stream concurrent** ×3 rounds: 4 parallel requests each `Reply with exactly: SLOT-<rand>-<i>` then continue (max 256 tokens), unique nonces; aggregate tok/s = Σ completion_tokens / makespan; median across rounds; nonce match gate.
3. Prefill ×3: ~16K-token prompt (filler + needle question), `max_tokens 16`.
4. Mixed streaming (2 long prefills + 2 short chats) → TTFT p95.
5. Prefix reuse ×2: identical ~8K prompt twice sequentially; ratio second/first `prompt_ms` (or wall).
6. Vision gate: green/white image question → content contains `green` within 180 s; record latency.
7. Tool-call gate: `get_weather Paris` → valid tool call.
8. Canary suite (Stage B only; 10 checks): 3 tool calls (`get_weather`, `create_issue(title,body)`, `get_balance(address)`), 2 exact nonce replies, 1 JSON-only (`{"ok": true}`), 2 vision checks (red half, green background), 1 loop/termination check (no repeated 8-gram ≥ 3 times in content+reasoning_content; non-empty final content), 1 deterministic instruction ("third word of alpha beta gamma delta" → `gamma`). Pass = 10/10.

Gates per candidate: health OK, `BOTS` slots, all nonces correct, no HTTP errors/timeouts, vision pass, tool-call pass, VmLck gate (if mlock), peak memory < 60 GiB, restartCount 0. Any failed gate → `accepted: false` regardless of speed.

### 5.5 Candidate application, scoring, selection

Candidate application loop (reused by `run` and `restore`):
1. Write `.state/tuned.env` with the candidate's four keys (or plain defaults values when testing baseline; baseline = current effective config before any change).
2. `lib.config` load → `guardrails.validate_args(build_args(cfg), cfg)` must be empty.
3. `lib.manifests` build → write `.render/manifests.yaml` → `kubectl apply -f`.
4. `kubectl rollout status deploy/llamacpp-qwen4 -n llm-inference --timeout=600s`; poll `/health` 200; `/slots` count; restartCount 0; VmLck/memory gates.
5. Bench + gates.

On any candidate apply/rollout/health failure: mark failed, restore the last-good `.state/tuned.env` (or remove if that was baseline), apply, verify, then continue (or abort if restore fails). Always leave the cluster on a verified config.

Selection rules (coordinate descent from effective baseline):
- **Perf axes (`THREADS`, `THREADS_HTTP`):** test each grid value other than current at current best of the other knobs. Adopt a value only if `median(aggregate_4stream_tps) >= current_best × 1.03`; otherwise keep current. If two alternatives clear 3% and are within 1% of each other, prefer the lower thread count.
- **`CACHE_RAM_MB`:** at best perf settings, select the smallest value whose `prefix_reuse_ratio <= 0.85` and `aggregate_4stream_tps >= 0.98 × best_perf_at_any_cache_ram`; if none satisfies both, keep baseline 4096.
- **`REASONING_BUDGET` (Stage B):** at the winning perf/cache settings, compare 4096 vs 8192. Adopt 4096 only if canary is 10/10 at 4096, `canary(4096) >= canary(8192)`, and median canary latency improves ≥ 5%; otherwise keep 8192.
- **Winner:** write all four keys explicitly to `.state/tuned.env` for transparency; only if all four equal the `config/defaults.env` values, remove `.state/tuned.env` instead so defaults apply. Re-render/apply/rollout/smoke-verify (health, models, solo chat, tool call, vision, 4-way nonce).

Max restarts: baseline + up to 2 `THREADS` + 1 `THREADS_HTTP` + up to 2 `CACHE_RAM_MB` + 1 `REASONING_BUDGET` = ≤ 7 (minus skipped equals). `--resume`: reuse entries from `.state/tune/runs.jsonl` for the current run id when `candidate_id` matches and gates passed; recompute selection from the recorded metrics, skip benchmarking, then apply + rollout + smoke-verify the winner.

### 5.6 Artifacts

All under `.state/` (gitignored):
- `.state/tuned.env` — winning tunables (absent = baseline).
- `.state/tune/runs.jsonl` — one JSON record per candidate: `candidate_id` (`threads=..|http=..|cache=..|budget=..`), `run_id`, tunables, timestamps, `restart_seconds`, metrics (`decode_solo_tps_median`, `decode_4stream_aggregate_tps_median`, `decode_4stream_per_stream_tps_median`, `prefill_tps_median`, `ttft_p95_s`, `prefix_reuse_ratio`, `vision_latency_s`, `memory_peak_gib`, `vmlck_kb`, `gpu_sclk_mhz`, `dpm_level`, `metric_source`), gates, `accepted`, `notes`.
- `.state/tune/latest.json` — winner + summary + baseline comparison + git commit if available.
- `.state/tune/report.md` — markdown table (baseline vs candidates vs winner), gate failures, clock notes, reproduce/revert commands (`./bb tune restore`).

### 5.7 Offline autotune tests (`tests/test_autotune.py`, no network/cluster)

- Synthetic runs → selection: picks threads winner on ≥3% gain; keeps baseline on <3%; prefers lower threads on <1% tie.
- Cache-ram rule: picks 2048 with reuse 0.80 and perf 99%; picks 4096 when 2048 fails reuse; keeps 4096 when all fail.
- Reasoning-budget rule: adopts 4096 only with 10/10 canary and ≥5% latency improvement; rejects on 9/10 or loop failure; keeps 8192 without improvement.
- Gate failure on fastest candidate rejects it.
- Env-file apply logic (with monkeypatched kubectl/bench): candidate env written → config loads → `build_args`/`validate_args` clean; failure triggers last-good restore; winner equal to `defaults.env` values removes `.state/tuned.env`, while a non-default winner (including one equal to a previous `.state/tuned.env`) writes all four keys; `--resume` re-applies the recorded winner without invoking benchmark; `tune restore` removed-env path verified.
- `./bb config`, `./bb tune check` and `dry-run` subprocess exit 0 on fresh-clone fixture (example host) and dry-run output mentions candidate IDs.

---

## 6. Final acceptance for tests + autotune

- `./bb test static` exit 0 (includes L0 + L1).
- `./bb test live` exit 0 with only listed SKIPs (operator inputs absent, optional tools, `--allow-reset` not passed, deep-only, `ALLOW_PUBLIC_EGRESS=0`).
- `./bb tune check` + `dry-run` exit 0; live `./bb tune run` completed and verified (or clearly reported as not run only if cluster/model unavailable — all offline tune tests must pass), `.state/tune/{runs.jsonl,latest.json,report.md}` present; `./bb tune restore` verified.
