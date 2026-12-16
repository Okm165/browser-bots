Local Visual Frontend and Web3 QA Harness on Single-Node 4x RX 7900 XTX KubernetesFor a single-node Linux workstation equipped with 4× AMD Radeon RX 7900 XTX GPUs (gfx1100, 24 GiB VRAM each, full 6-pair P2P with dma-buf IPC, up to 64 CPU cores, and an 80 GiB pod memory limit), the optimal architecture pairs one 4-GPU tensor-parallel ROCm llama.cpp inference pod running Qwen4-35B-A3B (UD-Q8_K_XL + native mmproj-BF16.gguf) on NodePort 30080 with 10 isolated, ephemeral linuxserver/chromium (Selkies 2.0) browser pods in a dedicated Kubernetes namespace (qa-browsers) driven 1:1 from the workstation host via kubectl port-forward. This single-multimodal-model, host-orchestrated layout holds modeled peak VRAM to 16.28 GiB on the busiest GPU (leaving 7.72 GiB headroom per card under standard 4-way sharding), caps pod host RAM at 34.3 GiB using O_DIRECT weight streaming (--load-mode dio) plus locked Per-Layer Embedding (PLE) memory, maintains one unified prompt prefix cache across all 10 OpenCode agents, and completely eliminates cross-pod bridge traffic that breaks on restrictive host bridges.Three concrete platform constraints govern every manifest in this deployment. First, Multi-Token Prediction (--spec-type draft-mtp) must stay disabled on multi-slot (--parallel > 1) vision servers because llama.cpp issue #28286 documented silent cross-slot content contamination on the qwen4exp architecture at --parallel > 1, mainstream MTP guidance restricts draft-mtp to -np 1 text-only lanes, and compound mmproj + MTP memory/ring instabilities have been reported under long-context pressure. Second, 4× 1-GPU replicas exceed 24 GiB VRAM once native vision (mmproj-BF16), HIP/compute buffers, and OpenCode's ≥64K minimum context floor are included (24.30–25.23 GiB modeled), leaving 1× 4-GPU (UD-Q8_K_XL) as the production default and 2× 2-GPU (UD-Q6_K_XL, exposed via dual NodePorts 30080/30081) as a high-throughput Kustomize overlay modeled to lift 8-stream aggregate decode by ~25% (~702 vs ~563 tok/s). Third, unbranded Chromium inside linuxserver/chromium preserves --load-extension for version-pinned Manifest V3 (MV3) Web3 wallets—a flag Google permanently removed from branded Chrome 137+—while keeping Chrome DevTools Protocol (127.0.0.1:9222) strictly loopback-bound so kubectl port-forward reaches every browser securely even behind a 100% deny-all Ingress NetworkPolicy.1. Upgraded ROCm llama.cpp Inference Deployment (Qwen4-35B-A3B)Model Landscape and Architectural Shift From Qwen3.8-27BAs of mid-December 2026 (verified through December 11, 2026), Qwen/Qwen4-35B-A3B (released December 3–4, 2026 under Apache 2.0, alongside its FP8 counterpart) is the sole open-weight Qwen 4 checkpoint available; the flagship Qwen4-Max (2.4T total / 71B active parameters) remains API-only, and rumored Qwen4-27B, Plus, and Flash sizes have no published weights or release dates. Migrating from dense Qwen3.8-27B (27B active parameters across 64 layers, 262K native context) to Qwen4-35B-A3B changes both compute density and memory placement across three distinct tiers totaling ~56.82B parameters in the full Safetensors checkpoint.Parameter Tier (~56.82B Total)Exact Architectural SpecHardware Placement & Runtime Role35B MoE Core Backbone40 layers: 10 × (3 Gated DeltaNet + 1 Qwen Sparse Attention); 256 routed experts (8 active + 1 shared, ~3B–3.8B active/token); hidden dim 2048; 4-branch Gated Residual Streams (rank 256)GPU VRAM — sharded evenly across 4× RX 7900 XTX (--split-mode tensor --tensor-split 1,1,1,1)20.5B PLE ("Engram") TableSingle Layer-2 n-gram hash table per_layer_token_embd.weight ([128, 160,003,584], 10M bigrams/trigrams; 16 row lookups/token)Host RAM / NVMe (-ot per_layer_token_embd=CPU); pure lookup rather than matrix compute, saving 11.5–21.8 GB VRAM~2B MTP Head + Vision EncoderEmbedded blk.40.nextn.* MTP layer (0.49–1.72 GB across Unsloth quants; 0.59–1.72 GB for 4-bit–8-bit) + standalone mmproj-BF16.gguf (902,822,144 bytes / 0.841 GiB); 1,048,576-token native contextMTP unused on multi-slot (--parallel > 1); mmproj pinned to ROCm3 (--mmproj-device ROCm3)Across Alibaba's 12 vendor-reported launch evaluations, Qwen4-35B-A3B wins 10 suites, ties 1, and loses only GPQA (86.9 vs 89.2) against dense Qwen3.8-27B while activating roughly 7×–9× fewer parameters per token—jumping +19.6 points on DeepSWE v1.1 (61.8 vs 42.2) and nearly 4× on Terminal-Bench 4.1 (21.2 vs 5.6). Third-party coverage of Artificial Analysis's Intelligence Index likewise scores Qwen4-35B-A3B at 25 (at xhigh effort), ranking #1 among 17–20 tracked open-weight models in the 4B–40B class. Operational caveats still apply: independent Stealthmodels testing (45.7/100) and early developer reports note that Qwen4-35B-A3B tends to overthink and can enter repetition loops during uncapped high-effort reasoning, with dense Qwen3.8-27B still narrowly edging it on GPQA and certain complex single-turn synthesis tasks. Bounding reasoning effort and applying mild presence penalties directly addresses that failure mode in agentic loops.Exact KV-Cache, Quantization, and VRAM ArithmeticSizing 24 GiB (25.77 GB decimal) RX 7900 XTX cards accurately requires converting Hugging Face decimal GB file sizes into binary GiB and modeling all three caches of the qwen4exp architecture. Because 30 of the 40 layers are Gated DeltaNet linear-attention layers carrying fixed-size recurrent states, only the 10 QSA layers (2 KV heads, head dim 256) plus their 10 block indexers (1 shared K head, head dim 128) scale linearly with context length:$$\text{QSA KV}_{\text{f16}} = 10 \times 2\text{ (K,V)} \times 2\text{ heads} \times 256\text{ dim} \times 2\text{ B} = 20,480\text{ B/tok} = 20.00\text{ KiB/tok}$$$$\text{QSA KV}_{\text{q8\_0}} = 10 \times 2 \times 2 \times 256 \times \frac{34\text{ B}}{32\text{ elem}} = 10,880\text{ B/tok} = 10.625\text{ KiB/tok}$$$$\text{QSA Indexer K}_{\text{f16}} = 10 \times 1\text{ shared head} \times 128\text{ dim} \times 2\text{ B} = 2,560\text{ B/tok} = 2.50\text{ KiB/tok}$$$$\text{GDN Fixed State/Slot} = 30 \times \left(32 \times 128^2 \times 4\text{ B} + (16+16+32) \times 128 \times 3 \times 4\text{ B}\right) = 62.81\text{ MiB/slot}$$Summing these components produces 1.70 GiB per 128K slot at q8_0 KV (f16 indexer + FP32 recurrent GDN state)—aligning closely with community RX 7900 XTX measurements reporting ~1.7 GiB of q8_0 KV cache at 128K context (22.2 GiB total VRAM with 19.2 GiB weights, indexer, and compute). Across context depths, per-slot cache occupancy rises from 0.88 GiB at 64K and 1.70 GiB at 128K to 3.34 GiB at 256K and 13.19 GiB at 1M (q8_0 KV), compared with 1.47, 2.87, 5.69, and 22.56 GiB at f16 KV.For KV-cache quantization inside stew675/llama-cpp-rdna-boosts prebuilt container images, -ctk q8_0 -ctv q8_0 is the clear technical sweet spot. To stay within container size limits, prebuilt images compile native FlashAttention K/V kernels for five formats (f16, bf16, q8_0, q5_1, f8_e4m3); choosing q4_0 or iq4_nl in a prebuilt image still runs but stages through f16 (the repository measured a 22% decode slowdown at depth on a 27B model with a q4_0 cache), and RDNA3 (gfx1100) lacks native FP8 hardware. Community testing on 2× RX 7900 XTX under Linux confirmed q8_0 KV preserved identical outputs to f16 across reasoning, code doctests, 104K needle-in-a-haystack, and image tests while adding only ~2% decode latency at 32K depth.Among GGUF publishers, unsloth/Qwen4-35B-A3B-GGUF (Dynamic v3.1) outperforms ggml-org/Qwen4-35B-A3B-GGUF for workstation deployments because Unsloth isolates per_layer_token_embd.weight cleanly into shard 2 (*-00002-of-00002.gguf), embeds calibrated MTP weights in shard 1, offers 6-bit and 8-bit dynamic builds paired with the near-lossless 21.76 GB Q8_0 PLE table (KLD 0.0053 vs 0.0758 for the IQ4_NL table bundled in 4-bit builds), and publishes KLD/accuracy measurements across all tiers.GGUF Quant (unsloth/Qwen4-35B-A3B-GGUF)GPU Trunk (GB / GiB)Host PLE Shard 2 (GB / GiB)PLE PrecisionEmbedded MTP (GB)Weight/GPU (4-GPU)Weight/GPU (2-GPU)Mean KLDUnsloth Bench Acc. (BF16: 95.3%)UD-IQ4_XS20.50 / 19.0911.52 / 10.73IQ4_NL0.59 (Q5_K)4.77 GiB9.55 GiB0.053295.2% (91.83% Top-1)UD-Q4_K_M23.60 / 21.9811.52 / 10.73IQ4_NL0.59 (Q5_K)5.49 GiB10.99 GiB0.0387—UD-Q4_K_XL24.72 / 23.0211.52 / 10.73IQ4_NL0.59 (Q5_K)5.76 GiB11.51 GiB0.037595.0% (93.20% Top-1)UD-Q6_K_XL30.50 / 28.4121.76 / 20.27Q8_00.92 (Q8_0)7.10 GiB14.20 GiB0.024794.9% (94.52% Top-1)UD-Q8_K_XL (Recommended)40.53 / 37.7521.76 / 20.27Q8_01.72 (BF16)9.44 GiB18.87 GiB0.017194.8% (95.49% Top-1)Quantization figures reflect Unsloth Dynamic v3.1 evaluations (300 questions across GSM8K, MATH-500, CRUXEval-O, and MMLU-Pro, thinking enabled) and exact decimal-GB to binary-GiB conversions; shard 1 sizes include the embedded MTP head.Optimal 4-GPU P2P Distribution for 10 Concurrent AgentsChoosing between 1× 4-GPU tensor-split, 2× 2-GPU replicas, and 4× 1-GPU replicas requires coupling VRAM feasibility with MoE unique-expert batch physics. In a 256-expert (top-8) MoE model, independent concurrent sequences route through largely non-overlapping experts per layer:$$E[\text{Unique Experts}(B)] = 256 \left(1 - \left(1 - \frac{8}{256}\right)^B\right)$$Whereas a dense model reads its weights once per batched step regardless of batch size, Qwen4-35B-A3B reads an expected 15.8 unique experts at B = 2 (1.97×), 30.5 experts at B = 4 (3.82×), 57.4 experts at B = 8 (7.18×), and 69.6 experts at B = 10 (8.70×). As per-pod concurrency rises, MoE decode hits per-GPU VRAM bandwidth limits far sooner than dense Qwen3.8-27B.These numbers rule out 4× 1-GPU replicas for a visual OpenCode fleet. Even on Unsloth's smallest high-accuracy 4-bit quant (UD-IQ4_XS = 19.09 GiB trunk), adding HIP/compute overhead (1.80 GiB), vision (0.84 GiB mmproj-BF16 + 0.80 GiB scratch), and two minimal 64K slots (1.76 GiB) hits 24.30 GiB, triggering OOM before heavy screenshot batches hit the QSA indexer. Squeezing 4× 1-GPU onto 24 GiB cards would force compromising either fidelity (dropping to 3-bit UD-Q3_K_XL at KLD 0.0569), vision speed (--no-mmproj-offload), or context below OpenCode's ≥64K minimum (OpenCode's initial request alone consumes ~22–23K tokens of system prompt and MCP tool schemas).Between the two viable topologies, 1× 4-GPU Tensor-Split (UD-Q8_K_XL, 8 × 128K slots) is the strongest production default. It places 16.28 GiB on ROCm3 (holding mmproj-BF16) and 14.64 GiB on ROCm0–2, leaving 7.72–9.36 GiB free VRAM per card to absorb vision-indexer spikes while serving near-lossless 8-bit weights (KLD 0.0171 vs 0.0247 for 6-bit). Importantly, because QSA carries only 2 KV heads, even if llama.cpp's 4-way tensor-parallel scheduler replicates KV heads across GPU pairs rather than sub-sharding them across all four devices (doubling per-card KV from 3.40 GiB to 6.80 GiB), busiest-GPU usage rises only to ~19.68 GiB, still keeping 4.32 GiB of safety margin. Equally valuable for a 10-agent OpenCode fleet, a single 4-GPU pod serves all 10 agents over NodePort 30080 with one shared 8 GiB --cache-ram prompt-prefix pool—requiring no reverse proxy and zero pod-to-pod bridge hops. Since browser QA agents spend substantial wall-clock time awaiting page loads, wallet popups, and DOM snapshots, active LLM concurrency typically sits at 4–7 simultaneous streams (modeled at ~70–88 tok/s per active agent, anchored to empirical RX 7900 XTX measurements of 113–127 tok/s solo and ~4,000–6,000 tok/s prefill).If telemetry on /slots later shows sustained queue saturation across all 8 slots, the included overlays/dual-2gpu Kustomize overlay provides a clean escape hatch. Splitting the node into two independent 2-GPU UD-Q6_K_XL pods (agents 0–4 on NodePort 30080, agents 5–9 on NodePort 30081) cuts per-pod batch size in half (B = 4 instead of B = 8), trims active weight bytes by ~25%, and uses 2-GPU instead of 4-GPU RCCL all-reduces—lifting modeled 8-stream aggregate decode from ~563 to ~702 tok/s (~88 tok/s/stream) with 2.95 GiB VRAM margin per card and no in-cluster proxy. Note that UD-Q8_K_XL does not fit 2× 2-GPU with vision (24.02 GiB even at 2 slots).Cgroup v2 Memory Math and PLE N-Gram Table PlacementOn modern Kubernetes nodes running cgroup v2, limits.memory: 80Gi writes 80 GiB to memory.max, which counts anonymous heap + file page cache + /dev/shm tmpfs + kernel slab together. In addition, llama.cpp build b10875 (September 2026) removed --mmap, --no-mmap, --mlock, and --direct-io, consolidating them into --load-mode (auto|none|mmap|mlock|mmap+mlock|dio) and --lazy-mode (auto|on|off|mlock|on-direct); legacy LLAMA_ARG_MLOCK and LLAMA_ARG_MMAP environment variables now fail silently.Because --load-mode mmap charges all 37.75 GiB of Shard 1 into the pod's cgroup file cache during initial GPU upload, pairing it with --lazy-mode mlock drives memory.current up to 71.5 GiB right at cold start, inviting OOMKills if /dev/shm or prompt-cache buffers spike. Switching to --load-mode dio --lazy-mode mlock (with -ot per_layer_token_embd=CPU and CAP_IPC_LOCK) streams Shard 1 straight to VRAM via O_DIRECT without polluting Linux page cache while locking the 20.27 GiB Q8_0 PLE table in host RAM for maximum prefill and decode speed—capping total pod memory at 34.3 GiB (45.7 GiB below memory.max). Confirm lock enforcement post-boot with kubectl exec -n llm-inference deploy/llamacpp-qwen4 -- grep VmLck /proc/1/status (expect ~21,250,000 kB; a 0 kB reading indicates silent memlock failure). On hosts with ≤64 GiB physical RAM or where CAP_IPC_LOCK is disallowed, substitute --lazy-mode on (reclaimable page cache, ~33.8 GiB warm, zero extra capabilities) or --lazy-mode on-direct (NVMe pread directly from SSD, 14.0 GiB total pod RAM, roughly 20% slower cold prefill).ROCm / RDNA3 Patch Requirements and Mandatory GuardrailsMigrating from stew675/llama-cpp-rdna-boosts r106 requires upgrading to r444 or newer—specifically v19-8e821c729-r483 / r489 (or current :rocm-10.2), where upstream PR #33626 (qwen4exp) is natively rebased into the base tree. Note a breaking registry change introduced at r401: the old server-rocm-* and light-rocm-* tags were retired and now return manifest unknown; stew675 publishes one unified full image (full-rocm-10.2-*, aliased to :rocm-10.2 and :latest) whose entrypoint remains llama-server and which bundles librccl required by block 12's hybrid all-reduce on non-RDNA4 GPUs (block 0001's internal HIP all-reduce stays gated to RDNA4). Avoid retired ROCm 10.1 tags (dropped due to non-deterministic hipBLASLt GEMM selection); use ROCm 10.2 (or 7.14.1 if tied to an older host driver).Several targeted fixes between r421 and r444 directly enable stable multi-GPU gfx1100 serving: r421 resolved direct I/O memory management for --load-mode dio, r424 fixed tensor-split MTP corruption (#430, retiring the LLAMA_FUSED_HC_MIX=0 workaround), r426 fixed long-context repeated-character corruption (#431), and r432–r437 landed low-rank hyper-connection and GDN replay fusions delivering +16% decode speedup on 2× RX 7900 XTX with byte-identical greedy output.Guardrail / ConstraintMandatory Flag or Host SettingRoot Cause & Verified ImpactDeterministic Tensor Split & Device Order--fit off -ts 1,1,1,1 -dev ROCm0,ROCm1,ROCm2,ROCm3 --mmproj-device ROCm3--fit on picked a lopsided ~28/72 split and OOMed on 2× 7900 XTX; pinning device names prevents library-order flipsHost GPU Clock StabilityValidate live sclk / DPM via scripts/tune-gpu.sh --statusAMD auto DPM heuristics dropped decode by 19% (84.96 vs 101.4 tok/s) on a mixed gfx1201+gfx1100 pairMulti-Slot & Vision Safety (No MTP)Omit --spec-type draft-mtp on 8-slot QA serverllama.cpp #28286 documented cross-slot contamination at --parallel > 1 on qwen4exp; #23371 / stew675 #297 flagged mmproj+MTP instability; 7900 XTX prefill dropped ~18% with MTP onBounded Vision QSA Scratchpad-b 2048 -ub 1024 --image-max-tokens 1024Image input disables QSA's scalar fast path and allocates an $O(n_{\text{kv}} \times n_{\text{ubatch}})$ buffer (llama.cpp #30032); 1024/2048 is also stew675's optimal prefill batchIsolated Per-Slot KV Buffers--no-kv-unified -np 8 -c 1048576llama.cpp #32181 measured a 38% decode slowdown (35 → 22 tok/s) on qwen4exp under --kv-unified when another slot held an idle ~100K conversationAnti-Loop Sampling & Valid Effort--reasoning auto --reasoning-budget 8192 --chat-template-kwargs '{"reasoning_effort":"low","preserve_thinking":true}' --presence-penalty 0.5Jinja template accepts only off/low/high/xhigh (medium throws HTTP 400); uncapped high/xhigh can spiral past 20K tokens and truncate OpenCode tool calls, while excessive penalties (>1.5) risk multilingual leakageWhile stew675 Discussion #428 demonstrated 2-slot draft-mtp + mmproj experimentation on a single R9700 (--spec-draft-mtp-vocab 65536), disabling MTP across an 8-slot concurrent QA fleet remains the right reliability boundary: it prevents cross-slot leakage, preserves full prefill speed on long DOM/screenshot turns, and saves ~1 GiB/card VRAM.2. Single Multimodal Model vs. Dedicated Vision / GUI Grounding SidecarDeciding whether Qwen4-35B-A3B (+ mmproj-BF16.gguf) should run solo or alongside a dedicated vision/GUI grounding model depends on separating semantic visual QA from DOM-blind pixel-coordinate clicking.Default to a single multimodal Qwen4-35B-A3B + mmproj-BF16.gguf model. In a Playwright MCP QA workflow, 90%–95% of browser actions—clicking dApp buttons, filling swap forms, inspecting React DOM states, and approving MV3 wallet popups—operate deterministically through Playwright's Accessibility Tree (browser_snapshot) and DOM locators, not pixel coordinates. Vision is invoked selectively (browser_take_screenshot) for semantic visual verification: catching clipped labels, broken responsive layouts, contrast failures, overlapping modals, garbled Web3 token decimals, or visual regressions against design references.Qwen4-35B-A3B handles that semantic visual-QA workload natively without a second model. Aggregator benchmarks list Qwen4-35B-A3B at 75.3%–76% on MMMU-Pro and 89.9% on OmniDocBench 1.5 (within 2.2 points of Qwen3.8-Max), visionindex.ai tracks it +2.4 points ahead of Qwen3.8-27B on the Visual Intelligence Index (with Qwen3.8-27B leading 1 of 4 differing sub-benchmarks), and arena.ai's Code Arena WebDev leaderboard (updated December 13, 2026) places it at 1,565 Elo (#61 overall, #54 HTML, #59 React)—comparable to Claude Opus 4.8 High (#64, 1,556). Community reports have also demonstrated multi-turn screenshot visual debugging of Three.js scenes (a separate Basalt-Ada RTX 4070 Super run logged 11 screenshots across 5 turns at 302 ms for a single image). Serving vision inside the primary model adds only 0.841 GiB for mmproj-BF16 (~1.64 GiB including scratch buffers) while keeping CSS/DOM source code, console errors, and rendered screenshots inside one coherent attention context.A dedicated second grounding model is warranted only if your dApp targets rely heavily on opaque HTML5 <canvas> / WebGL surfaces (such as on-chain games, TradingView order books, or custom Three.js canvases) lacking Accessibility Tree nodes. No published independent ScreenSpot-V2 or ScreenSpot-Pro coordinate-grounding score exists for Qwen4-35B-A3B as of mid-December 2026. Because our 1× 4-GPU UD-Q8_K_XL pod leaves ~9.36 GiB free VRAM on each of ROCm0–2, you can co-locate an opt-in grounding sidecar on ROCm0—either UI-TARS-1.5-7B (94.2%–95.5% ScreenSpot-V2, 61.6% ScreenSpot-Pro) or Qwen3.5-9B (explicitly verified at 5.68 GB Q4_K_M + 0.92 GB projector, 7.7 GB with 32K context, scoring 65.2 on ScreenSpot-Pro). Community stew675 load tests on 48 GiB AMD rigs confirmed that Qwen4's sparse 3B MoE activation leaves ample memory bandwidth to serve small sub-agent models concurrently in the same VRAM pool. Finally, to mitigate observational community reports of Qwen4-35B-A3B collapsing into repetition loops after ingesting heavy multi-image histories near ~243K context, enforce --image-max-tokens 1024, cap per-slot context at 128K, and instruct agents to summarize visual findings into text and drop stale screenshots between test cases.3. Ten Isolated Graphical Chromium Browser PodsContainer Runtime Choice and MV3 Extension StrategyEvaluating self-hosted graphical browser containers in late 2026 establishes lscr.io/linuxserver/chromium (Selkies 2.0) as the cleanest fit ahead of selenium/standalone-chromium and steel-dev/steel-browser:Evaluation Criterionlscr.io/linuxserver/chromium (Selkies 2.0)selenium/standalone-chromiumsteel-dev/steel-browserBrowser Build & --load-extensionUnbranded Chromium — retains full --load-extension support for MV3Branded Chrome (standalone-chrome) dropped --load-extension in v137+; requires Chromium variantFingerprint generator 2.1.82 crashes on Chrome 146 at 1920×1080 (#294, #302)Live Viewing & 1:1 Human TakeoverSelkies 2.0 (Rust pixelflux, WebCodecs over WSS, damage-driven capture—measured at 3.8 ms repaint-to-encode on GPU hardware—plus server-enforced input authority and clipboard)Legacy noVNC (port 7900) with higher latency and CPU overheadOpen Ctrl+V paste bug in standalone viewer (#465); session viewer always renders sessions[0] (#333)Multi-Session / Profile IsolationNative K8s StatefulSet + per-pod emptyDir /config (zero shared state)Heavy Java Grid wrapper per pod; 2 GiB /dev/shm defaultCustom userDataDir ignored (#347); CDP WS stall (#463); WebGL locked to SwiftShader (#359)Per-Pod Budget (10 Pods)~1.35 GiB typical / 2 GiB cap (20 GiB total cap); 15 fps CPU encode~2–3 GiB typical + Java JVM overheadTargetCloseError crashes on rapid relaunch (#329)For real MV3 Web3 wallets (MetaMask, Rabby, Phantom), browser selection is non-negotiable: Chrome 137 stripped --load-extension from branded Google Chrome, and Chrome 142 deleted the --disable-features=DisableLoadExtensionCommandLineSwitch workaround, while unbranded Chromium retains full --load-extension support. Avoid relying on Chrome Enterprise ExtensionInstallForcelist pointing to clients2.google.com/service/update2/crx for automated QA unless live UI drift is acceptable—Google's Web Store endpoint refuses version pinning, turning wallet popup selectors into a maintenance hazard. Instead, fetch official vendor CRX/ZIP packages once onto the workstation at /home/bartosz/workshop/k8s-gpu-cluster/.extensions/{metamask,rabby,phantom}, verify their SHA-256 digests, unpack them with each extension's original CRX public "key" preserved in manifest.json so Chromium derives a 100% deterministic chrome-extension://<id>/ URL across every pod and reset, and mount /extensions read-only into all 10 pods via --load-extension=/extensions/metamask,/extensions/rabby.Solving Four Production Kubernetes Traps in linuxserver/chromiumHardening linuxserver/chromium on Kubernetes requires working with s6-overlay rather than fighting it. Because LinuxServer base images start s6-overlay as PID 1 root to prepare /run and setuid down to abc (PUID=1000), enforcing runAsNonRoot: true causes immediate startup failure. Instead, drop ALL Linux capabilities and restore strictly the four syscalls verified minimal for s6-overlay (CHOWN, DAC_OVERRIDE, SETGID, SETUID), set allowPrivilegeEscalation: false, leave seccompProfile: RuntimeDefault (never Unconfined against untrusted dApps; Chromium detects active seccomp and automatically falls back to --no-sandbox inside the hardened container boundary), set automountServiceAccountToken: false, and enable HARDEN_DESKTOP=true—which strips sudo, removes terminal emulators, disables xdg-open, and locks out file-transfer and command-launcher sidebar UIs.Exposing Chrome DevTools Protocol (9222) safely turns an apparent image quirk into a major security advantage. Inside Selkies-based linuxserver/chromium containers, Chromium binds CDP strictly to 127.0.0.1:9222 even if --remote-debugging-address=0.0.0.0 is supplied (linuxserver/docker-chromium #71). Because kubectl port-forward is relayed by the kubelet to the CRI runtime, which dials targets from inside the pod's own network namespace, host-side Playwright MCP and Chrome DevTools MCP reach 127.0.0.1:9222 transparently over http://127.0.0.1:9220..9229, while CDP remains completely unreachable from any other pod over the CNI network. For readiness and liveness checks, use exec probes invoking curl against 127.0.0.1:9222/json/version rather than httpGet (kubelet executes httpGet probes from the node namespace against the pod IP, which would fail against a loopback listener).Live 1:1 human viewing and mouse/keyboard takeover ride Selkies's built-in HTTPS listener on container port 3001. Modern browsers require a Secure Context for Selkies's WebCodecs decoder, and port 3001 serves direct HTTPS with a self-signed certificate issued for localhost and 127.0.0.1. Forwarding pod port 3001 to host 127.0.0.1:3010..3019 gives immediate human takeover at https://127.0.0.1:301<i> with zero reverse proxy.Finally, backing /config with a pod-local emptyDir (sizeLimit: 2Gi) and /dev/shm with a 512Mi memory-backed emptyDir (sized so /dev/shm tmpfs cannot starve Chromium's heap inside the 2Gi cgroup v2 memory.max cap) delivers clean disposable resets. A fast busybox initContainer optionally copies a read-only golden profile from /home/bartosz/workshop/k8s-gpu-cluster/.browser-golden-profile (pre-seeded strictly with a disposable testnet-only wallet vault targeting local Anvil/Hardhat/Surfpool RPC—never mainnet keys) into /config on boot. With podManagementPolicy: Parallel, resetting browser #3 to a pristine state takes one command: kubectl delete pod -n qa-browsers chromium-3 (recreating identically named chromium-3 in seconds).NetworkPolicy Isolation and Single-Node CNI CaveatBecause both kubectl port-forward (CRI loopback) and the host-to-NodePort 30080 path completely avoid pod-to-pod bridge traffic, qa-browsers enforces a 100% deny-all Ingress NetworkPolicy (ingress: []) paired with an Egress NetworkPolicy allowing only CoreDNS (kube-system:53) and public web/testnet RPC ports while explicitly blocking all RFC1918 LAN ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16), link-local metadata (169.254.0.0/16), CGNAT (100.64.0.0/10), the Kubernetes API (6443), and llm-inference (30080). If your frontend under test or local chain runs on the workstation (e.g., Vite on :5173, Next.js on :3000, or Anvil on :8545), uncomment the single pinned /32 workstation LAN IP + port egress block inside networkpolicy.yaml.Verify that your single-node cluster actually enforces NetworkPolicy objects: plain Flannel alone ignores them unless paired with k3s's bundled kube-router, Calico, Cilium, or Canal. Test enforcement immediately after applying manifests by running kubectl exec -n qa-browsers chromium-0 -- curl -m 2 http://<HOST_LAN_IP>:30080/health; the request must time out or be rejected.4. Complete One-Shot kubectl apply -k Kustomize DeploymentPlace the repository under /home/bartosz/workshop/k8s-gpu-cluster/qa-harness/ so a single command deploys either the default 1× 4-GPU UD-Q8_K_XL stack (kubectl apply -k deploy/overlays/single-4gpu) or the high-throughput 2× 2-GPU UD-Q6_K_XL stack (kubectl apply -k deploy/overlays/dual-2gpu).Step 0: Host Model & Pinned Extension Preparation (host/download-models.sh)Bash#!/usr/bin/env bash
set -euo pipefail

