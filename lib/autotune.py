"""Auto-tune: offline validation/planning, live coordinate-descent benchmarking,
artifact generation (.state/tuned.env, .state/tune/*), resume and restore.

Only four allowlisted tunables may change: THREADS, THREADS_HTTP, CACHE_RAM_MB,
REASONING_BUDGET. Everything else is pinned by lib/guardrails.py.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from lib import guardrails, manifests
from lib.config import ConfigError, _parse_env_file, load_config
from lib import live_checks as lc

TUNABLE_ORDER = ("THREADS", "THREADS_HTTP", "CACHE_RAM_MB", "REASONING_BUDGET")
THREADS_ORDER = (16, 12, 8)
HTTP_ORDER = (8, 4)
CACHE_ORDER = (4096, 2048, 8192)
BUDGET_ORDER = (8192, 4096)
DEFAULT_BASELINE = {"THREADS": 16, "THREADS_HTTP": 8, "CACHE_RAM_MB": 4096, "REASONING_BUDGET": 8192}


# ---------------------------------------------------------------------------
# Pure selection rules (unit-tested offline)
# ---------------------------------------------------------------------------


def tunables_dict(threads: int, http: int, cache: int, budget: int) -> dict[str, int]:
    return {
        "THREADS": int(threads),
        "THREADS_HTTP": int(http),
        "CACHE_RAM_MB": int(cache),
        "REASONING_BUDGET": int(budget),
    }


def candidate_id(tunables: dict[str, int]) -> str:
    return (
        f"threads={tunables['THREADS']}|http={tunables['THREADS_HTTP']}|"
        f"cache={tunables['CACHE_RAM_MB']}|budget={tunables['REASONING_BUDGET']}"
    )


def select_perf_value(
    current_value: int,
    current_tps: float | None,
    alternatives: list[dict[str, Any]],
    min_improvement_pct: float = guardrails.MIN_IMPROVEMENT_PCT,
) -> int:
    """Adopt an alternative only if it passes gates and beats current by >= 3%.

    Among alternatives within 1% of the best, prefer the lower value.
    """
    if current_tps is None:
        return current_value
    eligible = [
        a for a in alternatives
        if a.get("accepted") and isinstance(a.get("tps"), (int, float))
        and a["tps"] >= current_tps * (1.0 + min_improvement_pct / 100.0)
    ]
    if not eligible:
        return current_value
    best_tps = max(float(a["tps"]) for a in eligible)
    near = [a for a in eligible if float(a["tps"]) >= best_tps * 0.99]
    return int(min(near, key=lambda a: int(a["value"]))["value"])


def select_cache_ram(
    results: list[dict[str, Any]],
    baseline: int = 4096,
    floor: float = guardrails.CACHE_RAM_PERF_FLOOR,
    max_ratio: float = guardrails.PREFIX_REUSE_MAX_RATIO,
) -> int:
    """Smallest cache value with reuse <= 0.85 and perf >= 98% of best."""
    accepted = [
        r for r in results
        if r.get("accepted") and isinstance(r.get("tps"), (int, float))
    ]
    if not accepted:
        return baseline
    best_tps = max(float(r["tps"]) for r in accepted)
    eligible = [
        r for r in accepted
        if isinstance(r.get("prefix_reuse_ratio"), (int, float))
        and r["prefix_reuse_ratio"] <= max_ratio
        and float(r["tps"]) >= floor * best_tps
    ]
    if not eligible:
        return baseline
    return int(min(eligible, key=lambda r: int(r["cache_ram_mb"]))["cache_ram_mb"])


def select_reasoning_budget(
    results: dict[int, dict[str, Any]],
    baseline: int = 8192,
    min_latency_pct: float = guardrails.BEHAVIOR_MIN_LATENCY_PCT,
) -> int:
    """Adopt 4096 only with 10/10 canary, canary >= 8192, and >= 5% faster."""
    r4096 = results.get(4096)
    r8192 = results.get(8192)
    if not r4096 or not r8192:
        return baseline
    if not r4096.get("accepted") or not r8192.get("accepted"):
        return baseline
    if int(r4096.get("canary_passed", 0)) != 10:
        return baseline
    if int(r4096.get("canary_passed", 0)) < int(r8192.get("canary_passed", 0)):
        return baseline
    lat4 = r4096.get("canary_latency_s")
    lat8 = r8192.get("canary_latency_s")
    if not isinstance(lat4, (int, float)) or not isinstance(lat8, (int, float)) or lat8 <= 0:
        return baseline
    if lat4 <= lat8 * (1.0 - min_latency_pct / 100.0):
        return 4096
    return baseline


# ---------------------------------------------------------------------------
# Env-file helpers
# ---------------------------------------------------------------------------


def tuned_env_path(root: Path) -> Path:
    return Path(root) / ".state" / "tuned.env"


def write_tuned_env(root: Path, tunables: dict[str, int]) -> None:
    path = tuned_env_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key}={int(tunables[key])}" for key in TUNABLE_ORDER]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def remove_tuned_env(root: Path) -> None:
    tuned_env_path(root).unlink(missing_ok=True)


def read_existing_tuned(root: Path) -> dict[str, int] | None:
    path = tuned_env_path(root)
    if not path.exists():
        return None
    raw = _parse_env_file(path)
    return {key: int(raw[key]) for key in TUNABLE_ORDER if key in raw}


def defaults_tunables(root: Path) -> dict[str, int]:
    raw = _parse_env_file(Path(root) / "config" / "defaults.env")
    return {key: int(raw[key]) for key in TUNABLE_ORDER}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tune_dir(root: Path) -> Path:
    return Path(root) / ".state" / "tune"


def append_record(root: Path, record: dict[str, Any]) -> None:
    path = tune_dir(root) / "runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def read_records(root: Path) -> list[dict[str, Any]]:
    path = tune_dir(root) / "runs.jsonl"
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records


# ---------------------------------------------------------------------------
# Plan / dry-run helpers
# ---------------------------------------------------------------------------


def _plan_entries(tunables: dict[str, int], fast: bool, skip_behavior: bool) -> list[dict[str, Any]]:
    """Ordered candidate plan used by dry-run/estimate (same grid/order as run)."""
    entries = [{
        "stage": "baseline",
        "tunables": dict(tunables),
        "restart": False,
        "benchmark": "full",
    }]
    for t in THREADS_ORDER:
        if t == tunables["THREADS"]:
            continue
        entries.append({
            "stage": "threads",
            "tunables": {**tunables, "THREADS": t},
            "restart": True,
            "benchmark": "full",
        })
    if not fast:
        for h in HTTP_ORDER:
            if h == tunables["THREADS_HTTP"]:
                continue
            entries.append({
                "stage": "http",
                "tunables": {**tunables, "THREADS_HTTP": h},
                "restart": True,
                "benchmark": "full (at best THREADS)",
            })
        for c in CACHE_ORDER:
            if c == tunables["CACHE_RAM_MB"]:
                continue
            entries.append({
                "stage": "cache",
                "tunables": {**tunables, "CACHE_RAM_MB": c},
                "restart": True,
                "benchmark": "full (at best THREADS/THREADS_HTTP)",
            })
        if not skip_behavior:
            entries.append({
                "stage": "canary",
                "tunables": {**tunables, "REASONING_BUDGET": 4096},
                "restart": True,
                "benchmark": "10-check canary (8192 vs 4096 at best perf/cache)",
            })
    return entries


def _validate_candidate_args(root: Path, tunables: dict[str, int]) -> list[str]:
    """Validate guardrails for candidate tunables using a temp config fixture."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "config").mkdir()
        shutil.copy2(Path(root) / "config" / "defaults.env", tmp / "config" / "defaults.env")
        host_src = Path(root) / "config" / "host.env"
        if not host_src.exists():
            host_src = Path(root) / "config" / "host.env.example"
        shutil.copy2(host_src, tmp / "config" / "host.env")
        (tmp / ".state").mkdir()
        write_tuned_env(tmp, tunables)
        cfg = load_config(tmp, require_host=True, include_tuned=True)
        return guardrails.validate_args(guardrails.build_args(cfg), cfg)


@dataclass
class ApplyResult:
    ok: bool
    error: str = ""
    restart_seconds: float = 0.0
    cfg: Any = None
    checks: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Live operations used by Tuner (monkeypatchable in tests via FakeOps)
# ---------------------------------------------------------------------------


