"""Unit tests for config derivation/validation and llama guardrails (C-01..C-06)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lib import extid, guardrails, manifests
from lib.config import (
    GENERIC_KEYS,
    HOST_ONLY_KEYS,
    ConfigError,
    _parse_env_file,
    load_config,
)
from lib.static_checks import make_cfg

ROOT = Path(__file__).resolve().parent.parent


def _remove_flag(args: list[str], flag: str) -> list[str]:
    out = list(args)
    idx = out.index(flag)
    if flag in guardrails.TUNABLE_FLAGS or flag in guardrails.PINNED_VALUE_FLAGS:
        del out[idx:idx + 2]
    else:
        del out[idx]
    return out


def _set_flag(args: list[str], flag: str, value: str) -> list[str]:
    out = list(args)
    idx = out.index(flag)
    if flag in guardrails.TUNABLE_FLAGS or flag in guardrails.PINNED_VALUE_FLAGS:
        out[idx + 1] = value
    else:
        out.insert(idx + 1, value)
    return out


class ConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.example = load_config(
            ROOT, host_path=ROOT / "config" / "host.env.example", include_tuned=False
        )

    # C-01
    def test_c01_defaults_with_example_host_derivation(self) -> None:
        cfg = self.example
        self.assertEqual(cfg.SLOTS, 4)
        self.assertEqual(cfg.TOTAL_CTX, 524288)
        self.assertEqual(cfg.GPU_DEVICES, "ROCm0,ROCm1,ROCm2,ROCm3")
        self.assertEqual(cfg.TENSOR_SPLIT, "1,1,1,1")
        self.assertEqual(cfg.MMPROJ_DEVICE, "ROCm3")
        self.assertEqual(cfg.MODELS_ROOT, "/home/bartosz/workshop/k8s-gpu-cluster/.models")
        self.assertEqual(cfg.EXT_ROOT, "/home/bartosz/workshop/k8s-gpu-cluster/.extensions")
        self.assertEqual(cfg.GOLDEN_ROOT, "/home/bartosz/workshop/k8s-gpu-cluster/.browser-golden-profile")
        self.assertEqual(cfg.LLM_URL, "http://127.0.0.1:30080/v1")
        self.assertEqual(cfg.slots[3]["cdp_port"], 9223)
        self.assertEqual(cfg.slots[3]["gui_port"], 3013)
        self.assertEqual(cfg.slots[3]["worktree"], ".worktrees/qa-3")
        self.assertEqual(cfg.EXTENSION_FLAGS, "/extensions/metamask,/extensions/rabby")
        self.assertEqual(cfg.WINDOW_SIZE, "1440,900")
        self.assertEqual(cfg.MODEL_DIR, "Qwen4-35B-A3B-GGUF")
        self.assertEqual(cfg.GPU_RESOURCE, "4")
        self.assertEqual(len(cfg.slots), 4)

    # C-02
    def test_c02_generic_variant_derivation(self) -> None:
        cfg = make_cfg(ROOT, {"GPU_COUNT": "2", "BOTS": "2", "SLOT_CTX": "65536"})
        self.assertEqual(cfg.GPU_DEVICES, "ROCm0,ROCm1")
        self.assertEqual(cfg.TENSOR_SPLIT, "1,1")
        self.assertEqual(cfg.MMPROJ_DEVICE, "ROCm1")
        self.assertEqual(cfg.GPU_RESOURCE, "2")
        args = guardrails.build_args(cfg)
        flags = guardrails.args_to_dict(args)
        self.assertEqual(flags["--parallel"], "2")
        self.assertEqual(flags["--ctx-size"], "131072")
        self.assertEqual(flags["--device"], "ROCm0,ROCm1")
        self.assertEqual(flags["--tensor-split"], "1,1")
        self.assertEqual(flags["--mmproj-device"], "ROCm1")
        self.assertEqual(guardrails.validate_args(args, cfg), [])
        res = manifests.build(cfg)
        sts = [r for r in res if r.get("kind") == "StatefulSet"][0]
        self.assertEqual(sts["spec"]["replicas"], 2)
        dep = [r for r in res if r.get("kind") == "Deployment"][0]
        container = dep["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["resources"]["limits"]["amd.com/gpu"], "2")
        self.assertEqual([s["cdp_port"] for s in cfg.slots],
                         [cfg.CDP_PORT_BASE, cfg.CDP_PORT_BASE + 1])
        self.assertEqual([s["gui_port"] for s in cfg.slots],
                         [cfg.GUI_PORT_BASE, cfg.GUI_PORT_BASE + 1])
        self.assertEqual([s["worktree"] for s in cfg.slots],
                         [".worktrees/qa-0", ".worktrees/qa-1"])

    # C-03
    def test_c03_layer_rules(self) -> None:
        cfg = make_cfg(ROOT, {"BOTS": "2", "NODE_PORT": "31080", "BROWSER_WIDTH": "1280"})
        self.assertEqual(cfg.BOTS, 2)
        self.assertEqual(cfg.NODE_PORT, 31080)
        self.assertEqual(cfg.BROWSER_WIDTH, 1280)
        with self.assertRaises(ConfigError):
            make_cfg(ROOT, {"FOO": "1"})
        with self.assertRaises(ConfigError):
            make_cfg(ROOT, tuned={"BOTS": "8"})
        with self.assertRaises(ConfigError):
            make_cfg(ROOT, {"GPU_COUNT": "2", "BOTS": "2"}, tuned={"UNKNOWN": "1"})
        # Values are literal, never shell-evaluated.
        lit = make_cfg(ROOT, {"LLM_ALIAS": "$(hostname)"})
        self.assertEqual(lit.LLM_ALIAS, "$(hostname)")
        with self.assertRaises(ConfigError):
            make_cfg(ROOT, {"BOTS": "$(echo 4)"})
        # Malformed line rejected.
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "config").mkdir()
            (tmp / "config" / "defaults.env").write_text(
                (ROOT / "config" / "defaults.env").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (tmp / "config" / "host.env").write_text(
                (ROOT / "config" / "host.env.example").read_text(encoding="utf-8")
                + "\nTHIS IS NOT AN ASSIGNMENT\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(tmp, require_host=True)

    # C-04
    def test_c04_precedence_and_required_host_layer(self) -> None:
        cfg = make_cfg(ROOT, {"THREADS": "12", "NODE_PORT": "31080"}, tuned={"THREADS": "8"})
        self.assertEqual(cfg.THREADS, 8)
        self.assertEqual(cfg.sources["THREADS"], "tuned")
        self.assertEqual(cfg.NODE_PORT, 31080)
        self.assertEqual(cfg.sources["NODE_PORT"], "host")
        self.assertEqual(cfg.sources["BOTS"], "defaults")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "config").mkdir()
            (tmp / "config" / "defaults.env").write_text(
                (ROOT / "config" / "defaults.env").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (tmp / "config" / "host.env.example").write_text(
                (ROOT / "config" / "host.env.example").read_text(encoding="utf-8"), encoding="utf-8"
            )
            with self.assertRaises(ConfigError) as ctx:
                load_config(tmp, require_host=True)
            self.assertIn("./bb init-host", str(ctx.exception))
            # Offline fallback to example host layer with a note.
            preview = load_config(tmp, require_host=False)
            self.assertTrue(preview.meta["host_fallback"])
            self.assertIn("host.env.example", preview.meta["note"])
            shutil.copy2(ROOT / "bb", tmp / "bb")
            shutil.copytree(
                ROOT / "lib", tmp / "lib",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            out = subprocess.run(
                [sys.executable, str(tmp / "bb"), "config"], cwd=str(tmp),
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("## Sources", out.stdout)
            self.assertIn("host.env.example", out.stdout)

    # C-05
    def test_c05_validation_rejects_out_of_bounds(self) -> None:
        bad_cases = [
            {"BOTS": "0"}, {"BOTS": "9"},
            {"SLOT_CTX": "32768"}, {"SLOT_CTX": "524288"},
            {"GPU_COUNT": "0"}, {"GPU_COUNT": "1"}, {"GPU_COUNT": "9"},
            {"GPU_COUNT": "four"},
            {"NODE_PORT": "80"}, {"NODE_PORT": "40000"}, {"NODE_PORT": "abc"},
            {"THREADS": "32"}, {"CACHE_RAM_MB": "1024"},
            {"THREADS_HTTP": "6"}, {"REASONING_BUDGET": "16384"},
            {"CDP_PORT_BASE": "3010", "GUI_PORT_BASE": "3010"},
            {"GUI_PORT_BASE": "65534"},
            {"BROWSER_WIDTH": "100"}, {"BROWSER_HEIGHT": "9000"},
            {"BROWSER_WIDTH": "wide"},
            {"HOST_LAN_IP": "not-an-ip"},
            {"LOCAL_APP_PORTS": "3000", "HOST_LAN_IP": "999.1.1.1"},
            {"LOCAL_APP_PORTS": "3000,abc"},
            {"WALLETS": ""}, {"WALLETS": "metamask,../escape"}, {"WALLETS": "metamask,metamask"},
            {"HOST_DATA_ROOT": "relative/path"},
        ]
        for overrides in bad_cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ConfigError):
                    make_cfg(ROOT, overrides)

    # C-06
    def test_c06_example_and_defaults_key_sets(self) -> None:
        defaults = _parse_env_file(ROOT / "config" / "defaults.env")
        self.assertEqual(set(defaults), set(GENERIC_KEYS))
        example = _parse_env_file(ROOT / "config" / "host.env.example")
        self.assertTrue(set(example) <= set(GENERIC_KEYS) | set(HOST_ONLY_KEYS))
        self.assertTrue({"GPU_COUNT", "HOST_DATA_ROOT", "HOST_LAN_IP"} <= set(example))
        cfg = self.example
        self.assertTrue(set(GENERIC_KEYS) <= set(cfg.values))
        self.assertEqual(cfg.GPU_COUNT, 4)


class GuardrailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = make_cfg(ROOT)
        cls.args = guardrails.build_args(cls.cfg)

    def test_baseline_valid(self) -> None:
        self.assertEqual(guardrails.validate_args(self.args, self.cfg), [])
        for key, grid in guardrails.TUNABLE_GRID.items():
            self.assertIn(self.cfg[key], grid)

    def test_forbidden_mutations_rejected(self) -> None:
        a = self.args
        mutations = {
            "add spec-type": _set_flag(a + ["--spec-type", "draft-mtp"], "--spec-type", "draft-mtp"),
            "remove no-kv-unified": _remove_flag(a, "--no-kv-unified"),
            "fit on": _set_flag(a, "--fit", "on"),
            "split 2,1,1": _set_flag(a, "--tensor-split", "2,1,1"),
            "parallel 8": _set_flag(a, "--parallel", "8"),
            "ctx 262144": _set_flag(a, "--ctx-size", "262144"),
            "ctx 1048576": _set_flag(a, "--ctx-size", "1048576"),
            "remove -ot": _remove_flag(a, "-ot"),
            "mmproj ROCm0": _set_flag(a, "--mmproj-device", "ROCm0"),
            "ctk f16": _set_flag(a, "-ctk", "f16"),
            "ub 2048": _set_flag(a, "-ub", "2048"),
            "image-max-tokens 2048": _set_flag(a, "--image-max-tokens", "2048"),
            "add mmap": a + ["--mmap"],
            "add mlock flag": a + ["--mlock"],
            "add direct-io": a + ["--direct-io"],
            "add kv-unified": a + ["--kv-unified"],
            "reasoning medium": _set_flag(
                a, "--chat-template-kwargs",
                '{"reasoning_effort":"medium","preserve_thinking":true}',
            ),
            "threads 32": _set_flag(a, "--threads", "32"),
            "unknown flag": a + ["--foo", "bar"],
            "duplicate threads": a + ["--threads", "16"],
            "lazy-mode off": _set_flag(a, "--lazy-mode", "off"),
            "presence-penalty 2.0": _set_flag(a, "--presence-penalty", "2.0"),
            "remove model": _remove_flag(a, "--model"),
            "remove metrics": _remove_flag(a, "--metrics"),
            "add positional": a + ["stray"],
        }
        for name, mutated in mutations.items():
            with self.subTest(mutation=name):
                problems = guardrails.validate_args(mutated, self.cfg)
                self.assertTrue(problems, f"mutation {name!r} was not rejected")

    def test_grid_and_generic_variants_valid(self) -> None:
        for t in guardrails.TUNABLE_GRID["THREADS"]:
            for h in guardrails.TUNABLE_GRID["THREADS_HTTP"]:
                for c in guardrails.TUNABLE_GRID["CACHE_RAM_MB"]:
                    for b in guardrails.TUNABLE_GRID["REASONING_BUDGET"]:
                        cfg = make_cfg(
                            ROOT,
                            {"THREADS": str(t), "THREADS_HTTP": str(h),
                             "CACHE_RAM_MB": str(c), "REASONING_BUDGET": str(b)},
                        )
                        self.assertEqual(
                            guardrails.validate_args(guardrails.build_args(cfg), cfg), [],
                            f"grid {t}/{h}/{c}/{b}",
                        )
        for overrides in (
            {"GPU_COUNT": "2", "BOTS": "2", "SLOT_CTX": "65536"},
            {"BOTS": "1"},
            {"BOTS": "8"},
        ):
            cfg = make_cfg(ROOT, overrides)
            args = guardrails.build_args(cfg)
            self.assertEqual(guardrails.validate_args(args, cfg), [], f"variant {overrides}")
            flags = guardrails.args_to_dict(args)
            self.assertEqual(flags["--parallel"], str(cfg.BOTS))
            self.assertEqual(flags["--ctx-size"], str(cfg.BOTS * cfg.SLOT_CTX))
            self.assertEqual(len(flags["--device"].split(",")), cfg.GPU_COUNT)
            self.assertEqual(flags["--tensor-split"], ",".join(["1"] * cfg.GPU_COUNT))
            # Mismatched derivation rejected.
            bad = _set_flag(args, "--ctx-size", str(cfg.BOTS * cfg.SLOT_CTX + 1))
            self.assertTrue(guardrails.validate_args(bad, cfg))

    def test_extension_id_known_answer(self) -> None:
        key = "c3ludGhldGljLWRlci1ibG9iLWZvci1leHRpZC1rbm93bi1hbnN3ZXI="
        self.assertEqual(extid.extension_id_from_key(key), "ancgdkhaicklmgcgnmcmokdndmnffomk")


if __name__ == "__main__":
    unittest.main()