MODELS_ROOT="/home/bartosz/workshop/k8s-gpu-cluster/.models"
EXT_ROOT="/home/bartosz/workshop/k8s-gpu-cluster/.extensions"
GOLDEN_ROOT="/home/bartosz/workshop/k8s-gpu-cluster/.browser-golden-profile"

mkdir -p "$MODELS_ROOT/Qwen4-35B-A3B-GGUF" "$EXT_ROOT" "$GOLDEN_ROOT"

# 1. Default 1x4-GPU quant: Unsloth UD-Q8_K_XL (Shard 1: 40.53 GB trunk + Shard 2: 21.76 GB Q8_0 PLE)
#    plus native BF16 vision projector (903 MB).
hf download unsloth/Qwen4-35B-A3B-GGUF \
  --include "UD-Q8_K_XL/*" "mmproj-BF16.gguf" \
  --local-dir "$MODELS_ROOT/Qwen4-35B-A3B-GGUF"

# Optional: Uncomment below if deploying overlays/dual-2gpu (UD-Q6_K_XL: 30.50 GB + 21.76 GB Q8_0 PLE)
# hf download unsloth/Qwen4-35B-A3B-GGUF \
#   --include "UD-Q6_K_XL/*" \
#   --local-dir "$MODELS_ROOT/Qwen4-35B-A3B-GGUF"