class LiveOps:
    """Real cluster/LLM operations for auto-tune."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.bench_calls = 0

    def _kubectl(self, args: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
        return subprocess.run(["kubectl"] + args, capture_output=True, text=True, timeout=timeout)

    def apply_and_rollout(self, cfg: Any, timeout: int = 600) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            _, path = manifests.write_render(cfg, self.root)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"render failed: {exc}"}
        apply = self._kubectl(["apply", "-f", str(path)], timeout=180)
        if apply.returncode != 0:
            return {"ok": False, "error": f"kubectl apply failed: {apply.stderr.strip()[:300]}"}
        rollout = self._kubectl([
            "rollout", "status", f"deploy/{cfg.LLM_NAME}", "-n", cfg.LLM_NAMESPACE,
            f"--timeout={timeout}s",
        ], timeout=timeout + 30)
        if rollout.returncode != 0:
            return {"ok": False, "error": f"rollout failed: {(rollout.stderr or rollout.stdout).strip()[:300]}"}
        restart_seconds = time.monotonic() - t0
        # Wait briefly for /health and validate slots/restarts/VmLck/memory.
        deadline = time.monotonic() + 90
        health_ok = False
        while time.monotonic() < deadline:
            if lc.health_ok(cfg, timeout=3.0):
                health_ok = True
                break
            time.sleep(1.0)
        if not health_ok:
            return {"ok": False, "error": "health check did not become ready within 90s",
                    "restart_seconds": restart_seconds}
        slots_ok, slots_payload = lc.slots_data(cfg)
        gates: dict[str, bool] = {
            "health": health_ok,
            "slots": bool(slots_ok and isinstance(slots_payload, list) and len(slots_payload) == cfg.BOTS),
        }
        vmlck = lc.vmlck_kb(cfg)
        args = lc.deployment_args(cfg) or manifests.llm_args_from_resources(manifests.build(cfg), cfg)
        lazy = lc.lazy_mode_of(args)
        if lazy == "mlock":
            gates["vmlck"] = vmlck is not None and vmlck >= guardrails.MIN_VMLCK_KB
        mem_now, mem_max, mem_detail = lc.pod_memory_gib(cfg)
        gates["memory"] = mem_now is not None and mem_now < guardrails.MAX_POD_MEMORY_GIB
        restarts = lc.llm_restarts(cfg)
        gates["restarts"] = restarts == 0
        problems = [f"{k} gate failed" for k, v in gates.items() if not v]
        if lazy == "mlock" and not gates.get("vmlck"):
            problems.append(f"VmLck={vmlck} kB < {guardrails.MIN_VMLCK_KB} kB (IPC_LOCK/capability check)")
        if problems:
            return {
                "ok": False, "error": "; ".join(problems), "restart_seconds": restart_seconds,
                "vmlck_kb": vmlck, "memory_gib": mem_now, "gates": gates, "checks": {
                    "vmlck_kb": vmlck, "memory_gib": mem_now,
                },
            }
        return {
            "ok": True, "error": "", "restart_seconds": restart_seconds,
            "vmlck_kb": vmlck, "memory_gib": mem_now, "memory_max_gib": mem_max,
            "slots": len(slots_payload) if isinstance(slots_payload, list) else None,
            "restarts": restarts, "gates": gates,
            "checks": {"vmlck_kb": vmlck, "memory_gib": mem_now},
        }

    def sample_memory(self, cfg: Any) -> float | None:
        cur, _, _ = lc.pod_memory_gib(cfg)
        return cur

    def verify_smoke(self, cfg: Any) -> tuple[bool, str]:
        checks: list[str] = []
        if not lc.health_ok(cfg, timeout=5.0):
            return False, "health failed"
        models = lc.http_get_json(cfg.LLM_URL + "/models", timeout=10)
        ids = []
        if isinstance(models.get("data"), dict):
            ids = [m.get("id") for m in models["data"].get("data", []) if isinstance(m, dict)]
        if cfg.LLM_ALIAS not in ids:
            return False, f"alias {cfg.LLM_ALIAS} missing from /v1/models"
        checks.append("health+models")
        n = lc.nonce()
        res = lc.chat(
            cfg, [{"role": "user", "content": f"Reply with exactly: SMOKE-{n}"}],
            max_tokens=256, temperature=0.2, timeout=180,
        )
        if res["status"] != 200 or f"SMOKE-{n}" not in lc.message_content(res.get("data")):
            return False, f"solo chat failed: status={res['status']} content={lc.message_content(res.get('data'))[:60]!r}"
        checks.append("solo")
        res_tool = lc.chat(
            cfg,
            [{"role": "user", "content": "Call get_weather for Paris. Do not answer in text."}],
            max_tokens=1024, temperature=0.2, tools=[lc.WEATHER_TOOL], tool_choice="auto",
            timeout=180,
        )
        calls = lc.message_tool_calls(res_tool.get("data"))
        tool_ok = False
        if res_tool["status"] == 200 and calls:
            fn = calls[0].get("function", {}) if isinstance(calls[0], dict) else {}
            try:
                args = json.loads(fn.get("arguments")) if isinstance(fn.get("arguments"), str) else fn.get("arguments")
                tool_ok = fn.get("name") == "get_weather" and "paris" in str((args or {}).get("city", "")).lower()
            except (json.JSONDecodeError, TypeError):
                tool_ok = False
        if not tool_ok:
            return False, f"tool call failed: status={res_tool['status']}"
        checks.append("tool")
        png = lc.test_png("green-white", cfg.BROWSER_WIDTH, cfg.BROWSER_HEIGHT)
        res_v = lc.chat(
            cfg,
            lc.vision_messages("What color is the background outside the white rectangle? One word.", png),
            max_tokens=512, temperature=0.2, timeout=180,
        )
        if res_v["status"] != 200 or "green" not in lc.message_content(res_v.get("data")).lower():
            return False, f"vision failed: status={res_v['status']} content={lc.message_content(res_v.get('data'))[:60]!r}"
        checks.append("vision")
        # 4-way (or BOTS-way) concurrent nonce check.
        base_n = lc.nonce()
        tokens = [f"SMOKE-{base_n}-{i}" for i in range(cfg.BOTS)]

        def _one(i: int) -> bool:
            r = lc.chat(
                cfg,
                [{"role": "user", "content": f"Reply with exactly: {tokens[i]}"}],
                max_tokens=256, temperature=0.2, timeout=180,
            )
            content = lc.message_content(r.get("data"))
            return r["status"] == 200 and tokens[i] in content and not any(
                tokens[j] in content for j in range(len(tokens)) if j != i
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.BOTS) as pool:
            results = list(pool.map(_one, range(cfg.BOTS)))
        if not all(results):
            return False, f"concurrent nonce smoke failed: {results}"
        checks.append(f"{cfg.BOTS}-way")
        return True, "+".join(checks)

    def preconditions(self, cfg: Any, strict_clocks: bool = False, rounds: int = 3) -> dict[str, Any]:
        warnings: list[str] = []
        # Rendered args valid.
        try:
            resources = manifests.build(cfg)
            problems = manifests.validate_resources(resources, cfg)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"manifest build/guardrail failed: {exc}", "warnings": warnings}
        if problems:
            return {"ok": False, "error": f"guardrail validation failed: {problems}", "warnings": warnings}
        # Deployment Ready, health, models, slots.
        rollout = self._kubectl([
            "rollout", "status", f"deploy/{cfg.LLM_NAME}", "-n", cfg.LLM_NAMESPACE, "--timeout=60s",
        ], timeout=90)
        if rollout.returncode != 0:
            return {"ok": False, "error": "Deployment not Ready", "warnings": warnings}
        if not lc.health_ok(cfg, timeout=5.0):
            return {"ok": False, "error": "/health not 200", "warnings": warnings}
        models = lc.http_get_json(cfg.LLM_URL + "/models", timeout=10)
        ids = []
        if isinstance(models.get("data"), dict):
            ids = [m.get("id") for m in models["data"].get("data", []) if isinstance(m, dict)]
        if cfg.LLM_ALIAS not in ids:
            return {"ok": False, "error": f"/v1/models missing alias {cfg.LLM_ALIAS}", "warnings": warnings}
        slots_ok, slots_payload = lc.slots_data(cfg)
        if not (slots_ok and isinstance(slots_payload, list) and len(slots_payload) == cfg.BOTS):
            return {"ok": False, "error": "unexpected /slots count", "warnings": warnings}
        # VmLck + memory.
        args = lc.deployment_args(cfg) or manifests.llm_args_from_resources(resources, cfg)
        lazy = lc.lazy_mode_of(args)
        vmlck = lc.vmlck_kb(cfg)
        if lazy == "mlock":
            if vmlck is None or vmlck < guardrails.MIN_VMLCK_KB:
                return {
                    "ok": False,
                    "error": (
                        f"VmLck={vmlck} kB < {guardrails.MIN_VMLCK_KB} kB with --lazy-mode mlock; "
                        "check IPC_LOCK admission/capability (host memlock is tiny) before tuning"
                    ),
                    "warnings": warnings,
                }
        else:
            warnings.append(f"deployment lazy-mode={lazy} (VmLck gate waived)")
        mem_now, _, _ = lc.pod_memory_gib(cfg)
        if mem_now is None or mem_now >= guardrails.MAX_POD_MEMORY_GIB:
            return {"ok": False, "error": f"memory.current={mem_now} GiB >= {guardrails.MAX_POD_MEMORY_GIB} GiB",
                    "warnings": warnings}
        # Other GPU pods.
        pods = lc.kubectl_json(["get", "pods", "-A", "-o", "json"]) or {"items": []}
        other_gpu = []
        for pod in pods.get("items", []):
            ns = pod.get("metadata", {}).get("namespace", "")
            name = pod.get("metadata", {}).get("name", "")
            labels = pod.get("metadata", {}).get("labels", {}) or {}
            if ns == cfg.LLM_NAMESPACE and labels.get("app") == cfg.LLM_NAME:
                continue
            if pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                continue
            for container in (
                pod.get("spec", {}).get("containers", []) + pod.get("spec", {}).get("initContainers", [])
            ):
                res = container.get("resources", {}) or {}
                if any((res.get(sec) or {}).get("amd.com/gpu") for sec in ("requests", "limits")):
                    other_gpu.append(f"{ns}/{name}")
                    break
        if other_gpu:
            return {"ok": False, "error": f"other GPU pods running: {', '.join(other_gpu)}", "warnings": warnings}
        # Load average.
        load1 = os.getloadavg()[0]
        if load1 > 8:
            warnings.append(f"host load average {load1:.1f} > 8 (benchmark noise risk)")
        # GPU clocks + warm-up.
        before_cards = lc.gpuclock.read_all()
        warm = lc.chat(
            cfg,
            [{"role": "user", "content": "Count from 1 to 120, separated by spaces."}],
            max_tokens=256, temperature=0.2, timeout=180,
        )
        if warm["status"] != 200:
            return {"ok": False, "error": f"warm-up request failed: status={warm['status']} {warm['error'][:120]}",
                    "warnings": warnings}
        after_cards = lc.gpuclock.read_all()
        active = [int(c["active_sclk_mhz"]) for c in after_cards]
        dpm_levels = [str(c["dpm_level"]) for c in after_cards]
        low = [
            f"{c['card']}={c['active_sclk_mhz']}MHz" for c in after_cards
            if int(c["active_sclk_mhz"]) < 2000
        ]
        clock_info = {
            "dpm_level": "high" if all(d == "high" for d in dpm_levels) else ",".join(dpm_levels),
            "dpm_levels": dpm_levels,
            "active_sclk_mhz": active,
            "gpu_sclk_mhz": min(active) if active else 0,
            "before": [{"card": c["card"], "dpm": c["dpm_level"], "active": c["active_sclk_mhz"]} for c in before_cards],
        }
        if low:
            msg = f"GPU clocks unstable after warm-up (<2000 MHz: {', '.join(low)})"
            if strict_clocks:
                return {"ok": False, "error": msg, "warnings": warnings, "clock": clock_info}
            warnings.append(msg)
        # Smoke nonce request.
        n = lc.nonce()
        smoke = lc.chat(
            cfg, [{"role": "user", "content": f"Reply with exactly: TUNE-{n}"}],
            max_tokens=128, temperature=0.2, timeout=180,
        )
        if smoke["status"] != 200 or f"TUNE-{n}" not in lc.message_content(smoke.get("data")):
            return {"ok": False, "error": "smoke nonce request failed", "warnings": warnings, "clock": clock_info}
        return {"ok": True, "error": "", "warnings": warnings, "clock": clock_info,
                "vmlck_kb": vmlck, "memory_gib": mem_now}

    # ---- benchmark workload ------------------------------------------------

    def bench(
        self, cfg: Any, rounds: int = 3, canary_only: bool = False, clock: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.bench_calls += 1
        rounds = max(1, int(rounds))
        gates: dict[str, bool] = {}
        t_start = time.monotonic()
        mem_samples: list[float] = []
        cur, _, _ = lc.pod_memory_gib(cfg)
        if cur is not None:
            mem_samples.append(cur)

        if canary_only:
            canary = _run_canary(cfg)
            gates["canary_10_of_10"] = canary["passed"] == 10
            gates["health"] = lc.health_ok(cfg)
            gates["restarts"] = lc.llm_restarts(cfg) == 0
            cur_end, _, _ = lc.pod_memory_gib(cfg)
            if cur_end is not None:
                mem_samples.append(cur_end)
            metrics = {
                "canary_passed": canary["passed"],
                "canary_total": canary["total"],
                "canary_latency_s": canary["median_latency_s"],
                "canary_latency_total_s": canary["total_latency_s"],
                "memory_peak_gib": max(mem_samples) if mem_samples else None,
                "metric_source": "wall_clock",
            }
            if canary["failed"]:
                metrics["canary_failures"] = canary["failed"]
            return {
                "metrics": metrics, "gates": gates,
                "accepted": all(gates.values()),
                "notes": f"canary {canary['passed']}/{canary['total']} in {canary['total_latency_s']:.1f}s",
            }

        http_errors: list[str] = []
        nonce_ok = True
        metric_source = "server_timings"
        timings_seen = False

        def _timed(messages: list[dict[str, Any]], **kwargs: Any) -> tuple[dict[str, Any], float]:
            t0 = time.monotonic()
            res = lc.chat(cfg, messages, timeout=kwargs.pop("timeout", 240), **kwargs)
            wall = time.monotonic() - t0
            if res["status"] != 200:
                http_errors.append(f"status={res['status']} {res['error'][:80]}")
            return res, wall

        def _decode_tps(res: dict[str, Any], wall: float) -> float:
            nonlocal timings_seen
            tim = lc.response_timings(res.get("data"))
            if tim:
                timings_seen = True
                for key in ("predicted_per_second",):
                    val = tim.get(key)
                    if isinstance(val, (int, float)) and val > 0:
                        return float(val)
                pn = tim.get("predicted_n")
                pm = tim.get("predicted_ms")
                if isinstance(pn, (int, float)) and isinstance(pm, (int, float)) and pm > 0:
                    return float(pn) / (float(pm) / 1000.0)
            tokens = lc.completion_tokens(res.get("data"))
            return float(tokens) / wall if wall > 0 else 0.0

        # 1) Solo decode x rounds (~512 token prompt, 256 max tokens)
        solo_vals: list[float] = []
        filler512 = "The quick brown fox jumps over the lazy dog. " * 45
        for _ in range(rounds):
            tok = f"SOLO-{lc.nonce()}"
            messages = [{"role": "user", "content": filler512 + f"\nReply with exactly: {tok}"}]
            res, wall = _timed(messages, max_tokens=256, temperature=0.2)
            if res["status"] == 200:
                tps = _decode_tps(res, wall)
                if tps > 0:
                    solo_vals.append(tps)
                if tok not in lc.message_content(res.get("data")):
                    nonce_ok = False
        decode_solo = statistics.median(solo_vals) if solo_vals else None

        # 2) 4-stream (BOTS-stream) concurrent decode x rounds
        agg_vals: list[float] = []
        per_stream_vals: list[float] = []
        for _ in range(rounds):
            base_tok = lc.nonce()
            tokens = [f"SLOT-{base_tok}-{i}" for i in range(cfg.BOTS)]

            def _stream_chat(i: int) -> tuple[int, str]:
                res = lc.chat(
                    cfg,
                    [{"role": "user", "content": f"Reply with exactly: {tokens[i]}"}],
                    max_tokens=256, temperature=0.2, timeout=240,
                )
                if res["status"] != 200:
                    return 0, f"status={res['status']}"
                return lc.completion_tokens(res.get("data")) or 1, lc.message_content(res.get("data"))

            t0 = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.BOTS) as pool:
                results = list(pool.map(_stream_chat, range(cfg.BOTS)))
            makespan = time.monotonic() - t0
            total_tokens = 0
            for i, (tokens_n, content) in enumerate(results):
                if tokens_n == 0:
                    http_errors.append(f"stream {i}: {content[:60]}")
                    continue
                total_tokens += tokens_n
                if tokens[i] not in content or any(
                    tokens[j] in content for j in range(cfg.BOTS) if j != i
                ):
                    nonce_ok = False
            if makespan > 0 and total_tokens > 0:
                agg = total_tokens / makespan
                agg_vals.append(agg)
                per_stream_vals.append(agg / cfg.BOTS)
            else:
                http_errors.append("concurrent round produced no tokens")
        decode_4stream = statistics.median(agg_vals) if agg_vals else None
        decode_per_stream = statistics.median(per_stream_vals) if per_stream_vals else None

        # 3) Prefill x rounds (~16K token prompt, max 16 tokens)
        prefill_vals: list[float] = []
        filler16k = "The quick brown fox jumps over the lazy dog. " * 1400
        for _ in range(rounds):
            messages = [{"role": "user", "content": filler16k + f"\nReply with exactly: PF-{lc.nonce()}"}]
            t0 = time.monotonic()
            res = lc.chat(cfg, messages, max_tokens=16, temperature=0.0, timeout=300)
            wall = time.monotonic() - t0
            if res["status"] != 200:
                http_errors.append(f"prefill status={res['status']}")
                continue
            tim = lc.response_timings(res.get("data"))
            if tim:
                timings_seen = True
                pps = tim.get("prompt_per_second")
                if isinstance(pps, (int, float)) and pps > 0:
                    prefill_vals.append(float(pps))
                    continue
                pn, pm = tim.get("prompt_n"), tim.get("prompt_ms")
                if isinstance(pn, (int, float)) and isinstance(pm, (int, float)) and pm > 0:
                    prefill_vals.append(float(pn) / (float(pm) / 1000.0))
                    continue
            est_tokens = len((filler16k + " PF").split()) * 1.3
            prefill_vals.append(est_tokens / wall if wall > 0 else 0.0)
        prefill_tps = statistics.median(prefill_vals) if prefill_vals else None

        # 4) Mixed streaming: 2 long prefills + 2 short chats -> TTFT p95
        ttfts: list[float] = []
        filler8k = "The quick brown fox jumps over the lazy dog. " * 700
        mix_msgs = [
            [{"role": "user", "content": filler8k + "\nReply with exactly: MIXA"}],
            [{"role": "user", "content": filler8k + "\nReply with exactly: MIXB"}],
            [{"role": "user", "content": f"Reply with exactly: MIX-{lc.nonce()}"}],
            [{"role": "user", "content": f"Reply with exactly: MIX-{lc.nonce()}"}],
        ]

        def _mix(args: tuple[int, int]) -> dict[str, Any]:
            idx, max_tok = args
            return lc.chat_stream(cfg, mix_msgs[idx], max_tokens=max_tok, temperature=0.2, timeout=240)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            mix_results = list(pool.map(_mix, [(0, 16), (1, 16), (2, 64), (3, 64)]))
        streaming_ok = True
        for idx, sr in enumerate(mix_results):
            if sr["status"] != 200 or sr["first_token_s"] is None:
                streaming_ok = False
                http_errors.append(f"mixed stream {idx}: status={sr['status']} err={sr['error'][:60]}")
            else:
                ttfts.append(float(sr["first_token_s"]))
        if ttfts:
            ordered = sorted(ttfts)
            p95_idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
            ttft_p95 = ordered[p95_idx]
        else:
            ttft_p95 = None

        # 5) Prefix reuse x2: identical ~8K prompt twice sequentially
        cache_prompt = filler8k + f"\nReply with exactly: CACHE-{lc.nonce()}"

        def _prompt_time() -> tuple[float, bool]:
            nonlocal timings_seen
            t0 = time.monotonic()
            res = lc.chat(
                cfg, [{"role": "user", "content": cache_prompt}],
                max_tokens=16, temperature=0.0, timeout=240,
            )
            wall = time.monotonic() - t0
            if res["status"] != 200:
                http_errors.append(f"cache probe status={res['status']}")
                return wall, False
            tim = lc.response_timings(res.get("data"))
            if tim and isinstance(tim.get("prompt_ms"), (int, float)) and tim["prompt_ms"] > 0:
                timings_seen = True
                return float(tim["prompt_ms"]) / 1000.0, True
            return wall, False

        t_first, s1 = _prompt_time()
        t_second, s2 = _prompt_time()
        reuse_ratio = (t_second / t_first) if t_first > 0 else None
        if not (s1 and s2):
            metric_source = "wall_clock"

        # 6) Vision gate (green background / white rectangle)
        png = lc.test_png("green-white", cfg.BROWSER_WIDTH, cfg.BROWSER_HEIGHT)
        t0 = time.monotonic()
        res_v = lc.chat(
            cfg,
            lc.vision_messages("What color is the background outside the white rectangle? One word.", png),
            max_tokens=512, temperature=0.2, timeout=240,
        )
        vision_latency = time.monotonic() - t0
        vision_ok = res_v["status"] == 200 and "green" in lc.message_content(res_v.get("data")).lower()
        if res_v["status"] != 200:
            http_errors.append(f"vision status={res_v['status']}")

        # 7) Tool-call gate
        res_tool = lc.chat(
            cfg,
            [{"role": "user", "content": "Call get_weather for Paris. Do not answer in text."}],
            max_tokens=1024, temperature=0.2, tools=[lc.WEATHER_TOOL], tool_choice="auto",
            timeout=240,
        )
        tool_ok = False
        if res_tool["status"] == 200:
            calls = lc.message_tool_calls(res_tool.get("data"))
            if calls:
                fn = calls[0].get("function", {}) if isinstance(calls[0], dict) else {}
                try:
                    args = json.loads(fn.get("arguments")) if isinstance(fn.get("arguments"), str) else fn.get("arguments")
                    tool_ok = fn.get("name") == "get_weather" and "paris" in str((args or {}).get("city", "")).lower()
                except (json.JSONDecodeError, TypeError):
                    tool_ok = False
        else:
            http_errors.append(f"tool status={res_tool['status']}")

        cur_end, _, _ = lc.pod_memory_gib(cfg)
        if cur_end is not None:
            mem_samples.append(cur_end)
        slots_ok, slots_payload = lc.slots_data(cfg)
        health = lc.health_ok(cfg, timeout=5.0)
        restarts_ok = lc.llm_restarts(cfg) == 0
        memory_peak = max(mem_samples) if mem_samples else None
        gates = {
            "health": health,
            "slots": bool(slots_ok and isinstance(slots_payload, list) and len(slots_payload) == cfg.BOTS),
            "nonces": nonce_ok,
            "http_errors": len(http_errors) == 0,
            "vision": vision_ok,
            "tool_call": tool_ok,
            "streaming": streaming_ok,
            "memory": memory_peak is not None and memory_peak < guardrails.MAX_POD_MEMORY_GIB,
            "restarts": restarts_ok,
        }
        if not timings_seen:
            metric_source = "wall_clock"
        metrics: dict[str, Any] = {
            "decode_solo_tps_median": round(decode_solo, 3) if decode_solo is not None else None,
            "decode_4stream_aggregate_tps_median": round(decode_4stream, 3) if decode_4stream is not None else None,
            "decode_4stream_per_stream_tps_median": round(decode_per_stream, 3) if decode_per_stream is not None else None,
            "prefill_tps_median": round(prefill_tps, 2) if prefill_tps is not None else None,
            "ttft_p95_s": round(ttft_p95, 3) if ttft_p95 is not None else None,
            "prefix_reuse_ratio": round(reuse_ratio, 4) if reuse_ratio is not None else None,
            "vision_latency_s": round(vision_latency, 3),
            "memory_peak_gib": round(memory_peak, 3) if memory_peak is not None else None,
            "metric_source": metric_source,
        }
        if clock:
            metrics["gpu_sclk_mhz"] = clock.get("gpu_sclk_mhz")
            metrics["dpm_level"] = clock.get("dpm_level")
        if http_errors:
            metrics["http_errors"] = http_errors[:8]
        notes = f"{rounds} rounds; {time.monotonic() - t_start:.1f}s benchmark"
        return {
            "metrics": metrics, "gates": gates,
            "accepted": all(gates.values()), "notes": notes,
        }


def _run_canary(cfg: Any) -> dict[str, Any]:
    """10-check behavior canary; returns passed/total/latencies/failures."""
    results: list[tuple[str, bool, float]] = []

    def timed(name: str, fn: Callable[[], bool]) -> None:
        t0 = time.monotonic()
        try:
            ok = bool(fn())
        except Exception:  # noqa: BLE001
            ok = False
        results.append((name, ok, time.monotonic() - t0))

    def tool_call(name: str, tool: dict[str, Any], prompt: str, check: Callable[[dict[str, Any]], bool]) -> bool:
        res = lc.chat(
            cfg, [{"role": "user", "content": prompt}],
            max_tokens=1024, temperature=0.2, tools=[tool], tool_choice="auto", timeout=240,
        )
        if res["status"] != 200:
            return False
        calls = lc.message_tool_calls(res.get("data"))
        if not calls:
            return False
        fn = calls[0].get("function", {})
        try:
            args = json.loads(fn.get("arguments")) if isinstance(fn.get("arguments"), str) else fn.get("arguments")
        except (json.JSONDecodeError, TypeError):
            return False
        return fn.get("name") == tool["function"]["name"] and isinstance(args, dict) and check(args)

    timed("tool_weather", lambda: tool_call(
        "weather", lc.WEATHER_TOOL, "Call get_weather for Paris. Do not answer in text.",
        lambda a: "paris" in str(a.get("city", "")).lower(),
    ))
    timed("tool_issue", lambda: tool_call(
        "issue", lc.CREATE_ISSUE_TOOL,
        "Call create_issue with title 'Swap fails' and body 'Slippage error on testnet'. Do not answer in text.",
        lambda a: "swap" in str(a.get("title", "")).lower() and bool(str(a.get("body", "")).strip()),
    ))
    timed("tool_balance", lambda: tool_call(
        "balance", lc.GET_BALANCE_TOOL,
        "Call get_balance for address 0x1111111111111111111111111111111111111111. Do not answer in text.",
        lambda a: "0x1111111111111111111111111111111111111111" in str(a.get("address", "")).lower(),
    ))

    def nonce_check() -> bool:
        tok = f"CAN-{lc.nonce()}"
        res = lc.chat(cfg, [{"role": "user", "content": f"Reply with exactly: {tok}"}],
                      max_tokens=128, temperature=0.2, timeout=180)
        return res["status"] == 200 and tok in lc.message_content(res.get("data"))

    timed("nonce_1", nonce_check)
    timed("nonce_2", nonce_check)

    def json_only() -> bool:
        res = lc.chat(
            cfg,
            [{"role": "user", "content": "Return only a JSON object with key ok set to boolean true."}],
            max_tokens=128, temperature=0.0, timeout=180,
        )
        if res["status"] != 200:
            return False
        text = lc.message_content(res.get("data")).strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
        try:
            return json.loads(text) == {"ok": True}
        except json.JSONDecodeError:
            return False

    timed("json_only", json_only)

    def vision_left() -> bool:
        res = lc.chat(
            cfg,
            lc.vision_messages("Which half is red, left or right? Reply with one word.", lc.test_png("split-red-blue", 64, 64)),
            max_tokens=512, temperature=0.2, timeout=180,
        )
        c = lc.message_content(res.get("data")).lower()
        return res["status"] == 200 and "left" in c and "right" not in c

    def vision_green() -> bool:
        res = lc.chat(
            cfg,
            lc.vision_messages(
                "What color is the background outside the white rectangle? One word.",
                lc.test_png("green-white", cfg.BROWSER_WIDTH, cfg.BROWSER_HEIGHT),
            ),
            max_tokens=512, temperature=0.2, timeout=180,
        )
        return res["status"] == 200 and "green" in lc.message_content(res.get("data")).lower()

    timed("vision_red_left", vision_left)
    timed("vision_green", vision_green)

    def loop_check() -> bool:
        res = lc.chat(
            cfg,
            [{"role": "user", "content": "Explain in two short sentences how a browser automation agent verifies a button click."}],
            max_tokens=128, temperature=0.2, timeout=180,
        )
        if res["status"] != 200:
            return False
        content = lc.message_content(res.get("data")).strip()
        reasoning = lc.message_reasoning(res.get("data"))
        if not content:
            return False
        words = (content + " " + reasoning).split()
        if len(words) >= 8:
            counts = Counter(tuple(words[i:i + 8]) for i in range(len(words) - 7))
            if counts and max(counts.values()) >= 3:
                return False
        return True

    timed("loop_termination", loop_check)

    def deterministic() -> bool:
        res = lc.chat(
            cfg,
            [{"role": "user", "content": "What is the third word of: alpha beta gamma delta? Reply with only that word."}],
            max_tokens=64, temperature=0.0, timeout=180,
        )
        content = lc.message_content(res.get("data")).lower()
        return res["status"] == 200 and "gamma" in content

    timed("deterministic", deterministic)

    passed = sum(1 for _, ok, _ in results if ok)
    latencies = [lat for _, _, lat in results]
    failed = [name for name, ok, _ in results if not ok]
    return {
        "passed": passed,
        "total": len(results),
        "median_latency_s": round(statistics.median(latencies), 3) if latencies else None,
        "total_latency_s": round(sum(latencies), 2),
        "failed": failed,
    }


# ---------------------------------------------------------------------------
# Selection from recorded runs (shared by live selection and --resume)
# ---------------------------------------------------------------------------


def _rec_tunables(rec: dict[str, Any]) -> dict[str, int]:
    tun = rec.get("tunables") or {}
    return {key: int(tun[key]) for key in TUNABLE_ORDER if key in tun}


def _rec_tps(rec: dict[str, Any] | None) -> float | None:
    if not rec:
        return None
    metrics = rec.get("metrics") or {}
    val = metrics.get("decode_4stream_aggregate_tps_median")
    return float(val) if isinstance(val, (int, float)) else None


def _find_accepted(
    records: list[dict[str, Any]], tunables: dict[str, int]
) -> dict[str, Any] | None:
    for rec in reversed(records):
        if _rec_tunables(rec) == tunables and rec.get("accepted") and _rec_tps(rec) is not None:
            return rec
    return None


def select_winner_from_records(
    records: list[dict[str, Any]],
    baseline_tunables: dict[str, int] | None = None,
    behavior_enabled: bool | None = None,
) -> dict[str, int]:
    """Recompute the winning tunables from recorded candidate results.

    Works on partial record sets too (used after each live stage and by
    --resume); missing stages keep the baseline value.
    """
    base = None
    if baseline_tunables:
        base = {k: int(baseline_tunables[k]) for k in TUNABLE_ORDER}
    else:
        for rec in reversed(records):
            if isinstance(rec.get("baseline_tunables"), dict):
                base = {k: int(rec["baseline_tunables"][k]) for k in TUNABLE_ORDER}
                break
    if base is None:
        for rec in records:
            if rec.get("stage") == "baseline":
                base = _rec_tunables(rec)
                break
    if base is None:
        base = dict(DEFAULT_BASELINE)

    if behavior_enabled is None:
        flagged = [rec.get("behavior_enabled") for rec in records if "behavior_enabled" in rec]
        if flagged:
            behavior_enabled = bool(flagged[-1])
        else:
            behavior_enabled = any(rec.get("stage") == "canary" for rec in records)

    baseline_rec = None
    for rec in reversed(records):
        if rec.get("stage") == "baseline" and _rec_tunables(rec) == base:
            baseline_rec = rec
            break
    if baseline_rec is None:
        baseline_rec = _find_accepted(records, base)
    base_tps = _rec_tps(baseline_rec) if baseline_rec and baseline_rec.get("accepted") else None
    if base_tps is None:
        return dict(base)

    # Stage THREADS
    threads_alts = []
    for rec in records:
        if rec.get("stage") != "threads":
            continue
        tun = _rec_tunables(rec)
        if (tun.get("THREADS_HTTP") == base["THREADS_HTTP"]
                and tun.get("CACHE_RAM_MB") == base["CACHE_RAM_MB"]
                and tun.get("REASONING_BUDGET") == base["REASONING_BUDGET"]
                and tun.get("THREADS") != base["THREADS"]):
            threads_alts.append({
                "value": tun["THREADS"], "tps": _rec_tps(rec), "accepted": bool(rec.get("accepted")),
            })
    t_best = select_perf_value(base["THREADS"], base_tps, threads_alts)

    # Stage THREADS_HTTP
    http_base_tun = {**base, "THREADS": t_best}
    http_base_rec = _find_accepted(records, http_base_tun)
    h_best = base["THREADS_HTTP"]
    if http_base_rec is not None:
        http_base_tps = _rec_tps(http_base_rec)
        http_alts = []
        for rec in records:
            if rec.get("stage") != "http":
                continue
            tun = _rec_tunables(rec)
            if (tun.get("THREADS") == t_best
                    and tun.get("CACHE_RAM_MB") == base["CACHE_RAM_MB"]
                    and tun.get("REASONING_BUDGET") == base["REASONING_BUDGET"]
                    and tun.get("THREADS_HTTP") != base["THREADS_HTTP"]):
                http_alts.append({
                    "value": tun["THREADS_HTTP"], "tps": _rec_tps(rec), "accepted": bool(rec.get("accepted")),
                })
        h_best = select_perf_value(base["THREADS_HTTP"], http_base_tps, http_alts)

    # Stage CACHE_RAM_MB
    cache_base_tun = {**base, "THREADS": t_best, "THREADS_HTTP": h_best}
    cache_base_rec = _find_accepted(records, cache_base_tun)
    c_best = base["CACHE_RAM_MB"]
    if cache_base_rec is not None:
        by_cache: dict[int, dict[str, Any]] = {}

        def _cache_result(rec: dict[str, Any]) -> dict[str, Any] | None:
            tun = _rec_tunables(rec)
            metrics = rec.get("metrics") or {}
            ratio = metrics.get("prefix_reuse_ratio")
            return {
                "cache_ram_mb": tun["CACHE_RAM_MB"],
                "tps": _rec_tps(rec),
                "accepted": bool(rec.get("accepted")),
                "prefix_reuse_ratio": ratio if isinstance(ratio, (int, float)) else None,
            }

        base_res = _cache_result(cache_base_rec)
        if base_res:
            by_cache[base_res["cache_ram_mb"]] = base_res
        for rec in records:
            if rec.get("stage") != "cache":
                continue
            tun = _rec_tunables(rec)
            if (tun.get("THREADS") == t_best
                    and tun.get("THREADS_HTTP") == h_best
                    and tun.get("REASONING_BUDGET") == base["REASONING_BUDGET"]):
                res = _cache_result(rec)
                if res:
                    by_cache[res["cache_ram_mb"]] = res
        c_best = select_cache_ram(list(by_cache.values()), baseline=base["CACHE_RAM_MB"])

    # Stage REASONING_BUDGET (canary-gated)
    b_best = base["REASONING_BUDGET"]
    if behavior_enabled:
        canary_by_budget: dict[int, dict[str, Any]] = {}
        for rec in records:
            if rec.get("stage") != "canary":
                continue
            tun = _rec_tunables(rec)
            if (tun.get("THREADS") == t_best
                    and tun.get("THREADS_HTTP") == h_best
                    and tun.get("CACHE_RAM_MB") == c_best):
                metrics = rec.get("metrics") or {}
                canary_by_budget[tun["REASONING_BUDGET"]] = {
                    "canary_passed": int(metrics.get("canary_passed", 0) or 0),
                    "canary_latency_s": metrics.get("canary_latency_s"),
                    "accepted": bool(rec.get("accepted")),
                }
        b_best = select_reasoning_budget(canary_by_budget, baseline=8192)
    return tunables_dict(t_best, h_best, c_best, b_best)


# ---------------------------------------------------------------------------
# Tuner
# ---------------------------------------------------------------------------


class Tuner:
    def __init__(
        self,
        root: Path,
        ops: Any,
        cfg_loader: Callable[[], Any] | None = None,
    ) -> None:
        self.root = Path(root)
        self.ops = ops
        self.cfg_loader = cfg_loader or (lambda: load_config(self.root, require_host=True))
        self.run_id = ""
        self.clock: dict[str, Any] = {}

    @staticmethod
    def tunables_of(cfg: Any) -> dict[str, int]:
        return {key: int(getattr(cfg, key)) for key in TUNABLE_ORDER}

    def _validate_current(self) -> tuple[Any, str]:
        try:
            cfg = self.cfg_loader()
        except Exception as exc:  # noqa: BLE001
            return None, f"config load failed: {exc}"
        problems = guardrails.validate_args(guardrails.build_args(cfg), cfg)
        if problems:
            return None, f"guardrail validation failed: {problems}"
        try:
            mprobs = manifests.validate_resources(manifests.build(cfg), cfg)
        except Exception as exc:  # noqa: BLE001
            return None, f"manifest build failed: {exc}"
        if mprobs:
            return None, f"manifest guardrail validation failed: {mprobs}"
        return cfg, ""

    def _apply_current_env(self, smoke: bool = False) -> ApplyResult:
        cfg, err = self._validate_current()
        if cfg is None:
            return ApplyResult(False, err)
        try:
            roll = self.ops.apply_and_rollout(cfg)
        except Exception as exc:  # noqa: BLE001
            return ApplyResult(False, f"apply failed: {exc}", cfg=cfg)
        if not roll.get("ok"):
            return ApplyResult(
                False, str(roll.get("error") or "apply/rollout failed"),
                float(roll.get("restart_seconds") or 0.0), cfg, roll,
            )
        if smoke:
            try:
                ok, detail = self.ops.verify_smoke(cfg)
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, str(exc)
            if not ok:
                return ApplyResult(
                    False, f"smoke verify failed: {detail}",
                    float(roll.get("restart_seconds") or 0.0), cfg, roll,
                )
        return ApplyResult(
            True, "", float(roll.get("restart_seconds") or 0.0), cfg, roll
        )

    def apply_values(self, values: dict[str, int]) -> ApplyResult:
        write_tuned_env(self.root, values)
        return self._apply_current_env(smoke=False)

    def apply_final(self, values: dict[str, int]) -> ApplyResult:
        if values == defaults_tunables(self.root):
            remove_tuned_env(self.root)
        else:
            write_tuned_env(self.root, values)
        return self._apply_current_env(smoke=True)

    def restore_to(self, values: dict[str, int] | None) -> ApplyResult:
        if values is None:
            remove_tuned_env(self.root)
        else:
            write_tuned_env(self.root, values)
        return self._apply_current_env(smoke=True)

    def restore(self) -> ApplyResult:
        remove_tuned_env(self.root)
        return self._apply_current_env(smoke=True)

    def _record_failure(self, values: dict[str, int], stage: str, baseline: dict[str, int],
                        behavior_enabled: bool, error: str, started_at: str) -> None:
        append_record(self.root, {
            "candidate_id": candidate_id(values),
            "run_id": self.run_id,
            "stage": stage,
            "tunables": dict(values),
            "baseline_tunables": dict(baseline),
            "behavior_enabled": behavior_enabled,
            "started_at": started_at,
            "finished_at": _now_iso(),
            "restart_seconds": 0.0,
            "metrics": {},
            "gates": {"apply": False},
            "accepted": False,
            "notes": error,
        })

    def _measure(
        self,
        values: dict[str, int],
        stage: str,
        baseline: dict[str, int],
        behavior_enabled: bool,
        rounds: int,
        canary_only: bool,
        records: list[dict[str, Any]],
    ) -> dict[str, Any]:
        started = _now_iso()
        res = self.apply_values(values)
        if not res.ok:
            self._record_failure(values, stage, baseline, behavior_enabled, res.error, started)
            raise RuntimeError(f"candidate {candidate_id(values)} apply failed: {res.error}")
        try:
            bench = self.ops.bench(
                res.cfg, rounds=1 if canary_only else rounds, canary_only=canary_only,
                clock=self.clock,
            )
        except Exception as exc:  # noqa: BLE001
            self._record_failure(values, stage, baseline, behavior_enabled, f"bench failed: {exc}", started)
            raise
        metrics = dict(bench.get("metrics") or {})
        gates = dict(bench.get("gates") or {})
        checks = res.checks or {}
        if checks.get("vmlck_kb") is not None:
            metrics.setdefault("vmlck_kb", checks["vmlck_kb"])
        if checks.get("memory_gib") is not None:
            prev = metrics.get("memory_peak_gib")
            metrics["memory_peak_gib"] = max(
                float(prev) if isinstance(prev, (int, float)) else 0.0,
                float(checks["memory_gib"]),
            )
        if self.clock:
            metrics.setdefault("gpu_sclk_mhz", self.clock.get("gpu_sclk_mhz"))
            metrics.setdefault("dpm_level", self.clock.get("dpm_level"))
        # Merge apply-stage gates (vmlck/memory if present) without weakening bench gates.
        for gate in ("health", "slots", "vmlck", "memory", "restarts"):
            if gate in (checks.get("gates") or {}):
                gates.setdefault(gate, checks["gates"][gate])
        accepted = bool(gates) and all(bool(v) for v in gates.values())
        record = {
            "candidate_id": candidate_id(values),
            "run_id": self.run_id,
            "stage": stage,
            "tunables": dict(values),
            "baseline_tunables": dict(baseline),
            "behavior_enabled": behavior_enabled,
            "started_at": started,
            "finished_at": _now_iso(),
            "restart_seconds": round(float(res.restart_seconds), 2),
            "metrics": metrics,
            "gates": gates,
            "accepted": accepted,
            "notes": bench.get("notes", ""),
        }
        append_record(self.root, record)
        records.append(record)
        tps = metrics.get("decode_4stream_aggregate_tps_median")
        extra = ""
        if "canary_passed" in metrics:
            extra = f" canary={metrics['canary_passed']}/{metrics.get('canary_total', 10)}"
        print(
            f"tune {stage}: {record['candidate_id']} accepted={accepted} "
            f"4stream={tps if tps is not None else '-'} tok/s{extra} "
            f"restart={record['restart_seconds']}s",
            flush=True,
        )
        return record

    def run(
        self,
        *,
        fast: bool = False,
        skip_behavior: bool = False,
        strict_clocks: bool = False,
        rounds: int = 3,
    ) -> int:
        last_good = read_existing_tuned(self.root)
        try:
            cfg0 = self.cfg_loader()
        except Exception as exc:  # noqa: BLE001
            print(f"tune run: config error: {exc}", file=sys.stderr)
            return 1
        baseline = self.tunables_of(cfg0)
        problems = guardrails.validate_args(guardrails.build_args(cfg0), cfg0)
        if problems:
            print(f"tune run: guardrail validation failed: {problems}", file=sys.stderr)
            return 1
        behavior_enabled = not (fast or skip_behavior)
        print(
            f"tune run: baseline {candidate_id(baseline)} behavior="
            f"{'canary' if behavior_enabled else 'disabled'} rounds={rounds}"
        )
        pre = self.ops.preconditions(cfg0, strict_clocks=strict_clocks, rounds=rounds)
        if not pre.get("ok"):
            print(f"tune run: precondition failed: {pre.get('error')}", file=sys.stderr)
            return 1
        for warning in pre.get("warnings", []):
            print(f"WARN tune: {warning}")
        self.clock = pre.get("clock") or {}
        self.run_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{os.getpid()}"
        records: list[dict[str, Any]] = []

        def restore_last_good() -> bool:
            res = self.restore_to(last_good)
            if res.ok:
                print("tune run: restored last-good configuration and smoke-verified")
                return True
            print(f"tune run: failed to restore last-good configuration: {res.error}", file=sys.stderr)
            return False

        try:
            base_rec = self._measure(baseline, "baseline", baseline, behavior_enabled, rounds, False, records)
            if not base_rec["accepted"]:
                raise RuntimeError(
                    "baseline failed gates: " + ", ".join(k for k, v in base_rec["gates"].items() if not v)
                )
            t_best = select_winner_from_records(records, baseline, behavior_enabled)["THREADS"]
            for t in THREADS_ORDER:
                if t == baseline["THREADS"]:
                    continue
                self._measure({**baseline, "THREADS": t}, "threads", baseline,
                              behavior_enabled, rounds, False, records)
            t_best = select_winner_from_records(records, baseline, behavior_enabled)["THREADS"]
            if not fast:
                for h in HTTP_ORDER:
                    if h == baseline["THREADS_HTTP"]:
                        continue
                    self._measure(
                        {**baseline, "THREADS": t_best, "THREADS_HTTP": h},
                        "http", baseline, behavior_enabled, rounds, False, records,
                    )
                h_best = select_winner_from_records(records, baseline, behavior_enabled)["THREADS_HTTP"]
                for c in CACHE_ORDER:
                    if c == baseline["CACHE_RAM_MB"]:
                        continue
                    self._measure(
                        {**baseline, "THREADS": t_best, "THREADS_HTTP": h_best,
                         "CACHE_RAM_MB": c},
                        "cache", baseline, behavior_enabled, rounds, False, records,
                    )
                c_best = select_winner_from_records(records, baseline, behavior_enabled)["CACHE_RAM_MB"]
                if behavior_enabled:
                    for b in BUDGET_ORDER:
                        self._measure(
                            {"THREADS": t_best, "THREADS_HTTP": h_best,
                             "CACHE_RAM_MB": c_best, "REASONING_BUDGET": b},
                            "canary", baseline, behavior_enabled, rounds, True, records,
                        )
            winner = select_winner_from_records(records, baseline, behavior_enabled)
            print(f"tune run: selected winner {candidate_id(winner)}")
            final = self.apply_final(winner)
            if not final.ok:
                raise RuntimeError(f"winner apply/smoke failed: {final.error}")
            _write_artifacts(self.root, records, winner, baseline, self.run_id, resumed=False)
            print(
                f"tune run: COMPLETE winner={candidate_id(winner)} "
                f"tuned.env={'removed (baseline defaults)' if winner == defaults_tunables(self.root) else str(tuned_env_path(self.root))}"
            )
            return 0
        except KeyboardInterrupt:
            print("tune run: interrupted; restoring last-good configuration", file=sys.stderr)
            restore_last_good()
            return 130
        except Exception as exc:  # noqa: BLE001
            print(f"tune run: error: {exc}", file=sys.stderr)
            restore_last_good()
            return 1

    def resume(self, *, fast: bool = False, skip_behavior: bool = False) -> int:
        all_records = read_records(self.root)
        if not all_records:
            print("tune resume: no recorded runs in .state/tune/runs.jsonl", file=sys.stderr)
            return 1
        run_id = all_records[-1].get("run_id")
        records = [rec for rec in all_records if rec.get("run_id") == run_id]
        baseline = None
        for rec in reversed(records):
            if isinstance(rec.get("baseline_tunables"), dict):
                baseline = {k: int(rec["baseline_tunables"][k]) for k in TUNABLE_ORDER}
                break
        if baseline is None:
            print("tune resume: recorded run has no baseline tunables", file=sys.stderr)
            return 1
        behavior_enabled = None
        for rec in reversed(records):
            if "behavior_enabled" in rec:
                behavior_enabled = bool(rec["behavior_enabled"])
                break
        if behavior_enabled is None:
            behavior_enabled = any(rec.get("stage") == "canary" for rec in records)
        if fast or skip_behavior:
            behavior_enabled = False
        winner = select_winner_from_records(records, baseline, behavior_enabled)
        print(f"tune resume: run_id={run_id} recomputed winner={candidate_id(winner)} (no benchmarking)")
        previous = read_existing_tuned(self.root)
        final = self.apply_final(winner)
        if not final.ok:
            print(f"tune resume: apply/smoke failed: {final.error}", file=sys.stderr)
            restore = self.restore_to(previous)
            if not restore.ok:
                print(f"tune resume: restore also failed: {restore.error}", file=sys.stderr)
            return 1
        _write_artifacts(self.root, records, winner, baseline, run_id, resumed=True)
        print(f"tune resume: verified winner {candidate_id(winner)}")
        return 0


# ---------------------------------------------------------------------------
# Reports / artifacts
# ---------------------------------------------------------------------------


def _git_commit(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except OSError:
        return ""


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def _write_artifacts(
    root: Path,
    records: list[dict[str, Any]],
    winner: dict[str, int],
    baseline: dict[str, int],
    run_id: str,
    resumed: bool,
) -> None:
    out_dir = tune_dir(root)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Find perf record for winner and baseline for comparison.
    winner_perf = None
    for rec in reversed(records):
        if rec.get("accepted") and _rec_tps(rec) is not None:
            tun = _rec_tunables(rec)
            if (tun["THREADS"] == winner["THREADS"]
                    and tun["THREADS_HTTP"] == winner["THREADS_HTTP"]
                    and tun["CACHE_RAM_MB"] == winner["CACHE_RAM_MB"]):
                winner_perf = rec
                break
    baseline_perf = None
    for rec in reversed(records):
        if _rec_tunables(rec) == baseline and _rec_tps(rec) is not None:
            baseline_perf = rec
            break
    latest = {
        "timestamp": _now_iso(),
        "run_id": run_id,
        "resumed": resumed,
        "winner": winner,
        "winner_candidate_id": candidate_id(winner),
        "baseline": baseline,
        "baseline_candidate_id": candidate_id(baseline),
        "git_commit": _git_commit(root),
        "candidates_evaluated": len(records),
        "winner_is_defaults": winner == defaults_tunables(root),
        "baseline_metrics": (baseline_perf or {}).get("metrics"),
        "winner_metrics": (winner_perf or {}).get("metrics"),
    }
    (out_dir / "latest.json").write_text(json.dumps(latest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines: list[str] = [
        "# Browser Bots Auto-Tune Report",
        "",
        f"- Run ID: `{run_id}`" + (" (resumed)" if resumed else ""),
        f"- Generated: {latest['timestamp']}",
        f"- Baseline: `{candidate_id(baseline)}`",
        f"- Winner: `{candidate_id(winner)}`",
        f"- Winner is defaults: `{latest['winner_is_defaults']}` "
        f"(`.state/tuned.env` {'absent' if latest['winner_is_defaults'] else 'written'})",
        f"- Git commit: `{latest['git_commit'] or 'n/a'}`",
        "",
        "## Candidates",
        "",
        "| stage | candidate_id | accepted | 4-stream tok/s | solo tok/s | prefill tok/s | TTFT p95 s | reuse ratio | canary | restart s | notes |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for rec in records:
        m = rec.get("metrics") or {}
        canary = (
            f"{m.get('canary_passed')}/{m.get('canary_total', 10)}"
            if "canary_passed" in m else "-"
        )
        failed_gates = [k for k, v in (rec.get("gates") or {}).items() if not v]
        notes = str(rec.get("notes") or "")
        if failed_gates:
            notes = (notes + " " if notes else "") + "failed gates: " + ",".join(failed_gates)
        lines.append(
            "| {stage} | `{cid}` | {acc} | {agg} | {solo} | {prefill} | {ttft} | {reuse} | {canary} | {restart} | {notes} |".format(
                stage=rec.get("stage", "-"),
                cid=rec.get("candidate_id", "-"),
                acc="yes" if rec.get("accepted") else "NO",
                agg=_fmt(m.get("decode_4stream_aggregate_tps_median")),
                solo=_fmt(m.get("decode_solo_tps_median")),
                prefill=_fmt(m.get("prefill_tps_median")),
                ttft=_fmt(m.get("ttft_p95_s")),
                reuse=_fmt(m.get("prefix_reuse_ratio")),
                canary=canary,
                restart=_fmt(rec.get("restart_seconds")),
                notes=notes.replace("|", "/")[:120],
            )
        )
    lines += ["", "## Gate Failures", ""]
    any_fail = False
    for rec in records:
        failed = [k for k, v in (rec.get("gates") or {}).items() if not v]
        if failed:
            any_fail = True
            lines.append(f"- `{rec.get('candidate_id')}` ({rec.get('stage')}): {', '.join(failed)}")
    if not any_fail:
        lines.append("- none")
    lines += ["", "## GPU Clock Notes", ""]
    sample_metric = next(
        (rec.get("metrics") for rec in records if rec.get("metrics")), {}
    )
    lines.append(
        f"- DPM level recorded: `{sample_metric.get('dpm_level', '-')}`; "
        f"active sclk after warm-up (min across cards): `{sample_metric.get('gpu_sclk_mhz', '-')}` MHz"
    )
    lines += [
        "",
        "## Reproduce / Revert",
        "",
        "```bash",
        "./bb tune check",
        "./bb tune dry-run",
        "./bb tune run --resume   # re-apply and smoke-verify this winner without re-benchmarking",
        "./bb tune run            # full re-benchmark",
        "./bb tune restore        # remove .state/tuned.env and restore baseline",
        "```",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI commands: check, dry-run, run, restore
# ---------------------------------------------------------------------------


def tune_check(root: Path) -> int:
    root = Path(root)
    problems: list[str] = []
    try:
        cfg = load_config(root, require_host=False, include_tuned=True)
    except ConfigError as exc:
        print(f"FAIL tune check: config error: {exc}")
        return 1
    if cfg.meta.get("host_fallback"):
        print(f"note: {cfg.meta['note']}")
    tuned_exists = (root / ".state" / "tuned.env").exists()
    args = guardrails.build_args(cfg)
    for p in guardrails.validate_args(args, cfg):
        problems.append(f"guardrail: {p}")
    try:
        resources = manifests.build(cfg)
        for p in manifests.validate_resources(resources, cfg):
            problems.append(f"manifest: {p}")
        text = manifests.render_yaml(resources)
        parsed = list(yaml.safe_load_all(text))
        if len(parsed) != len(resources):
            problems.append(f"YAML round-trip count {len(parsed)} != {len(resources)}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"manifest build error: {exc}")
    if tuned_exists:
        # Loaded via load_config already; verify only tunables present.
        raw = _parse_env_file(root / ".state" / "tuned.env")
        extra = sorted(set(raw) - set(TUNABLE_ORDER))
        if extra:
            problems.append(f"tuned.env has non-tunable keys: {extra}")
    if problems:
        for p in problems:
            print(f"FAIL tune check: {p}")
        return 1
    print(
        f"tune check: OK (tunables={candidate_id(Tuner.tunables_of(cfg))}, "
        f"tuned.env={'present' if tuned_exists else 'absent'}, manifests={len(manifests.build(cfg))} resources)"
    )
    return 0


def tune_dry_run(root: Path, fast: bool = False, skip_behavior: bool = False) -> int:
    root = Path(root)
    try:
        cfg = load_config(root, require_host=False, include_tuned=True)
    except ConfigError as exc:
        print(f"tune dry-run: config error: {exc}", file=sys.stderr)
        return 1
    if cfg.meta.get("host_fallback"):
        print(f"note: {cfg.meta['note']}")
    current = Tuner.tunables_of(cfg)
    entries = _plan_entries(current, fast=fast, skip_behavior=skip_behavior)
    print(f"effective tunables: {candidate_id(current)}")
    print("candidate plan:")
    problems: list[str] = []
    for entry in entries:
        tun = entry["tunables"]
        cid = candidate_id(tun)
        probs = _validate_candidate_args(root, tun)
        if probs:
            problems.append(f"{cid}: {probs}")
        mode = "benchmark in place (no rollout expected)" if not entry["restart"] else "restart + rollout + benchmark"
        print(f"  - {cid} stage={entry['stage']} ({entry['benchmark']}; {mode})")
    restarts = sum(1 for e in entries if e["restart"])
    print(f"estimated restarts: {restarts} candidate rollouts (+1 final apply if winner changes)")
    print(
        "estimated duration: roughly 2-5 min per full candidate + rollout; "
        "~20-40 min total for the default full run"
    )
    print(
        "benchmark/gates: solo decode, "
        f"{cfg.BOTS}-stream concurrent nonce decode, ~16K prefill, mixed TTFT p95, "
        "8K prefix reuse, window-size vision gate, tool-call gate, VmLck/memory/restarts gates"
    )
    if not (fast or skip_behavior):
        print("behavior stage: 10-check canary at winning perf/cache for REASONING_BUDGET 8192 vs 4096")
    if problems:
        for p in problems:
            print(f"FAIL tune dry-run: {p}")
        return 1
    print(f"tune dry-run: OK ({len(entries)} candidates validated by guardrails)")
    return 0


def run_tune(
    cfg: Any,
    root: Path,
    *,
    fast: bool = False,
    skip_behavior: bool = False,
    strict_clocks: bool = False,
    rounds: int = 3,
    resume: bool = False,
) -> int:
    tuner = Tuner(root, LiveOps(root))
    if resume:
        return tuner.resume(fast=fast, skip_behavior=skip_behavior)
    return tuner.run(fast=fast, skip_behavior=skip_behavior,
                     strict_clocks=strict_clocks, rounds=rounds)


def tune_restore(cfg: Any, root: Path) -> int:
    tuner = Tuner(root, LiveOps(root))
    print("tune restore: removing .state/tuned.env, re-rendering, applying and smoke-verifying baseline")
    res = tuner.restore()
    if not res.ok:
        print(f"tune restore: FAILED: {res.error}", file=sys.stderr)
        return 1
    print("tune restore: OK (baseline applied and smoke-verified)")
    return 0
