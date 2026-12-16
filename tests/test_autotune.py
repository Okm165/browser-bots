"""Offline tests for auto-tune selection, env apply/rollback, resume, restore, CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lib import autotune, guardrails
from lib.autotune import (
    Tuner,
    candidate_id,
    select_cache_ram,
    select_perf_value,
    select_reasoning_budget,
    select_winner_from_records,
    tunables_dict,
)
from lib.config import load_config

ROOT = Path(__file__).resolve().parent.parent


def _bench(tps: float = 100.0, ratio: float = 0.5, canary: dict | None = None,
           accepted: bool | None = None, gates: dict | None = None) -> dict:
    if canary is not None:
        g = dict(gates or {"canary_10_of_10": canary.get("passed", 0) == 10, "health": True, "restarts": True})
        return {
            "metrics": {
                "canary_passed": canary.get("passed", 0),
                "canary_total": 10,
                "canary_latency_s": canary.get("latency", 1.0),
                "metric_source": "wall_clock",
            },
            "gates": g,
            "accepted": all(g.values()) if accepted is None else accepted,
            "notes": "fake canary",
        }
    g = dict(gates or {
        "health": True, "slots": True, "nonces": True, "http_errors": True,
        "vision": True, "tool_call": True, "streaming": True, "memory": True, "restarts": True,
    })
    return {
        "metrics": {
            "decode_solo_tps_median": tps,
            "decode_4stream_aggregate_tps_median": tps,
            "decode_4stream_per_stream_tps_median": tps / 4,
            "prefill_tps_median": 4000.0,
            "ttft_p95_s": 0.5,
            "prefix_reuse_ratio": ratio,
            "vision_latency_s": 1.0,
            "memory_peak_gib": 30.0,
            "metric_source": "server_timings",
        },
        "gates": g,
        "accepted": all(g.values()) if accepted is None else accepted,
        "notes": "fake bench",
    }


def _fixture(tmp: Path, tuned: dict[str, int] | None = None) -> Path:
    (tmp / "config").mkdir(parents=True)
    shutil.copy2(ROOT / "config" / "defaults.env", tmp / "config" / "defaults.env")
    shutil.copy2(ROOT / "config" / "host.env.example", tmp / "config" / "host.env")
    if tuned:
        autotune.write_tuned_env(tmp, tuned)
    return tmp


def _rec(stage: str, tun: dict[str, int], *, tps: float | None = 100.0, ratio: float = 0.5,
         accepted: bool = True, baseline: dict[str, int] | None = None,
         behavior: bool = False, canary: dict | None = None, run_id: str = "test-run") -> dict:
    metrics: dict = {}
    if tps is not None:
        metrics = {
            "decode_solo_tps_median": tps,
            "decode_4stream_aggregate_tps_median": tps,
            "decode_4stream_per_stream_tps_median": tps / 4,
            "prefill_tps_median": 4000.0,
            "ttft_p95_s": 0.5,
            "prefix_reuse_ratio": ratio,
            "vision_latency_s": 1.0,
            "memory_peak_gib": 30.0,
            "metric_source": "server_timings",
        }
    if canary is not None:
        metrics.update({
            "canary_passed": canary.get("passed", 0),
            "canary_total": 10,
            "canary_latency_s": canary.get("latency", 1.0),
        })
    return {
        "candidate_id": candidate_id(tun),
        "run_id": run_id,
        "stage": stage,
        "tunables": dict(tun),
        "baseline_tunables": dict(baseline or tunables_dict(16, 8, 4096, 8192)),
        "behavior_enabled": behavior,
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:01Z",
        "restart_seconds": 0.1,
        "metrics": metrics,
        "gates": {"ok": True} if accepted else {"ok": False},
        "accepted": accepted,
        "notes": "",
    }


class FakeOps:
    def __init__(self, script: dict | None = None, fail_if=None, raise_if=None) -> None:
        self.script = script or {}
        self.fail_if = fail_if
        self.raise_if = raise_if
        self.applied: list[dict[str, int]] = []
        self.bench_calls: list[str] = []
        self.smoke_calls: list[dict[str, int]] = []
        self.smoke_ok = True

    def preconditions(self, cfg, strict_clocks: bool = False, rounds: int = 3) -> dict:
        return {"ok": True, "error": "", "warnings": [],
                "clock": {"gpu_sclk_mhz": 2400, "dpm_level": "high"}}

    def apply_and_rollout(self, cfg) -> dict:
        tun = Tuner.tunables_of(cfg)
        self.applied.append(tun)
        if self.fail_if and self.fail_if(tun):
            return {"ok": False, "error": "simulated apply failure"}
        return {
            "ok": True, "error": "", "restart_seconds": 0.2,
            "vmlck_kb": 21000000, "memory_gib": 30.0,
            "gates": {"vmlck": True, "memory": True},
            "checks": {"vmlck_kb": 21000000, "memory_gib": 30.0},
        }

    def verify_smoke(self, cfg) -> tuple[bool, str]:
        tun = Tuner.tunables_of(cfg)
        self.smoke_calls.append(tun)
        return self.smoke_ok, "fake smoke"

    def bench(self, cfg, rounds: int = 3, canary_only: bool = False, clock=None) -> dict:
        tun = Tuner.tunables_of(cfg)
        cid = candidate_id(tun)
        self.bench_calls.append(cid)
        if self.raise_if and self.raise_if(tun):
            raise KeyboardInterrupt()
        if cid in self.script:
            val = self.script[cid]
            return val(tun) if callable(val) else val
        if canary_only:
            return _bench(canary={"passed": 10, "latency": 1.0})
        return _bench()


class SelectionTests(unittest.TestCase):
    def test_threads_selection_rules(self) -> None:
        # >= 3% gain adopts
        self.assertEqual(
            select_perf_value(16, 100.0, [{"value": 12, "tps": 104.0, "accepted": True}]),
            12,
        )
        # < 3% keeps baseline
        self.assertEqual(
            select_perf_value(16, 100.0, [{"value": 12, "tps": 102.9, "accepted": True}]),
            16,
        )
        # two alternatives clear 3% and are within 1%: prefer lower thread count
        self.assertEqual(
            select_perf_value(16, 100.0, [
                {"value": 12, "tps": 104.0, "accepted": True},
                {"value": 8, "tps": 103.5, "accepted": True},
            ]),
            8,
        )
        # clear winner 12 beats 8 by > 1%
        self.assertEqual(
            select_perf_value(16, 100.0, [
                {"value": 12, "tps": 106.0, "accepted": True},
                {"value": 8, "tps": 103.2, "accepted": True},
            ]),
            12,
        )
        # gate failure on fastest candidate rejects it
        self.assertEqual(
            select_perf_value(16, 100.0, [
                {"value": 12, "tps": 130.0, "accepted": False},
                {"value": 8, "tps": 101.0, "accepted": True},
            ]),
            16,
        )

    def test_cache_ram_rules(self) -> None:
        results = [
            {"cache_ram_mb": 4096, "tps": 100.0, "prefix_reuse_ratio": 0.5, "accepted": True},
            {"cache_ram_mb": 2048, "tps": 99.0, "prefix_reuse_ratio": 0.80, "accepted": True},
            {"cache_ram_mb": 8192, "tps": 101.0, "prefix_reuse_ratio": 0.4, "accepted": True},
        ]
        self.assertEqual(select_cache_ram(results), 2048)
        bad_reuse = [
            {"cache_ram_mb": 4096, "tps": 100.0, "prefix_reuse_ratio": 0.5, "accepted": True},
            {"cache_ram_mb": 2048, "tps": 99.5, "prefix_reuse_ratio": 0.90, "accepted": True},
        ]
        self.assertEqual(select_cache_ram(bad_reuse), 4096)
        all_fail = [
            {"cache_ram_mb": 2048, "tps": 99.0, "prefix_reuse_ratio": 0.90, "accepted": True},
            {"cache_ram_mb": 8192, "tps": 100.0, "prefix_reuse_ratio": 0.95, "accepted": True},
        ]
        self.assertEqual(select_cache_ram(all_fail), 4096)

    def test_reasoning_budget_rules(self) -> None:
        good = {
            4096: {"canary_passed": 10, "canary_latency_s": 4.0, "accepted": True},
            8192: {"canary_passed": 10, "canary_latency_s": 4.5, "accepted": True},
        }
        self.assertEqual(select_reasoning_budget(good), 4096)
        nine = {
            4096: {"canary_passed": 9, "canary_latency_s": 3.5, "accepted": True},
            8192: {"canary_passed": 10, "canary_latency_s": 4.5, "accepted": True},
        }
        self.assertEqual(select_reasoning_budget(nine), 8192)
        loop_fail = {
            4096: {"canary_passed": 10, "canary_latency_s": 3.5, "accepted": False},
            8192: {"canary_passed": 10, "canary_latency_s": 4.5, "accepted": True},
        }
        self.assertEqual(select_reasoning_budget(loop_fail), 8192)
        slower = {
            4096: {"canary_passed": 10, "canary_latency_s": 4.4, "accepted": True},
            8192: {"canary_passed": 10, "canary_latency_s": 4.5, "accepted": True},
        }
        self.assertEqual(select_reasoning_budget(slower), 8192)

    def test_select_winner_from_records_full_and_partial(self) -> None:
        base = tunables_dict(16, 8, 4096, 8192)
        records = [
            _rec("baseline", base, tps=100.0, ratio=0.5, baseline=base, behavior=True),
            _rec("threads", tunables_dict(12, 8, 4096, 8192), tps=120.0, ratio=0.5,
                 baseline=base, behavior=True),
            _rec("threads", tunables_dict(8, 8, 4096, 8192), tps=110.0, ratio=0.5,
                 baseline=base, behavior=True),
            _rec("http", tunables_dict(12, 4, 4096, 8192), tps=110.0, ratio=0.5,
                 baseline=base, behavior=True),
            _rec("cache", tunables_dict(12, 8, 2048, 8192), tps=119.0, ratio=0.80,
                 baseline=base, behavior=True),
            _rec("cache", tunables_dict(12, 8, 8192, 8192), tps=121.0, ratio=0.30,
                 baseline=base, behavior=True),
            _rec("canary", tunables_dict(12, 8, 2048, 8192), tps=None,
                 baseline=base, behavior=True, canary={"passed": 10, "latency": 2.0}),
            _rec("canary", tunables_dict(12, 8, 2048, 4096), tps=None,
                 baseline=base, behavior=True, canary={"passed": 10, "latency": 1.8}),
        ]
        winner = select_winner_from_records(records)
        self.assertEqual(winner, tunables_dict(12, 8, 2048, 4096))
        # Partial record set (only baseline + one threads candidate) selects that axis only.
        partial = records[:2]
        self.assertEqual(select_winner_from_records(partial), tunables_dict(12, 8, 4096, 8192))
        # Gate-failed fastest candidate is ignored.
        failed = [
            _rec("baseline", base, tps=100.0, ratio=0.5, baseline=base, behavior=False),
            _rec("threads", tunables_dict(12, 8, 4096, 8192), tps=200.0, ratio=0.5,
                 accepted=False, baseline=base, behavior=False),
        ]
        self.assertEqual(select_winner_from_records(failed, behavior_enabled=False), base)


class ApplyLogicTests(unittest.TestCase):
    def test_apply_values_writes_env_loads_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = _fixture(Path(td))
            ops = FakeOps()
            cfg_loader = lambda: load_config(tmp, require_host=True, include_tuned=True)
            tuner = Tuner(tmp, ops, cfg_loader)
            cand = tunables_dict(12, 4, 2048, 8192)
            res = tuner.apply_values(cand)
            self.assertTrue(res.ok, res.error)
            text = (tmp / ".state" / "tuned.env").read_text(encoding="utf-8")
            self.assertEqual(
                text.strip().splitlines(),
                ["THREADS=12", "THREADS_HTTP=4", "CACHE_RAM_MB=2048", "REASONING_BUDGET=8192"],
            )
            cfg = cfg_loader()
            self.assertEqual((cfg.THREADS, cfg.THREADS_HTTP, cfg.CACHE_RAM_MB, cfg.REASONING_BUDGET),
                             (12, 4, 2048, 8192))
            self.assertEqual(guardrails.validate_args(guardrails.build_args(cfg), cfg), [])
            self.assertEqual(ops.applied[-1], cand)
            # Applying an invalid tuned value fails before rollout.
            (tmp / ".state" / "tuned.env").write_text("THREADS=99\n", encoding="utf-8")
            bad = tuner._apply_current_env()
            self.assertFalse(bad.ok)
            self.assertIn("grid", bad.error)

    def test_winner_defaults_removes_env_and_verifies_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = _fixture(Path(td))
            base = tunables_dict(16, 8, 4096, 8192)
            ops = FakeOps(script={
                candidate_id(base): _bench(tps=100.0),
                candidate_id(tunables_dict(12, 8, 4096, 8192)): _bench(tps=101.0),
                candidate_id(tunables_dict(8, 8, 4096, 8192)): _bench(tps=99.0),
            })
            tuner = Tuner(tmp, ops, lambda: load_config(tmp, require_host=True, include_tuned=True))
            rc = tuner.run(fast=True, skip_behavior=True, rounds=1)
            self.assertEqual(rc, 0)
            self.assertFalse((tmp / ".state" / "tuned.env").exists())
            self.assertEqual(ops.smoke_calls[-1], base)
            latest = json.loads((tmp / ".state" / "tune" / "latest.json").read_text())
            self.assertTrue(latest["winner_is_defaults"])
            self.assertEqual(latest["winner"], base)
            report = (tmp / ".state" / "tune" / "report.md").read_text()
            self.assertIn("./bb tune restore", report)
            self.assertTrue((tmp / ".state" / "tune" / "runs.jsonl").exists())

    def test_non_default_winner_writes_all_four_keys_even_if_matches_previous(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = _fixture(Path(td), tuned=tunables_dict(12, 8, 4096, 8192))
            baseline = tunables_dict(12, 8, 4096, 8192)
            ops = FakeOps(script={
                candidate_id(baseline): _bench(tps=120.0),
                candidate_id(tunables_dict(16, 8, 4096, 8192)): _bench(tps=118.0),
                candidate_id(tunables_dict(8, 8, 4096, 8192)): _bench(tps=100.0),
            })
            tuner = Tuner(tmp, ops, lambda: load_config(tmp, require_host=True, include_tuned=True))
            rc = tuner.run(fast=True, skip_behavior=True, rounds=1)
            self.assertEqual(rc, 0)
            path = tmp / ".state" / "tuned.env"
            self.assertTrue(path.exists())
            self.assertEqual(
                path.read_text(encoding="utf-8").strip().splitlines(),
                ["THREADS=12", "THREADS_HTTP=8", "CACHE_RAM_MB=4096", "REASONING_BUDGET=8192"],
            )
            latest = json.loads((tmp / ".state" / "tune" / "latest.json").read_text())
            self.assertFalse(latest["winner_is_defaults"])
            self.assertEqual(latest["winner"], baseline)

    def test_candidate_apply_failure_restores_last_good(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            last_good = tunables_dict(12, 8, 4096, 8192)
            tmp = _fixture(Path(td), tuned=last_good)
            ops = FakeOps(
                script={
                    candidate_id(last_good): _bench(tps=100.0),
                    candidate_id(tunables_dict(16, 8, 4096, 8192)): _bench(tps=110.0),
                },
                fail_if=lambda tun: tun["THREADS"] == 8,
            )
            tuner = Tuner(tmp, ops, lambda: load_config(tmp, require_host=True, include_tuned=True))
            rc = tuner.run(fast=True, skip_behavior=True, rounds=1)
            self.assertEqual(rc, 1)
            self.assertEqual(autotune.read_existing_tuned(tmp), last_good)
            self.assertEqual(ops.applied[-1], last_good)
            self.assertEqual(ops.smoke_calls[-1], last_good)
            # failure record appended with accepted false
            records = autotune.read_records(tmp)
            self.assertTrue(any(not r["accepted"] and r["stage"] == "threads" for r in records))

    def test_interrupt_restores_last_good(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            last_good = tunables_dict(12, 8, 4096, 8192)
            tmp = _fixture(Path(td), tuned=last_good)
            ops = FakeOps(
                script={candidate_id(last_good): _bench(tps=100.0)},
                raise_if=lambda tun: tun["THREADS"] == 16,
            )
            tuner = Tuner(tmp, ops, lambda: load_config(tmp, require_host=True, include_tuned=True))
            rc = tuner.run(fast=True, skip_behavior=True, rounds=1)
            self.assertEqual(rc, 130)
            self.assertEqual(autotune.read_existing_tuned(tmp), last_good)
            self.assertEqual(ops.applied[-1], last_good)
            self.assertEqual(ops.smoke_calls[-1], last_good)

    def test_resume_reapplies_recorded_winner_without_benchmark(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = _fixture(Path(td))
            base = tunables_dict(16, 8, 4096, 8192)
            winner = tunables_dict(12, 8, 2048, 8192)
            records = [
                _rec("baseline", base, tps=100.0, ratio=0.5, baseline=base, behavior=False),
                _rec("threads", tunables_dict(12, 8, 4096, 8192), tps=120.0, ratio=0.5,
                     baseline=base, behavior=False),
                _rec("threads", tunables_dict(8, 8, 4096, 8192), tps=110.0, ratio=0.5,
                     baseline=base, behavior=False),
                _rec("http", tunables_dict(12, 4, 4096, 8192), tps=110.0, ratio=0.5,
                     baseline=base, behavior=False),
                _rec("cache", tunables_dict(12, 8, 2048, 8192), tps=119.0, ratio=0.80,
                     baseline=base, behavior=False),
                _rec("cache", tunables_dict(12, 8, 8192, 8192), tps=121.0, ratio=0.30,
                     baseline=base, behavior=False),
            ]
            run_dir = tmp / ".state" / "tune"
            run_dir.mkdir(parents=True)
            (run_dir / "runs.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
            )
            ops = FakeOps()
            tuner = Tuner(tmp, ops, lambda: load_config(tmp, require_host=True, include_tuned=True))
            rc = tuner.resume()
            self.assertEqual(rc, 0)
            self.assertEqual(ops.bench_calls, [])
            self.assertEqual(ops.applied[-1], winner)
            self.assertEqual(ops.smoke_calls[-1], winner)
            self.assertEqual(autotune.read_existing_tuned(tmp), winner)
            latest = json.loads((run_dir / "latest.json").read_text())
            self.assertTrue(latest["resumed"])
            self.assertEqual(latest["winner"], winner)
            self.assertTrue((run_dir / "report.md").exists())

    def test_tune_restore_removes_env_and_smoke_verifies_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = _fixture(Path(td), tuned=tunables_dict(12, 4, 2048, 4096))
            ops = FakeOps()
            orig = autotune.LiveOps
            autotune.LiveOps = lambda root: ops
            try:
                cfg = load_config(tmp, require_host=True, include_tuned=True)
                rc = autotune.tune_restore(cfg, tmp)
            finally:
                autotune.LiveOps = orig
            self.assertEqual(rc, 0)
            self.assertFalse((tmp / ".state" / "tuned.env").exists())
            self.assertEqual(ops.applied[-1], tunables_dict(16, 8, 4096, 8192))
            self.assertEqual(ops.smoke_calls[-1], tunables_dict(16, 8, 4096, 8192))


class OfflineCliTests(unittest.TestCase):
    def test_offline_cli_on_fresh_clone_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            shutil.copytree(ROOT / "config", tmp / "config")
            (tmp / "config" / "host.env").unlink(missing_ok=True)
            shutil.copy2(ROOT / "bb", tmp / "bb")
            shutil.copytree(
                ROOT / "lib", tmp / "lib", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
            for name, argv in (
                ("config", [sys.executable, str(tmp / "bb"), "config"]),
                ("tune check", [sys.executable, str(tmp / "bb"), "tune", "check"]),
                ("tune dry-run", [sys.executable, str(tmp / "bb"), "tune", "dry-run"]),
            ):
                with self.subTest(command=name):
                    proc = subprocess.run(
                        argv, cwd=str(tmp), capture_output=True, text=True, timeout=60
                    )
                    self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
                    if name == "tune dry-run":
                        self.assertIn("threads=", proc.stdout)
                        self.assertIn("cache=", proc.stdout)
                        self.assertIn("restart", proc.stdout.lower())
                    if name == "config":
                        self.assertIn("host.env.example", proc.stdout)


if __name__ == "__main__":
    unittest.main()