# 2. Place verified, unpacked MV3 wallet extensions in $EXT_ROOT/<wallet>/
#    Keep the original CRX public "key" in manifest.json for deterministic chrome-extension://<id>/ URLs.
#    Expected directories for CHROME_CLI:
#      $EXT_ROOT/metamask/manifest.json
#      $EXT_ROOT/rabby/manifest.json
chmod -R a+rX "$MODELS_ROOT/Qwen4-35B-A3B-GGUF" "$EXT_ROOT" "$GOLDEN_ROOT"
Base Manifests (deploy/base/)deploy/base/kustomization.yamlYAMLapiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization

resources:
  - namespaces.yaml
  - llm/deployment.yaml
  - llm/service.yaml
  - browsers/configmap-policies.yaml
  - browsers/service-headless.yaml
  - browsers/statefulset.yaml
  - browsers/networkpolicy.yaml
deploy/base/namespaces.yamlYAMLapiVersion: v1
kind: Namespace
metadata:
  name: llm-inference
  labels:
    pod-security.kubernetes.io/enforce: privileged
---
apiVersion: v1
kind: Namespace
metadata:
  name: qa-browsers
  labels:
    pod-security.kubernetes.io/enforce: baseline
    pod-security.kubernetes.io/warn: baseline
deploy/base/llm/deployment.yamlIf your cluster exposes AMD GPUs via raw /dev/kfd and /dev/dri hostPaths instead of the AMD Kubernetes GPU Device Plugin (amd.com/gpu), remove amd.com/gpu: "4", uncomment supplementalGroups (matching host video/render GIDs), mount /dev/kfd + /dev/dri, and set HIP_VISIBLE_DEVICES: "0,1,2,3".YAMLapiVersion: apps/v1
kind: Deployment
metadata:
  name: llamacpp-qwen4
  namespace: llm-inference
  labels:
    app: llamacpp-qwen4
    pool: primary
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: llamacpp-qwen4
      pool: primary
  template:
    metadata:
      labels:
        app: llamacpp-qwen4
        pool: primary
    spec:
      automountServiceAccountToken: false
      terminationGracePeriodSeconds: 30
      # Uncomment if NOT using the amd.com/gpu device plugin (set host video/render GIDs):
      # securityContext:
      #   supplementalGroups: [44, 105]
      containers:
        - name: llama-server
          # Immutable ROCm 10.2 tag (or bump to latest -r489+ / :rocm-10.2 from release.json)
          image: ghcr.io/stew675/llama-cpp-rdna-boosts:full-rocm-10.2-v19-8e821c729-r483
          imagePullPolicy: IfNotPresent
          securityContext:
            # Required for --lazy-mode mlock to pin the 20.3 GiB Q8_0 PLE table in host RAM.
            # If admission policy forbids IPC_LOCK, drop this block and change --lazy-mode to "on".
            capabilities:
              add: ["IPC_LOCK"]
          env:
            - name: GGML_CUDA_P2P
              value: "1"
            # Only set HIP_VISIBLE_DEVICES explicitly if bypassing the amd.com/gpu device plugin:
            # - name: HIP_VISIBLE_DEVICES
            #   value: "0,1,2,3"
          args:
            - "--model"
            - "/models/Qwen4-35B-A3B-GGUF/UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf"
            - "--mmproj"
            - "/models/Qwen4-35B-A3B-GGUF/mmproj-BF16.gguf"
            - "--mmproj-device"
            - "ROCm3"
            - "--alias"
            - "qwen4-35b-a3b"
            - "--host"
            - "0.0.0.0"
            - "--port"
            - "8080"
            - "--device"
            - "ROCm0,ROCm1,ROCm2,ROCm3"
            - "--split-mode"
            - "tensor"
            - "--tensor-split"
            - "1,1,1,1"
            - "--fit"
            - "off"
            - "-ngl"
            - "99"
            - "--n-cpu-moe"
            - "0"
            - "-ot"
            - "per_layer_token_embd=CPU"
            - "--load-mode"
            - "dio"
            - "--lazy-mode"
            - "mlock"
            - "-fa"
            - "on"
            - "-ctk"
            - "q8_0"
            - "-ctv"
            - "q8_0"
            - "--parallel"
            - "8"
            - "--ctx-size"
            - "1048576"
            - "--no-kv-unified"
            - "-b"
            - "2048"
            - "-ub"
            - "1024"
            - "--image-max-tokens"
            - "1024"
            - "--cache-ram"
            - "8192"
            - "--threads"
            - "16"
            - "--threads-http"
            - "8"
            - "--jinja"
            - "--reasoning"
            - "auto"
            - "--reasoning-format"
            - "deepseek"
            - "--reasoning-preserve"
            - "--reasoning-budget"
            - "8192"
            - "--chat-template-kwargs"
            - '{"reasoning_effort":"low","preserve_thinking":true}'
            - "--temp"
            - "1.0"
            - "--top-p"
            - "0.95"
            - "--top-k"
            - "20"
            - "--min-p"
            - "0.01"
            - "--presence-penalty"
            - "0.5"
            - "--repeat-penalty"
            - "1.0"
            - "--metrics"
            - "--slots"
          ports:
            - name: http
              containerPort: 8080
              protocol: TCP
          resources:
            requests:
              cpu: "8"
              memory: "40Gi"
              amd.com/gpu: "4"
            limits:
              cpu: "24"
              memory: "80Gi"
              amd.com/gpu: "4"
          startupProbe:
            httpGet:
              path: /health
              port: 8080
            initialDelaySeconds: 15
            periodSeconds: 10
            failureThreshold: 30
          readinessProbe:
            httpGet:
              path: /health
              port: 8080
            periodSeconds: 10
            timeoutSeconds: 5
          livenessProbe:
            httpGet:
              path: /health
              port: 8080
            periodSeconds: 30
            timeoutSeconds: 5
          volumeMounts:
            - name: models
              mountPath: /models
              readOnly: true
            - name: dshm
              mountPath: /dev/shm
      volumes:
        - name: models
          hostPath:
            path: /home/bartosz/workshop/k8s-gpu-cluster/.models
            type: Directory
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 4Gi
deploy/base/llm/service.yamlYAMLapiVersion: v1
kind: Service
metadata:
  name: llamacpp-qwen4
  namespace: llm-inference
  labels:
    app: llamacpp-qwen4
    pool: primary
spec:
  type: NodePort
  externalTrafficPolicy: Local
  selector:
    app: llamacpp-qwen4
    pool: primary
  ports:
    - name: http
      port: 8080
      targetPort: 8080
      nodePort: 30080
      protocol: TCP
deploy/base/browsers/configmap-policies.yamlYAMLapiVersion: v1
kind: ConfigMap
metadata:
  name: chromium-managed-policies
  namespace: qa-browsers
data:
  policies.json: |
    {
      "DeveloperToolsAvailability": 1,
      "ExtensionDeveloperModeSettings": 0,
      "PasswordManagerEnabled": false,
      "AutofillAddressEnabled": false,
      "AutofillCreditCardEnabled": false,
      "MetricsReportingEnabled": false,
      "DefaultNotificationsSetting": 2,
      "BackgroundModeEnabled": false
    }
deploy/base/browsers/service-headless.yamlYAMLapiVersion: v1
kind: Service
metadata:
  name: chromium-headless
  namespace: qa-browsers
  labels:
    app: qa-chromium
spec:
  clusterIP: None
  publishNotReadyAddresses: true
  selector:
    app: qa-chromium
  ports:
    - name: selkies-https
      port: 3001
      targetPort: 3001
deploy/base/browsers/statefulset.yamlYAMLapiVersion: apps/v1
kind: StatefulSet
metadata:
  name: chromium
  namespace: qa-browsers
  labels:
    app: qa-chromium
spec:
  serviceName: chromium-headless
  replicas: 10
  podManagementPolicy: Parallel
  selector:
    matchLabels:
      app: qa-chromium
  template:
    metadata:
      labels:
        app: qa-chromium
    spec:
      automountServiceAccountToken: false
      terminationGracePeriodSeconds: 10
      securityContext:
        seccompProfile:
          type: RuntimeDefault
      initContainers:
        - name: seed-profile
          image: busybox:1.36.1
          imagePullPolicy: IfNotPresent
          command:
            - sh
            - -ec
            - |
              if [ -d /golden-profile ] && [ "$(ls -A /golden-profile 2>/dev/null)" ]; then
                cp -a /golden-profile/. /config/
              fi
              chown -R 1000:1000 /config
          securityContext:
            allowPrivilegeEscalation: false
            capabilities:
              drop: ["ALL"]
              add: ["CHOWN", "DAC_OVERRIDE", "FOWNER"]
          volumeMounts:
            - name: profile-ephemeral
              mountPath: /config
            - name: golden-profile
              mountPath: /golden-profile
              readOnly: true
      containers:
        - name: chromium
          image: lscr.io/linuxserver/chromium:latest
          imagePullPolicy: IfNotPresent
          securityContext:
            # s6-overlay boots as UID 0 and drops to PUID/PGID 1000; minimal verified cap set:
            allowPrivilegeEscalation: false
            capabilities:
              drop: ["ALL"]
              add: ["CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"]
          env:
            - name: PUID
              value: "1000"
            - name: PGID
              value: "1000"
            - name: TZ
              value: "Etc/UTC"
            - name: HARDEN_DESKTOP
              value: "true"
            - name: SELKIES_USE_CPU
              value: "true|locked"
            - name: SELKIES_ENCODER
              value: "h264enc,jpeg"
            - name: SELKIES_FRAMERATE
              value: "15,5-30"
            - name: SELKIES_MANUAL_WIDTH
              value: "1440"
            - name: SELKIES_MANUAL_HEIGHT
              value: "900"
            - name: SELKIES_AUDIO_ENABLED
              value: "false|locked"
            # Omit --remote-debugging-address=0.0.0.0 so CDP stays loopback-only (127.0.0.1:9222).
            # Update --load-extension list to match unpacked folders under host .extensions/
            - name: CHROME_CLI
              value: "--remote-debugging-port=9222 --remote-allow-origins=* --no-first-run --no-default-browser-check --disable-background-networking --disable-sync --window-size=1440,900 --load-extension=/extensions/metamask,/extensions/rabby about:blank"
          ports:
            - name: selkies-https
              containerPort: 3001
              protocol: TCP
          resources:
            requests:
              cpu: "500m"
              memory: "1Gi"
            limits:
              cpu: "2"
              memory: "2Gi"
          readinessProbe:
            exec:
              command:
                - sh
                - -c
                - "curl -sf http://127.0.0.1:9222/json/version >/dev/null && curl -skf https://127.0.0.1:3001/ >/dev/null"
            initialDelaySeconds: 8
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 12
          livenessProbe:
            exec:
              command:
                - sh
                - -c
                - "curl -sf http://127.0.0.1:9222/json/version >/dev/null"
            initialDelaySeconds: 20
            periodSeconds: 15
            timeoutSeconds: 5
          volumeMounts:
            - name: profile-ephemeral
              mountPath: /config
            - name: dshm
              mountPath: /dev/shm
            - name: extensions
              mountPath: /extensions
              readOnly: true
            - name: managed-policies
              mountPath: /etc/chromium/policies/managed/policies.json
              subPath: policies.json
              readOnly: true
      volumes:
        - name: profile-ephemeral
          emptyDir:
            sizeLimit: 2Gi
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 512Mi
        - name: extensions
          hostPath:
            path: /home/bartosz/workshop/k8s-gpu-cluster/.extensions
            type: DirectoryOrCreate
        - name: golden-profile
          hostPath:
            path: /home/bartosz/workshop/k8s-gpu-cluster/.browser-golden-profile
            type: DirectoryOrCreate
        - name: managed-policies
          configMap:
            name: chromium-managed-policies
deploy/base/browsers/networkpolicy.yamlYAMLapiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: qa-chromium-isolation
  namespace: qa-browsers
spec:
  podSelector:
    matchLabels:
      app: qa-chromium
  policyTypes:
    - Ingress
    - Egress
  # 100% Deny-All Pod Ingress: kubectl port-forward dials 127.0.0.1 via CRI loopback inside the pod netns.
  ingress: []
  egress:
    # 1. Cluster DNS only
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: kube-system
          podSelector:
            matchLabels:
              k8s-app: kube-dns
      ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    # 2. Public Web + Testnet RPC/WebSockets — explicitly blocks all RFC1918 LAN, K8s CIDRs, metadata, and NodePort 30080
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except:
              - 10.0.0.0/8
              - 172.16.0.0/12
              - 192.168.0.0/16
              - 169.254.0.0/16
              - 100.64.0.0/10
      ports:
        - protocol: TCP
          port: 80
        - protocol: TCP
          port: 443
        - protocol: TCP
          port: 8545
        - protocol: TCP
          port: 8546
    # 3. Optional: Uncomment and set your workstation LAN IP to let browsers reach local Vite/Next.js/Anvil dev servers ONLY
    # - to:
    #     - ipBlock:
    #         cidr: 192.168.1.50/32
    #   ports:
    #     - protocol: TCP
    #       port: 3000
    #     - protocol: TCP
    #       port: 5173
    #     - protocol: TCP
    #       port: 8545
Overlays (deploy/overlays/)deploy/overlays/single-4gpu/kustomization.yaml (Production Default)YAMLapiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization

resources:
  - ../../base
deploy/overlays/dual-2gpu/kustomization.yaml (High-Throughput Opt-In: 2× 2-GPU UD-Q6_K_XL)YAMLapiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization

resources:
  - ../../base
  - pool-b.yaml

patches:
  - path: patch-pool-a.yaml
deploy/overlays/dual-2gpu/patch-pool-a.yamlYAMLapiVersion: apps/v1
kind: Deployment
metadata:
  name: llamacpp-qwen4
  namespace: llm-inference
spec:
  template:
    spec:
      containers:
        - name: llama-server
          # Under amd.com/gpu: "2", the AMD device plugin allocates two disjoint cards automatically
          # (exposed inside each pod as ROCm0,ROCm1). Only set HIP_VISIBLE_DEVICES="0,1" / "2,3"
          # if you bypass the device plugin and pass raw /dev/kfd + /dev/dri mounts.
          args:
            - "--model"
            - "/models/Qwen4-35B-A3B-GGUF/UD-Q6_K_XL/Qwen4-35B-A3B-UD-Q6_K_XL-00001-of-00002.gguf"
            - "--mmproj"
            - "/models/Qwen4-35B-A3B-GGUF/mmproj-BF16.gguf"
            - "--mmproj-device"
            - "ROCm1"
            - "--alias"
            - "qwen4-35b-a3b"
            - "--host"
            - "0.0.0.0"
            - "--port"
            - "8080"
            - "--device"
            - "ROCm0,ROCm1"
            - "--split-mode"
            - "tensor"
            - "--tensor-split"
            - "1,1"
            - "--fit"
            - "off"
            - "-ngl"
            - "99"
            - "--n-cpu-moe"
            - "0"
            - "-ot"
            - "per_layer_token_embd=CPU"
            - "--load-mode"
            - "dio"
            - "--lazy-mode"
            - "on"
            - "-fa"
            - "on"
            - "-ctk"
            - "q8_0"
            - "-ctv"
            - "q8_0"
            - "--parallel"
            - "4"
            - "--ctx-size"
            - "524288"
            - "--no-kv-unified"
            - "-b"
            - "2048"
            - "-ub"
            - "1024"
            - "--image-max-tokens"
            - "1024"
            - "--cache-ram"
            - "4096"
            - "--threads"
            - "10"
            - "--threads-http"
            - "4"
            - "--jinja"
            - "--reasoning"
            - "auto"
            - "--reasoning-format"
            - "deepseek"
            - "--reasoning-preserve"
            - "--reasoning-budget"
            - "8192"
            - "--chat-template-kwargs"
            - '{"reasoning_effort":"low","preserve_thinking":true}'
            - "--temp"
            - "1.0"
            - "--top-p"
            - "0.95"
            - "--top-k"
            - "20"
            - "--min-p"
            - "0.01"
            - "--presence-penalty"
            - "0.5"
            - "--repeat-penalty"
            - "1.0"
            - "--metrics"
            - "--slots"
          resources:
            requests:
              cpu: "6"
              memory: "24Gi"
              amd.com/gpu: "2"
            limits:
              cpu: "12"
              memory: "40Gi"
              amd.com/gpu: "2"
deploy/overlays/dual-2gpu/pool-b.yamlYAMLapiVersion: apps/v1
kind: Deployment
metadata:
  name: llamacpp-qwen4-b
  namespace: llm-inference
  labels:
    app: llamacpp-qwen4
    pool: secondary
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: llamacpp-qwen4
      pool: secondary
  template:
    metadata:
      labels:
        app: llamacpp-qwen4
        pool: secondary
    spec:
      automountServiceAccountToken: false
      terminationGracePeriodSeconds: 30
      containers:
        - name: llama-server
          image: ghcr.io/stew675/llama-cpp-rdna-boosts:full-rocm-10.2-v19-8e821c729-r483
          imagePullPolicy: IfNotPresent
          env:
            - name: GGML_CUDA_P2P
              value: "1"
            # Only set HIP_VISIBLE_DEVICES="2,3" if bypassing the amd.com/gpu device plugin.
          args:
            - "--model"
            - "/models/Qwen4-35B-A3B-GGUF/UD-Q6_K_XL/Qwen4-35B-A3B-UD-Q6_K_XL-00001-of-00002.gguf"
            - "--mmproj"
            - "/models/Qwen4-35B-A3B-GGUF/mmproj-BF16.gguf"
            - "--mmproj-device"
            - "ROCm1"
            - "--alias"
            - "qwen4-35b-a3b"
            - "--host"
            - "0.0.0.0"
            - "--port"
            - "8080"
            - "--device"
            - "ROCm0,ROCm1"
            - "--split-mode"
            - "tensor"
            - "--tensor-split"
            - "1,1"
            - "--fit"
            - "off"
            - "-ngl"
            - "99"
            - "--n-cpu-moe"
            - "0"
            - "-ot"
            - "per_layer_token_embd=CPU"
            - "--load-mode"
            - "dio"
            - "--lazy-mode"
            - "on"
            - "-fa"
            - "on"
            - "-ctk"
            - "q8_0"
            - "-ctv"
            - "q8_0"
            - "--parallel"
            - "4"
            - "--ctx-size"
            - "524288"
            - "--no-kv-unified"
            - "-b"
            - "2048"
            - "-ub"
            - "1024"
            - "--image-max-tokens"
            - "1024"
            - "--cache-ram"
            - "4096"
            - "--threads"
            - "10"
            - "--threads-http"
            - "4"
            - "--jinja"
            - "--reasoning"
            - "auto"
            - "--reasoning-format"
            - "deepseek"
            - "--reasoning-preserve"
            - "--reasoning-budget"
            - "8192"
            - "--chat-template-kwargs"
            - '{"reasoning_effort":"low","preserve_thinking":true}'
            - "--temp"
            - "1.0"
            - "--top-p"
            - "0.95"
            - "--top-k"
            - "20"
            - "--min-p"
            - "0.01"
            - "--presence-penalty"
            - "0.5"
            - "--repeat-penalty"
            - "1.0"
            - "--metrics"
            - "--slots"
          ports:
            - name: http
              containerPort: 8080
              protocol: TCP
          resources:
            requests:
              cpu: "6"
              memory: "24Gi"
              amd.com/gpu: "2"
            limits:
              cpu: "12"
              memory: "40Gi"
              amd.com/gpu: "2"
          startupProbe:
            httpGet:
              path: /health
              port: 8080
            initialDelaySeconds: 15
            periodSeconds: 10
            failureThreshold: 30
          readinessProbe:
            httpGet:
              path: /health
              port: 8080
            periodSeconds: 10
          volumeMounts:
            - name: models
              mountPath: /models
              readOnly: true
            - name: dshm
              mountPath: /dev/shm
      volumes:
        - name: models
          hostPath:
            path: /home/bartosz/workshop/k8s-gpu-cluster/.models
            type: Directory
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 2Gi
---
apiVersion: v1
kind: Service
metadata:
  name: llamacpp-qwen4-b
  namespace: llm-inference
  labels:
    app: llamacpp-qwen4
    pool: secondary
spec:
  type: NodePort
  externalTrafficPolicy: Local
  selector:
    app: llamacpp-qwen4
    pool: secondary
  ports:
    - name: http
      port: 8080
      targetPort: 8080
      nodePort: 30081
      protocol: TCP
Notice why dual-2gpu switches from --lazy-mode mlock to --lazy-mode on: under cgroup v2, Linux shares read-only physical page cache across both pods for the identical 20.27 GiB PLE file while charging only the first-touching cgroup and allowing safe kernel reclaim if either 40 GiB pod hits memory pressure.One-Shot Deployment & Smoke VerificationDeploy the full inference and 10-browser stack: kubectl apply -k deploy/overlays/single-4gpuWait for readiness across both namespaces: kubectl rollout status -n llm-inference deploy/llamacpp-qwen4 --timeout=300s && kubectl rollout status -n qa-browsers statefulset/chromium --timeout=180sVerify PLE VmLck residency and OpenAI-compatible serving on NodePort 30080: kubectl exec -n llm-inference deploy/llamacpp-qwen4 -- grep VmLck /proc/1/status && curl -s http://127.0.0.1:30080/v1/modelsVerify NetworkPolicy isolation (must time out or fail): `kubectl exec -n qa-browsers chromium-0 -- curl -m 2 http://<HOST_LAN_IP>:30080/health || echo "ISOLATION_OK"`5. Wiring OpenCode V2, MCP Servers, Fleet Tooling, and Master QA PromptsDeterministic 1:1 Host Mapping and Scoped MCP SeparationNever attach 10 Playwright MCP servers to a single OpenCode instance—injecting 250+ duplicated tool definitions balloons context and degrades tool selection. Instead, run 10 isolated OpenCode agent workspaces (qa-0 through qa-9), wiring each agent to one dedicated Playwright MCP server targeting its exact browser pod (127.0.0.1:922<i>) while reserving Chrome DevTools MCP exclusively for a scoped perf-debugger subagent pointed at the same CDP endpoint—preventing the documented 21-tool overlap collision where both servers spawn competing browsers or confuse click vs browser_click.Agent SlotKubernetes PodHost CDP Endpoint (MCP)Host Live GUI (1:1 Takeover)Default LLM Endpoint (single-4gpu)Split LLM Endpoint (dual-2gpu)qa-0 .. qa-4chromium-0 .. chromium-4http://127.0.0.1:9220 .. 9224https://127.0.0.1:3010 .. 3014http://127.0.0.1:30080/v1http://127.0.0.1:30080/v1qa-5 .. qa-9chromium-5 .. chromium-9http://127.0.0.1:9225 .. 9229https://127.0.0.1:3015 .. 3019http://127.0.0.1:30080/v1http://127.0.0.1:30081/v1OpenCode V2 Native Configuration (host/opencode.jsonc)Check your installed release line first with opencode --version (v2.5.x as of December 2026 vs maintenance v1.19.x). Four V2 schema details are critical for local multimodal Qwen4-35B-A3B: declare "capabilities": { "tools": true, "input": ["text", "image"], "output": ["text"] } so OpenCode does not strip screenshots client-side before sending them to llama-server; set "compatibility": { "reasoningField": "reasoning_content" } and restrict capabilities.reasoning.effort strictly to ["low", "high", "xhigh"] (never "medium", which triggers HTTP 400 from Qwen4's Jinja template); align "limit": { "context": 131072, "output": 32768 } with llama-server's 128K per-slot capacity; and nest MCP servers under mcp.servers with "codemode": false so Qwen4-35B-A3B invokes Playwright's structured tools directly instead of OpenCode V2's default Code Mode wrapper. Two minor OpenCode V2 quirks are worth expecting: the desktop model picker tooltip may display "No reasoning" on custom providers even while reasoning_content streams normally, and the upstream JSON-Schema file lags behind V2 keys (mcp.servers, disabled, codemode), so validate with opencode debug config rather than relying solely on IDE schema linting. Never mix V1 and V2 keys inside the same provider or MCP block.Config AreaOpenCode V2 Native Key (v2.x, Used Below)OpenCode V1 Legacy Key (v1.19.x Fallback)Provider registry & driverproviders.<id>.package: "@opencode/ai/providers/openai-compatible"provider.<id>.npm: "@ai-sdk/openai-compatible"Endpoint URLproviders.<id>.settings.baseURLprovider.<id>.options.baseURLMultimodal image flagcapabilities.input: ["text", "image"]modalities.input: ["text", "image"]MCP servers & togglemcp.servers.<name> with disabled: true/falsemcp.<name> with enabled: true/falseRegarding Chrome DevTools MCP (v1.13.x), Google officially targets Google Chrome and Chrome for Testing—treating other Chromium builds as best-effort. Verify the exact remote-CDP attach flag for your installed version via npx -y chrome-devtools-mcp@latest --help before enabling the chrome-devtools block (or rely solely on Playwright MCP's built-in --caps=vision,testing,network,devtools if you prefer one MCP server per slot).Code snippet// Template rendered per slot i (0..9) into .worktrees/qa-<i>/opencode.jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "local-rocm/qwen4-35b-a3b",
  "default_agent": "web3-visual-qa",
  "providers": {
    "local-rocm": {
      "name": "Local 4x7900XTX ROCm llama.cpp",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:30080/v1"
      },
      "compatibility": {
        "reasoningField": "reasoning_content"
      },
      "models": {
        "qwen4-35b-a3b": {
          "name": "Qwen4-35B-A3B (UD-Q8_K_XL Vision)",
          "capabilities": {
            "tools": true,
            "input": ["text", "image"],
            "output": ["text"],
            "reasoning": {
              "supported": true,
              "effort": ["low", "high", "xhigh"]
            }
          },
          "limit": {
            "context": 131072,
            "output": 32768
          }
        }
      }
    }
  },
  "mcp": {
    "servers": {
      "playwright": {
        "type": "local",
        "codemode": false,
        "command": [
          "npx",
          "-y",
          "@playwright/mcp@latest",
          "--cdp-endpoint",
          "http://127.0.0.1:9220",
          "--caps",
          "vision,testing,network,devtools"
        ]
      },
      "chrome-devtools": {
        "type": "local",
        "disabled": false,
        "codemode": false,
        "command": [
          "npx",
          "-y",
          "chrome-devtools-mcp@latest",
          "--browserUrl",
          "http://127.0.0.1:9220",
          "--no-usage-statistics"
        ]
      }
    }
  },
  "skills": [
    "./.opencode/skills/web3-wallet-mv3"
  ]
}
Run opencode reload after editing configs so OpenCode V2's shared background service refreshes its provider catalog and MCP definitions.Fleet Orchestration: Resilient Port-Forwarder, Clean Resets & Multi-Agent ToolingFor lightweight zero-dependency fleet operation, host/qa-fleet.sh supervises all 10 auto-reconnecting kubectl port-forward loops, resets individual dirty browser pods in seconds, and scaffolds 10 isolated git worktrees (.worktrees/qa-0..9) with slot-specific opencode.jsonc files. When you want visual multi-agent orchestration, shared task boards, and peer messaging on top of these exact 10 worktrees, layer OpenCode Ensemble (parallel OpenCode agent teams with peer messaging, shared task board, git worktree isolation, and live dashboard) or weave-agent-fleet (spawns isolated opencode serve instances per session via the OpenCode SDK), or invoke headless batch runs directly via opencode run --format json.Bash#!/usr/bin/env bash
# host/qa-fleet.sh — Port-forward supervisor, disposable reset, and 10-slot OpenCode worktree generator
set -euo pipefail

NS="qa-browsers"
CMD="${1:-help}"
MODE="${LLM_MODE:-single-4gpu}" # or "dual-2gpu"
REPO_ROOT="${REPO_ROOT:-$(pwd)}"
TEMPLATE="$REPO_ROOT/host/opencode.jsonc"
PID_DIR="/tmp/qa-fleet-pf"

start_pf_slot() {
  local i="$1"
  mkdir -p "$PID_DIR"
  (
    while true; do
      kubectl port-forward -n "$NS" --address 127.0.0.1 \
        "pod/chromium-${i}" "$((9220 + i)):9222" "$((3010 + i)):3001" \
        >/tmp/qa-fleet-pf/slot-${i}.log 2>&1 || true
      sleep 1
    done
  ) &
  echo $! > "$PID_DIR/slot-${i}.pid"
}

case "$CMD" in
  up)
    for i in $(seq 0 9); do
      start_pf_slot "$i"
      echo "Slot qa-${i}: CDP=http://127.0.0.1:$((9220 + i))  LiveGUI=https://127.0.0.1:$((3010 + i))"
    done
    ;;
  down)
    for f in "$PID_DIR"/slot-*.pid; do
      [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null || true
      rm -f "$f"
    done
    echo "All port-forwards stopped."
    ;;
  reset)
    target_slot="${2:?Usage: qa-fleet.sh reset <0-9|all>}"
    if [ "$target_slot" = "all" ]; then
      kubectl delete pod -n "$NS" -l app=qa-chromium --wait=false
      kubectl rollout status -n "$NS" statefulset/chromium --timeout=180s
    else
      kubectl delete pod -n "$NS" "chromium-${target_slot}"
      kubectl wait -n "$NS" --for=condition=Ready "pod/chromium-${target_slot}" --timeout=90s
    fi
    echo "Reset complete (port-forward loop auto-reconnects within ~1s)."
    ;;
  init-worktrees)
    git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null
    mkdir -p "$REPO_ROOT/.worktrees"
    for i in $(seq 0 9); do
      wt="$REPO_ROOT/.worktrees/qa-${i}"
      [ -d "$wt" ] || git -C "$REPO_ROOT" worktree add --detach "$wt" HEAD
      llm_port=30080
      if [ "$MODE" = "dual-2gpu" ] && [ "$i" -ge 5 ]; then llm_port=30081; fi
      sed \
        -e "s/127\.0\.0\.1:9220/127.0.0.1:$((9220 + i))/g" \
        -e "s/127\.0\.0\.1:30080/127.0.0.1:${llm_port}/g" \
        "$TEMPLATE" > "$wt/opencode.jsonc"
      cp "$REPO_ROOT/host/AGENTS.md" "$wt/AGENTS.md"
      mkdir -p "$wt/.opencode"
      cp -r "$REPO_ROOT/host/.opencode/." "$wt/.opencode/"
      echo "Initialized $wt -> CDP :$((9220 + i)), LLM :${llm_port}"
    done
    ;;
  *)
    echo "Usage: $0 {up|down|reset <0-9|all>|init-worktrees}"
    exit 1
    ;;
esac
Master Prompts, Scoped Subagents, and On-Demand Web3 SkillSplitting tool permissions cleanly between web3-visual-qa (Playwright MCP only) and perf-debugger (Chrome DevTools MCP only) keeps Qwen4-35B-A3B focused on deterministic Playwright actions while keeping full profiling depth one delegation away.host/AGENTS.md (Master QA Harness Contract)Visual Frontend & Web3 QA Harness ContractYou operate an isolated graphical Chromium browser bound exclusively to your assigned slot.Hard Operational RulesAccessibility Tree First, Screenshots for Visual Truth: Always navigate and interact via playwright_browser_snapshot and structured element refs. Take playwright_browser_take_screenshot ONLY to verify visual layout, CSS regressions, canvas/chart rendering, theme contrast, or Web3 transaction modals.Prevent Vision Context Bloat: Never accumulate >4 screenshots in active conversation history. After inspecting a screenshot, record concrete pixel/CSS observations in text (element, bounding anomaly, color/contrast, console error) before moving to the next scenario.Zero Fabricated Pass Verdicts: Never claim a UI flow, wallet signature, or regression test passed without direct tool evidence (DOM snapshot + console/network check + screenshot observation).Testnet-Only Web3 Guardrail: Refuse to import, sign, or transact on Ethereum Mainnet (chainId 1) or Solana Mainnet-Beta. Verify target chainId matches local Anvil/Hardhat/Surfpool or designated testnet before approving any wallet prompt.Human Takeover Escalation: If blocked by a CAPTCHA, hardware-style security prompt, or broken OAuth flow, pause execution and emit:HUMAN_TAKEOVER_REQUIRED | Live Browser: https://127.0.0.1:301<SLOT> | Reason: <concise blocker>Wait for human confirmation before resuming.Tool Separation: Use playwright_* tools for all navigation, DOM interaction, wallet popup switching, and screenshots. Delegate ONLY performance traces, Core Web Vitals, heap snapshots, or deep CDP network waterfalls to the perf-debugger subagent.host/.opencode/agents/web3-visual-qa.mddescription: Primary visual frontend and Web3 dApp QA engineer driving Playwright MCP on the assigned Chromium pod.mode: primarypermissions:action: ""
resource: ""effect: allowaction: "chrome-devtools_"
resource: ""effect: denyaction: subagentresource: perf-debuggereffect: allowExecute structured frontend and Web3 QA runs against the target application:Load the web3-wallet-mv3 skill whenever testing wallet connect, SIWE auth, token approvals, or transaction signing.Check desktop (1440x900) and mobile viewport layouts, zero uncaught console errors, zero failed 4xx/5xx API or RPC responses, and clean visual alignment.Delegate frame-drop, layout-shift (CLS), or memory-leak investigations to perf-debugger.Return a structured JSON/Markdown QA report listing: Pass/Fail verdict, exact reproduction steps, console/RPC errors, visual defects, and optional generated Playwright regression test code.host/.opencode/agents/perf-debugger.mddescription: Read-heavy Chrome DevTools MCP specialist for Lighthouse audits, performance traces, CLS, and CDP network/heap diagnosis.mode: subagentpermissions:action: ""
resource: ""effect: denyaction: "chrome-devtools_"
resource: ""effect: allowaction: readresource: "*"effect: allowYou attach to the exact same Chromium instance already navigated by the primary QA agent. Do NOT open a competing browser or mutate wallet state. Capture performance traces, Core Web Vitals (LCP/CLS/INP), failed RPC/WebSocket frames, or JS heap snapshots, and return root-cause diagnostics with file:line pointers back to the primary agent.host/.opencode/skills/web3-wallet-mv3/SKILL.mdname: web3-wallet-mv3
description: Playbook for driving pinned MV3 Web3 wallet extensions (MetaMask, Rabby, Phantom) inside isolated Chromium pods via Playwright MCP.MV3 Web3 Wallet Automation PlaybookDiscovering Wallet Popups: Never try clicking the Chromium toolbar icon. After clicking "Connect Wallet" or "Sign" in the dApp, call playwright_browser_tabs (action: "list") to detect newly spawned chrome-extension://<ID>/notification.html or popup.html targets, then switch to that tab index.Direct Extension Page Access: If a wallet needs initial unlock or network switching, open chrome-extension://<DETERMINISTIC_ID>/home.html in a tab and unlock with the disposable testnet password.MetaMask v13+ Auto-Re-Lock Recovery: MetaMask v13 can re-lock itself inside notification.html mid-flow. Always inspect the popup snapshot first; if a password input appears, unlock and re-verify the pending confirmation queue before clicking Confirm.Multi-Ecosystem Disambiguation (Phantom): Before confirming in multi-chain wallets, verify whether the popup displays an EVM (0x..., gas in ETH) or Solana (lamports/program instructions) payload and cross-check the expected network/amount.Post-Test Hygiene: If wallet nonce state or extension storage becomes corrupted across test cases, instruct the operator or harness to execute ./host/qa-fleet.sh reset <SLOT> rather than patching dirty extension IndexedDB state by hand.Operational Checklist & Known LimitationsStabilize Host AMD GPU Clocks: Inspect live sclk and DPM levels using scripts/tune-gpu.sh --status (from stew675/llama-cpp-rdna-boosts) so AMD's auto heuristic does not throttle clocks by 9%–19% between bursty QA turns.Verify CNI NetworkPolicy Enforcement: Confirm your single-node cluster runs kube-router (k3s), Calico, or Cilium; pure Flannel requires a policy controller before qa-browsers LAN/NodePort blocking takes effect.Keep Qwen4-35B-A3B Reasoning Bounded: Retain reasoning_effort: "low" with --reasoning-budget 8192 and --presence-penalty 0.5 for routine QA turns; escalate to #high or #xhigh OpenCode variants only for deep multi-file bug fixes.Know When to Switch Overlays or Add a Grounding Sidecar: Run deploy/overlays/single-4gpu as the baseline for 8-bit fidelity, 7.72 GiB/card VRAM safety margin (4.32 GiB worst-case if KV heads replicate pairwise), and unified prefix caching. Switch to deploy/overlays/dual-2gpu only if http://127.0.0.1:30080/slots shows persistent queueing across all 8 slots, and co-host a UI-TARS-1.5-7B or Qwen3.5-9B grounding sidecar on ROCm0 only if your QA suite requires pixel-accurate clicking inside opaque WebGL/Canvas dApps lacking Accessibility Tree nodes.