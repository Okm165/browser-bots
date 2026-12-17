"""Offline static checks (L0/L1): manifests, guardrails, agents, hygiene, CLI.

Every check prints ``PASS|FAIL <ID> <name> — <detail>``. ``run_static_suite``
additionally runs the unittest modules and offline CLI commands, returning a
non-zero exit code on any failure.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

import yaml

from lib import extid, guardrails, manifests
from lib.config import load_config

# Files that legitimately contain forbidden-token literals as definitions/tests.
FORBIDDEN_SCAN_ALLOWLIST = {
    "lib/guardrails.py",
    "lib/static_checks.py",
    "tests/test_guardrails.py",
}

# Assemble forbidden scan tokens programmatically (keeps this file readable and
# documents exactly what is rejected outside the allowlist above).
FORBIDDEN_TOKENS: list[str] = (
    [str(p) for p in range(9224, 9230)]
    + [str(p) for p in range(3014, 3020)]
    + [
        "30081",
        "dual-" + "2gpu",
        "pool-" + "b",
        "LLM_MODE",
        "parallel " + "8",
        "--spec-" + "type",
        "draft-" + "mtp",
        "--" + "mmap",
        "--direct-" + "io",
        "--" + "mlock",
        "--kv-" + "unified",
        "patch-" + "tuned",
    ]
)

EXCLUDED_SCAN_DIRS = {"docs", ".state", ".render", ".git", "__pycache__", ".playwright-mcp"}


def parse_jsonc(text: str) -> Any:
    """Parse JSON with // and /* */ comments and trailing commas."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    stripped = "".join(out)
    # Remove trailing commas outside strings.
    result: list[str] = []
    in_str = False
    esc = False
    i = 0
    while i < len(stripped):
        ch = stripped[i]
        if in_str:
            result.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            result.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < len(stripped) and stripped[j] in " \t\r\n":
                j += 1
            if j < len(stripped) and stripped[j] in "}]":
                i += 1
                continue
        result.append(ch)
        i += 1
    return json.loads("".join(result))


def make_cfg(root: Path, host_overrides: dict[str, str] | None = None):
    """Build a Config from defaults + example host + optional overrides."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "config").mkdir()
        shutil.copy2(root / "config" / "defaults.env", tmp / "config" / "defaults.env")
        base = (root / "config" / "host.env.example").read_text(encoding="utf-8")
        if host_overrides:
            lines = []
            for line in base.splitlines():
                key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
                if key and key in host_overrides:
                    continue
                lines.append(line)
            for key, value in host_overrides.items():
                lines.append(f"{key}={value}")
            base = "\n".join(lines) + "\n"
        (tmp / "config" / "host.env").write_text(base, encoding="utf-8")
        shutil.copy2(root / "config" / "host.env.example", tmp / "config" / "host.env.example")
        return load_config(tmp, require_host=True)


def _find(resources: list[dict], kind: str, name: str | None = None) -> list[dict]:
    out = []
    for res in resources:
        if res.get("kind") == kind and (name is None or res.get("metadata", {}).get("name") == name):
            out.append(res)
    return out


def _container(res: dict, name: str) -> dict:
    for c in res["spec"]["template"]["spec"]["containers"]:
        if c.get("name") == name:
            return c
    raise AssertionError(f"container {name} not found")


def _env_map(container: dict) -> dict[str, str]:
    return {e["name"]: e["value"] for e in container.get("env", [])}


def _arg_value(args: list[str], flag: str) -> Any:
    out = guardrails.args_to_dict(args)
    if flag not in out:
        raise AssertionError(f"flag {flag} missing")
    return out[flag]


def _parse_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise AssertionError(f"{path}: missing YAML frontmatter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise AssertionError(f"{path}: unterminated YAML frontmatter")
    fm_text = text[4:end]
    body = text[end + len("\n---\n"):]
    data = yaml.safe_load(fm_text)
    if not isinstance(data, dict):
        raise AssertionError(f"{path}: frontmatter is not a mapping")
    return data, body


def _walk_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        rel_parts = path.relative_to(root).parts
        if any(part in EXCLUDED_SCAN_DIRS for part in rel_parts):
            continue
        if not path.is_file():
            continue
        if path.suffix in (".pyc", ".png", ".jpg", ".gz", ".yaml.tmp"):
            continue
        files.append(path)
    return files


def _scan_files(root: Path) -> list[Path]:
    """Tracked text files when in git; filesystem walk fallback otherwise."""
    if (root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "ls-files", "-z"],
                capture_output=True, text=True, timeout=15,
            )
            if proc.returncode == 0:
                files: list[Path] = []
                for rel in proc.stdout.split("\0"):
                    if not rel:
                        continue
                    rel_parts = Path(rel).parts
                    if any(part in EXCLUDED_SCAN_DIRS for part in rel_parts):
                        continue
                    path = root / rel
                    if path.is_file() and path.suffix not in (".pyc", ".png", ".jpg", ".gz"):
                        files.append(path)
                return sorted(files)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return _walk_files(root)


def _read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:1024]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


class StaticRunner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def run(self, cid: str, name: str, fn: Callable[[], str]) -> bool:
        try:
            detail = fn()
            self.passed += 1
            print(f"PASS {cid} {name} — {detail}")
            return True
        except Exception as exc:  # noqa: BLE001 - report any assertion
            self.failed += 1
            print(f"FAIL {cid} {name} — {exc}")
            return False


def run_static_checks(root: Path) -> tuple[int, int]:
    runner = StaticRunner()
    cfg = make_cfg(root)  # example host, defaults only
    resources = manifests.build(cfg)
    yaml_roundtrip = list(yaml.safe_load_all(manifests.render_yaml(resources)))
    dep = _find(resources, "Deployment", cfg.LLM_NAME)[0]
    llm_container = _container(dep, "llama-server")
    args = llm_container["args"]
    sts = _find(resources, "StatefulSet", "chromium")[0]
    chrome = _container(sts, "chromium")
    chrome_pod_spec = sts["spec"]["template"]["spec"]
    netpol = _find(resources, "NetworkPolicy", "qa-chromium-isolation")[0]

    def r01() -> str:
        ns_llm = _find(resources, "Namespace", cfg.LLM_NAMESPACE)[0]
        ns_qa = _find(resources, "Namespace", cfg.QA_NAMESPACE)[0]
        assert ns_llm["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "privileged"
        # baseline PSA forbids the hostPath volumes required for operator-supplied
        # extensions and golden profile; the pod's own securityContext is hardened.
        assert ns_qa["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "privileged"
        assert len(yaml_roundtrip) == len(resources)
        return (
            f"namespaces {cfg.LLM_NAMESPACE}(privileged) + {cfg.QA_NAMESPACE}(privileged for "
            "hostPath operator volumes; hardened pod), YAML round-trip ok"
        )

    def r02() -> str:
        deps = _find(resources, "Deployment")
        assert len(deps) == 1, f"expected 1 Deployment, got {len(deps)}"
        d = deps[0]
        assert d["metadata"]["name"] == cfg.LLM_NAME and d["metadata"]["namespace"] == cfg.LLM_NAMESPACE
        assert d["spec"]["replicas"] == 1
        containers = d["spec"]["template"]["spec"]["containers"]
        assert len(containers) == 1 and containers[0]["name"] == "llama-server"
        return "exactly one Deployment llamacpp-qwen4 / one container llama-server"

    def r03() -> str:
        kinds = [r["kind"] for r in resources]
        allowed = {"Namespace", "Deployment", "Service", "ConfigMap", "StatefulSet", "NetworkPolicy"}
        assert set(kinds) <= allowed, f"unexpected resource kinds: {set(kinds) - allowed}"
        assert len(_find(resources, "StatefulSet")) == 1
        assert len(_find(resources, "Service")) == 2
        for svc in _find(resources, "Service"):
            for port in svc["spec"]["ports"]:
                if "nodePort" in port:
                    assert port["nodePort"] == cfg.NODE_PORT, f"unexpected nodePort {port['nodePort']}"

        def walk(obj: Any, path: str) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    assert "pool" not in str(k), f"pool key at {path}.{k}"
                    walk(v, f"{path}.{k}")
            elif isinstance(obj, list):
                for idx, v in enumerate(obj):
                    walk(v, f"{path}[{idx}]")
            elif isinstance(obj, str):
                assert "pool" not in obj.lower(), f"pool value at {path}: {obj!r}"

        walk(resources, "$")
        return "only expected kinds; no extra services/nodePorts or pool labels"

    def r04() -> str:
        svcs = _find(resources, "Service", cfg.LLM_NAME)
        assert len(svcs) == 1
        svc = svcs[0]
        assert svc["metadata"]["namespace"] == cfg.LLM_NAMESPACE
        spec = svc["spec"]
        assert spec["type"] == "NodePort"
        assert spec["externalTrafficPolicy"] == "Local"
        assert spec["selector"] == dep["spec"]["selector"]["matchLabels"]
        assert spec["ports"][0]["nodePort"] == cfg.NODE_PORT
        assert spec["ports"][0]["port"] == 8080 and spec["ports"][0]["targetPort"] == 8080
        return f"NodePort {cfg.NODE_PORT} -> 8080, selector matches Deployment"

    def r05() -> str:
        problems = guardrails.validate_args(args, cfg)
        assert not problems, f"guardrails: {problems}"
        assert _arg_value(args, "--device") == cfg.GPU_DEVICES == "ROCm0,ROCm1,ROCm2,ROCm3"
        assert _arg_value(args, "--tensor-split") == cfg.TENSOR_SPLIT == "1,1,1,1"
        assert _arg_value(args, "--mmproj-device") == cfg.MMPROJ_DEVICE == "ROCm3"
        assert _arg_value(args, "--parallel") == "4"
        assert _arg_value(args, "--ctx-size") == "524288"
        assert "--no-kv-unified" in args
        assert _arg_value(args, "--fit") == "off"
        assert _arg_value(args, "--cache-ram") == "4096"
        assert _arg_value(args, "--threads") == "8"
        assert _arg_value(args, "--threads-http") == "4"
        assert _arg_value(args, "--reasoning-budget") == "8192"
        assert _arg_value(args, "-b") == "2048" and _arg_value(args, "-ub") == "1024"
        assert _arg_value(args, "--image-max-tokens") == "1024"
        kwargs = json.loads(_arg_value(args, "--chat-template-kwargs"))
        assert kwargs == {"reasoning_effort": "low", "preserve_thinking": True}
        assert _arg_value(args, "--presence-penalty") == "0.5"
        return "pinned args pass guardrails with derived devices/split/ctx"

    def r06() -> str:
        pinned = "ghcr.io/stew675/llama-cpp-rdna-boosts:full-rocm-10.2-v19-8e821c729-r483"
        assert llm_container["image"] == pinned
        assert llm_container["imagePullPolicy"] == "IfNotPresent"
        caps = llm_container["securityContext"]["capabilities"]
        assert caps == {"add": ["IPC_LOCK"]}, f"caps={caps}"
        return "image pinned r483, IfNotPresent, capability add exactly [IPC_LOCK]"

    def r07() -> str:
        res = llm_container["resources"]
        assert res["requests"] == {"cpu": "8", "memory": "40Gi", "ephemeral-storage": "1Gi", "amd.com/gpu": "4"}
        assert res["limits"] == {"cpu": "24", "memory": "80Gi", "ephemeral-storage": "4Gi", "amd.com/gpu": "4"}
        assert _env_map(llm_container).get("GGML_CUDA_P2P") == "1"
        return "requests 8/40Gi/1Gi/4 GPU, limits 24/80Gi/4Gi/4 GPU, GGML_CUDA_P2P=1"

    def r08() -> str:
        sp, rp, lp = (
            llm_container["startupProbe"],
            llm_container["readinessProbe"],
            llm_container["livenessProbe"],
        )
        for probe in (sp, rp, lp):
            assert probe["httpGet"] == {"path": "/health", "port": 8080}
        assert (sp["initialDelaySeconds"], sp["periodSeconds"], sp["failureThreshold"]) == (15, 10, 30)
        assert (rp["periodSeconds"], rp["timeoutSeconds"]) == (10, 5)
        assert (lp["periodSeconds"], lp["timeoutSeconds"]) == (30, 5)
        return "httpGet /health:8080 probes match pinned timings"

    def r09() -> str:
        pod_spec = dep["spec"]["template"]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert dep["spec"]["strategy"]["type"] == "Recreate"
        assert pod_spec["terminationGracePeriodSeconds"] == 30
        vols = {v["name"]: v for v in pod_spec["volumes"]}
        assert vols["models"]["hostPath"] == {"path": cfg.MODELS_ROOT, "type": "Directory"}
        assert vols["dshm"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "2Gi"}
        mounts = {m["name"]: m for m in llm_container["volumeMounts"]}
        assert mounts["models"]["mountPath"] == "/models" and mounts["models"]["readOnly"] is True
        assert mounts["dshm"]["mountPath"] == "/dev/shm"
        return f"models hostPath {cfg.MODELS_ROOT}, dshm 2Gi memory, Recreate, no SA token"

    def r10() -> str:
        assert sts["metadata"]["namespace"] == cfg.QA_NAMESPACE
        spec = sts["spec"]
        assert spec["replicas"] == 4 == cfg.BOTS
        assert spec["podManagementPolicy"] == "Parallel"
        assert spec["serviceName"] == "chromium-headless"
        assert spec["selector"]["matchLabels"] == {"app": "qa-chromium"}
        assert sts["spec"]["template"]["metadata"]["labels"] == {"app": "qa-chromium"}
        return "StatefulSet chromium replicas=4 Parallel serviceName/selector correct"

    def r11() -> str:
        sec = chrome["securityContext"]
        assert sec["allowPrivilegeEscalation"] is False
        assert sec["capabilities"]["drop"] == ["ALL"]
        assert set(sec["capabilities"]["add"]) == {"CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"}
        assert len(sec["capabilities"]["add"]) == 4
        assert "runAsNonRoot" not in sec
        assert chrome_pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        assert chrome_pod_spec["automountServiceAccountToken"] is False
        assert chrome_pod_spec["terminationGracePeriodSeconds"] == 10
        return "browser securityContext: no runAsNonRoot, 4 caps, seccomp RuntimeDefault, no SA token"

    def r12() -> str:
        env = _env_map(chrome)
        expected = {
            "PUID": "1000",
            "PGID": "1000",
            "TZ": "Etc/UTC",
            "HARDEN_DESKTOP": "true",
            "SELKIES_USE_CPU": "true|locked",
            "SELKIES_ENCODER": "h264enc,jpeg",
            "SELKIES_FRAMERATE": "15,5-30",
            "SELKIES_MANUAL_WIDTH": "1440",
            "SELKIES_MANUAL_HEIGHT": "900",
            "SELKIES_AUDIO_ENABLED": "false|locked",
        }
        for key, value in expected.items():
            assert env.get(key) == value, f"{key}={env.get(key)!r} != {value!r}"
        cli = env["CHROME_CLI"]
        assert "--remote-debugging-port=9222" in cli
        # Chromium 136+ ignores remote debugging on the default profile dir.
        assert "--user-data-dir=/config/chromium-cdp" in cli
        assert "--window-size=1440,900" in cli
        assert "--remote-debugging-address" not in cli
        # Missing extension dirs with --load-extension hang Chromium 156 CDP,
        # so the launcher adds the flag only for installed extensions.
        assert "--load-extension" not in cli
        assert env.get("CHROME_EXTENSION_PATHS") == "/extensions/metamask,/extensions/rabby"
        script = chrome_pod_spec["initContainers"][0]["command"][2]
        assert 'CHROME_EXTENSION_PATHS' in script and 'manifest.json' in script
        assert 'extra="--load-extension=$ext"' in script
        return "env values, CHROME_CLI window/non-default user-data-dir, extension flag built only for installed dirs"

    def r13() -> str:
        sp, rp, lp = (
            chrome["startupProbe"], chrome["readinessProbe"], chrome["livenessProbe"]
        )
        for probe in (sp, rp, lp):
            assert "exec" in probe and "httpGet" not in probe
            cmd = probe["exec"]["command"]
            assert cmd[0] == "sh" and cmd[1] == "-c"
            assert "http://127.0.0.1:9222/json/version" in cmd[2]
        assert "https://127.0.0.1:3001/" in rp["exec"]["command"][2]
        assert sp["initialDelaySeconds"] == 5 and sp["periodSeconds"] == 5
        assert sp["failureThreshold"] == 36
        assert rp["initialDelaySeconds"] == 8 and rp["periodSeconds"] == 5
        assert rp["timeoutSeconds"] == 3 and rp["failureThreshold"] == 12
        assert (lp["initialDelaySeconds"], lp["periodSeconds"], lp["timeoutSeconds"]) == (20, 15, 5)
        return "exec probes against loopback CDP + Selkies HTTPS (startupProbe gates slow Chromium boot), no httpGet"

    def r14() -> str:
        res = chrome["resources"]
        assert res["requests"] == {"cpu": "500m", "memory": "1Gi", "ephemeral-storage": "1Gi"}
        assert res["limits"] == {"cpu": "2", "memory": "2Gi", "ephemeral-storage": "4Gi"}
        inits = chrome_pod_spec.get("initContainers", [])
        assert len(inits) == 1
        init = inits[0]
        assert init["name"] == "seed-profile" and init["image"] == "busybox:1.36.1"
        isec = init["securityContext"]
        assert isec["allowPrivilegeEscalation"] is False
        assert isec["capabilities"]["drop"] == ["ALL"]
        assert set(isec["capabilities"]["add"]) == {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
        assert init["resources"] == {
            "requests": {"cpu": "50m", "memory": "64Mi"},
            "limits": {"cpu": "250m", "memory": "256Mi"},
        }
        script = init["command"][2]
        assert "/golden-profile" in script and "chown -R 1000:1000 /config" in script
        assert "chromium-cdp" in script
        # LinuxServer's wrapped-chromium passes bare --load-extension / --user-data-dir
        # which breaks Chromium 156 CDP with valued flags; our launcher calls Chromium directly.
        assert "/usr/lib/chromium/chromium" in script
        assert "/config/.config/labwc/autostart" in script
        assert "env -i HOME=/config" in script and "DISPLAY=:0" in script
        assert "TMPDIR=/config/tmp" in script and "mkdir -p /config/tmp" in script
        assert "SingletonLock" in script
        return "browser + init resources, seed-profile init (golden->cdp profile, clean autostart launcher)"

    def r15() -> str:
        vols = {v["name"]: v for v in chrome_pod_spec["volumes"]}
        assert vols["profile-ephemeral"]["emptyDir"] == {"sizeLimit": "2Gi"}
        assert vols["dshm"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "512Mi"}
        assert vols["extensions"]["hostPath"] == {"path": cfg.EXT_ROOT, "type": "DirectoryOrCreate"}
        assert vols["golden-profile"]["hostPath"] == {
            "path": cfg.GOLDEN_ROOT,
            "type": "DirectoryOrCreate",
        }
        assert vols["managed-policies"]["configMap"] == {"name": "chromium-managed-policies"}
        mounts = {m["name"]: m for m in chrome["volumeMounts"]}
        assert mounts["profile-ephemeral"]["mountPath"] == "/config"
        assert mounts["dshm"]["mountPath"] == "/dev/shm"
        assert mounts["extensions"]["mountPath"] == "/extensions"
        assert mounts["extensions"]["readOnly"] is True
        assert mounts["managed-policies"]["mountPath"] == "/etc/chromium/policies/managed/policies.json"
        assert mounts["managed-policies"]["subPath"] == "policies.json"
        assert mounts["managed-policies"]["readOnly"] is True
        return "ephemeral profile/dshm, extensions + golden-profile hostPaths, managed policies mount"

    def r16() -> str:
        cms = _find(resources, "ConfigMap", "chromium-managed-policies")
        assert len(cms) == 1 and cms[0]["metadata"]["namespace"] == cfg.QA_NAMESPACE
        data = json.loads(cms[0]["data"]["policies.json"])
        expected = {
            "DeveloperToolsAvailability": 1,
            "MetricsReportingEnabled": False,
            "BackgroundModeEnabled": False,
        }
        assert data == expected, f"policies mismatch: {data}"
        return "managed policies JSON matches pinned keys/values"

    def r17() -> str:
        svcs = _find(resources, "Service", "chromium-headless")
        assert len(svcs) == 1 and svcs[0]["metadata"]["namespace"] == cfg.QA_NAMESPACE
        spec = svcs[0]["spec"]
        assert spec["clusterIP"] == "None"
        assert spec["publishNotReadyAddresses"] is True
        assert spec["selector"] == {"app": "qa-chromium"}
        assert spec["ports"] == [
            {"name": "selkies-https", "port": 3001, "targetPort": 3001, "protocol": "TCP"}
        ]
        return "headless Service chromium-headless 3001->3001"

    def r18() -> str:
        assert netpol["metadata"]["namespace"] == cfg.QA_NAMESPACE
        spec = netpol["spec"]
        assert spec["podSelector"] == {"matchLabels": {"app": "qa-chromium"}}
        assert spec["policyTypes"] == ["Ingress", "Egress"]
        assert spec["ingress"] == []
        egress = spec["egress"]
        assert len(egress) == 2, f"expected 2 egress rules, got {len(egress)}"
        dns = egress[0]
        assert dns["to"] == [
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
            }
        ]
        assert dns["ports"] == [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]
        pub = egress[1]
        block = pub["to"][0]["ipBlock"]
        assert block["cidr"] == "0.0.0.0/0"
        assert block["except"] == [
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "169.254.0.0/16", "100.64.0.0/10",
        ]
        assert [p["port"] for p in pub["ports"]] == [80, 443, 8545, 8546]
        assert all(p["protocol"] == "TCP" for p in pub["ports"])
        return "deny-all ingress + DNS + public 80/443/8545/8546 with private ranges excluded"

    def r19() -> str:
        pod_spec = dep["spec"]["template"]["spec"]
        assert len(pod_spec["containers"]) == 1
        assert not pod_spec.get("initContainers")
        assert llm_container["name"] == "llama-server"
        return "LLM pod has exactly one container (no proxy/sidecar/router)"

    def r20() -> str:
        c2 = make_cfg(root, {"GPU_COUNT": "2", "BOTS": "2", "SLOT_CTX": "65536"})
        res2 = manifests.build(c2)
        dep2 = _find(res2, "Deployment", c2.LLM_NAME)[0]
        cont2 = _container(dep2, "llama-server")
        a2 = cont2["args"]
        assert not guardrails.validate_args(a2, c2)
        assert _arg_value(a2, "--device") == "ROCm0,ROCm1"
        assert _arg_value(a2, "--tensor-split") == "1,1"
        assert _arg_value(a2, "--mmproj-device") == "ROCm1"
        assert cont2["resources"]["requests"]["amd.com/gpu"] == "2"
        assert cont2["resources"]["limits"]["amd.com/gpu"] == "2"
        assert _arg_value(a2, "--parallel") == "2"
        assert _arg_value(a2, "--ctx-size") == "131072"
        sts2 = _find(res2, "StatefulSet", "chromium")[0]
        assert sts2["spec"]["replicas"] == 2
        c3 = make_cfg(root, {"BROWSER_WIDTH": "1280", "BROWSER_HEIGHT": "800"})
        res3 = manifests.build(c3)
        ch3 = _container(_find(res3, "StatefulSet", "chromium")[0], "chromium")
        env3 = _env_map(ch3)
        assert env3["SELKIES_MANUAL_WIDTH"] == "1280" and env3["SELKIES_MANUAL_HEIGHT"] == "800"
        assert "--window-size=1280,800" in env3["CHROME_CLI"]
        c4 = make_cfg(root, {"LOCAL_APP_PORTS": "3000,5173,8545"})
        res4 = manifests.build(c4)
        np4 = _find(res4, "NetworkPolicy", "qa-chromium-isolation")[0]
        egress4 = np4["spec"]["egress"]
        assert len(egress4) == 3
        local = egress4[2]
        assert local["to"] == [{"ipBlock": {"cidr": f"{c4.HOST_LAN_IP}/32"}}]
        assert local["ports"] == [
            {"protocol": "TCP", "port": 3000},
            {"protocol": "TCP", "port": 5173},
            {"protocol": "TCP", "port": 8545},
        ]
        return "2-GPU/2-bot/64K variant, custom browser dims, and LOCAL_APP_PORTS egress derive cleanly"

    for cid, name, fn in [
        ("R-01", "namespaces PSAs + YAML round-trip", r01),
        ("R-02", "single LLM Deployment/container", r02),
        ("R-03", "resource inventory / no extra nodePorts or pool labels", r03),
        ("R-04", "LLM Service NodePort/selector", r04),
        ("R-05", "llama args pass guardrails + derived values", r05),
        ("R-06", "llama image pin + IPC_LOCK only", r06),
        ("R-07", "llama resources + P2P env", r07),
        ("R-08", "llama probes", r08),
        ("R-09", "llama volumes/strategy/no SA token", r09),
        ("R-10", "Chromium StatefulSet shape", r10),
        ("R-11", "Chromium securityContext", r11),
        ("R-12", "Chromium env + CHROME_CLI", r12),
        ("R-13", "Chromium exec probes", r13),
        ("R-14", "Chromium resources + seed-profile init", r14),
        ("R-15", "Chromium volumes/mounts", r15),
        ("R-16", "managed policies ConfigMap", r16),
        ("R-17", "headless Service", r17),
        ("R-18", "NetworkPolicy isolation rules", r18),
        ("R-19", "single LLM container", r19),
        ("R-20", "generic host variants", r20),
    ]:
        runner.run(cid, name, fn)

    # ---- Repo/hygiene/agent checks -------------------------------------
    def h01() -> str:
        hits: list[str] = []
        scanned = 0
        for path in _scan_files(root):
            rel = path.relative_to(root).as_posix()
            if rel in FORBIDDEN_SCAN_ALLOWLIST:
                continue
            text = _read_text(path)
            if text is None:
                continue
            scanned += 1
            for token in FORBIDDEN_TOKENS:
                if token in text:
                    hits.append(f"{rel}: {token}")
        assert not hits, "; ".join(hits[:8])
        return f"scanned {scanned} files, 0 forbidden tokens"

    def h02() -> str:
        targets = ["lib/manifests.py", "lib/guardrails.py"]
        literals = ["k8s-gpu-cluster", "30080", "9220", "3010", "ROCm3"]
        hits = []
        for rel in targets:
            text = (root / rel).read_text(encoding="utf-8")
            for lit in literals:
                if lit in text:
                    hits.append(f"{rel}: {lit}")
        assert not hits, "; ".join(hits)
        return "no hard-coded host paths/counts/ports/device names in manifests/guardrails"

    def load_template() -> dict[str, Any]:
        return parse_jsonc((root / "agent" / "opencode.jsonc").read_text(encoding="utf-8"))

    def h03() -> str:
        doc = load_template()
        assert doc.get("$schema") == "https://opencode.ai/config.json"
        assert doc.get("model") == "local-rocm/qwen4-35b-a3b"
        assert doc.get("default_agent") == "web3-visual-qa"
        provider = doc["providers"]["local-rocm"]
        assert provider["package"] == "@opencode/ai/providers/openai-compatible"
        assert provider["settings"]["baseURL"] == "http://127.0.0.1:30080/v1"
        assert provider["compatibility"]["reasoningField"] == "reasoning_content"
        model = provider["models"]["qwen4-35b-a3b"]
        caps = model["capabilities"]
        assert caps["tools"] is True
        assert caps["input"] == ["text", "image"] and caps["output"] == ["text"]
        assert caps["reasoning"]["supported"] is True
        assert caps["reasoning"]["effort"] == ["low", "high", "xhigh"]
        assert "medium" not in caps["reasoning"]["effort"]
        assert model["limit"] == {"context": 131072, "output": 32768}
        servers = doc["mcp"]["servers"]
        assert set(servers) == {"playwright", "chrome-devtools"}
        pw = servers["playwright"]
        assert pw["type"] == "local" and pw["codemode"] is False
        cmd = pw["command"]
        for item in ("@playwright/mcp@0.0.87", "--cdp-endpoint", "http://127.0.0.1:9220",
                     "--caps", "vision,pdf,devtools", "--ignore-https-errors",
                     "--grant-permissions",
                     "clipboard-read,clipboard-write,geolocation,notifications"):
            assert item in cmd, f"playwright command missing {item}"
        assert cmd[cmd.index("--cdp-endpoint") + 1] == "http://127.0.0.1:9220"
        assert cmd[cmd.index("--caps") + 1] == "vision,pdf,devtools"
        cd = servers["chrome-devtools"]
        assert cd["codemode"] is False
        ccmd = cd["command"]
        for item in ("chrome-devtools-mcp@1.16.0", "--browserUrl", "http://127.0.0.1:9220",
                     "--no-usage-statistics"):
            assert item in ccmd, f"chrome-devtools command missing {item}"
        assert ccmd[ccmd.index("--browserUrl") + 1] == "http://127.0.0.1:9220"
        assert "skills" not in doc
        assert "provider" not in doc
        assert all("@latest" not in str(v) for v in (cmd, ccmd)), "pin MCP package versions"

        def no_npm(obj: Any) -> None:
            if isinstance(obj, dict):
                assert "npm" not in obj, "legacy V1 key 'npm' present"
                for v in obj.values():
                    no_npm(v)
            elif isinstance(obj, list):
                for v in obj:
                    no_npm(v)

        no_npm(doc)
        assert set(doc["mcp"]) == {"servers"}
        defaults = _parse_env_lines((root / "config" / "defaults.env").read_text(encoding="utf-8"))
        cdp_default = f"http://127.0.0.1:{defaults['CDP_PORT_BASE']}"
        llm_default = f"http://127.0.0.1:{defaults['NODE_PORT']}/v1"
        assert provider["settings"]["baseURL"] == llm_default
        assert pw["command"][pw["command"].index("--cdp-endpoint") + 1] == cdp_default
        assert cd["command"][cd["command"].index("--browserUrl") + 1] == cdp_default
        return "V2 JSONC semantics correct; no skills array/V1 keys; template ports match config defaults"

    def h04() -> str:
        gi = (root / ".gitignore").read_text(encoding="utf-8")
        for entry in ("/config/host.env", "/.state/", "/.render/", "/.playwright-mcp/"):
            assert entry in gi.splitlines(), f".gitignore missing {entry}"
        if (root / ".git").exists():
            for rel in ("config/host.env", ".state/slots/qa-0",
                        ".render/manifests.yaml", ".playwright-mcp/page.yml"):
                rc = subprocess.run(
                    ["git", "-C", str(root), "check-ignore", "-q", rel], capture_output=True
                ).returncode
                assert rc == 0, f"{rel} is not ignored by git"
            for rel in ("config/host.env.example", "config/defaults.env", "config/README.md"):
                rc = subprocess.run(
                    ["git", "-C", str(root), "check-ignore", "-q", rel], capture_output=True
                ).returncode
                assert rc == 1, f"{rel} must not be ignored"
            return ".gitignore entries present; git check-ignore rules verified"
        return ".gitignore entries present (git repo not initialized yet; check-ignore skipped)"

    def h05() -> str:
        bb = root / "bin" / "bb.py"
        assert bb.exists() and os.access(bb, os.X_OK), "bin/bb.py is missing or not executable"
        comp = subprocess.run(
            [sys.executable, "-m", "compileall", "-q", "bin/bb.py", "lib", "tests"],
            cwd=str(root), capture_output=True, text=True, timeout=60,
        )
        assert comp.returncode == 0, f"compileall failed: {comp.stdout}{comp.stderr}"
        bad: list[str] = []
        for path in root.rglob("*"):
            rel_parts = path.relative_to(root).parts
            if any(p in {".state", ".render", ".git", ".playwright-mcp"} for p in rel_parts):
                continue
            if path.is_file() and (
                path.name == "Makefile"
                or path.name == "kustomization.yaml"
                or path.suffix == ".sh"
            ):
                bad.append(path.relative_to(root).as_posix())
        assert not bad, f"forbidden tooling files present: {bad}"
        return "bin/bb.py executable; compileall clean; no shell scripts/Makefile/kustomization"

    def h06() -> str:
        key = "c3ludGhldGljLWRlci1ibG9iLWZvci1leHRpZC1rbm93bi1hbnN3ZXI="
        # Independent expected value (computed externally from sha256(DER) first
        # 32 hex chars mapped 0-9a-f -> a-p).
        expected = "ancgdkhaicklmgcgnmcmokdndmnffomk"
        got = extid.extension_id_from_key(key)
        assert got == expected, f"expected {expected}, got {got}"
        return f"known-answer extension ID matches: {got}"

    def h07() -> str:
        deprecated = {"temperature", "top_p", "prompt", "permission", "tools", "disable", "maxSteps"}
        allowed_perms = {"allow", "deny"}
        primary_path = root / "agent" / ".opencode" / "agents" / "web3-visual-qa.md"
        sub_path = root / "agent" / ".opencode" / "agents" / "perf-debugger.md"
        pfm, pbody = _parse_frontmatter(primary_path)
        sfm, sbody = _parse_frontmatter(sub_path)
        for label, fm in (("primary", pfm), ("subagent", sfm)):
            bad = deprecated & set(fm)
            assert not bad, f"{label} has deprecated V1 fields: {bad}"
            assert isinstance(fm.get("description"), str) and fm["description"].strip()
            assert isinstance(fm.get("steps"), int) and not isinstance(fm["steps"], bool)
            assert re.fullmatch(r"local-rocm/qwen4-35b-a3b#[a-z]+", str(fm.get("model", "")))
            perms = fm.get("permissions")
            assert isinstance(perms, list) and perms
            for rule in perms:
                assert set(rule) == {"action", "resource", "effect"}, f"bad rule {rule}"
                assert rule["effect"] in allowed_perms, f"bad effect {rule}"
        assert pfm["mode"] == "primary" and pfm["model"] == "local-rocm/qwen4-35b-a3b#low"
        assert pfm["steps"] == 50
        assert sfm["mode"] == "subagent" and sfm["model"] == "local-rocm/qwen4-35b-a3b#low"
        assert sfm["steps"] == 25

        def has(perms: list[dict], action: str, effect: str, resource: str | None = None) -> int:
            for idx, rule in enumerate(perms):
                if rule["action"] == action and rule["effect"] == effect and (
                    resource is None or rule["resource"] == resource
                ):
                    return idx
            raise AssertionError(f"missing rule {action}/{effect}/{resource}")

        pper, sper = pfm["permissions"], sfm["permissions"]
        for action in ("edit", "shell", "chrome-devtools_*"):
            has(pper, action, "deny")
        deny_all_idx = has(pper, "subagent", "deny", "*")
        allow_idx = has(pper, "subagent", "allow", "perf-debugger")
        assert deny_all_idx < allow_idx, "deny subagent * must precede allow perf-debugger"
        for action in ("edit", "shell", "playwright_*"):
            has(sper, action, "deny")
        has(sper, "subagent", "deny", "*")
        allow_idx = has(sper, "chrome-devtools_*", "allow")
        assert allow_idx > has(sper, "playwright_*", "deny")
        has(sper, "read", "allow", "*")
        for phrase in ("web3-wallet-mv3", "perf-debugger", "HUMAN_TAKEOVER_REQUIRED",
                       "## Verdict", "## Reproduction Steps", "## Evidence"):
            assert phrase in pbody, f"primary body missing {phrase!r}"
        for phrase in ("## Metrics", "## Findings", "## Root Cause", "## Recommendations"):
            assert phrase in sbody, f"subagent body missing {phrase!r}"
        return "both agent files have valid V2 frontmatter, ordered permissions and structured bodies"

    def h08() -> str:
        skill_dir = root / "agent" / ".opencode" / "skills" / "web3-wallet-mv3"
        assert skill_dir.is_dir()
        assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", skill_dir.name)
        sfm, sbody = _parse_frontmatter(skill_dir / "SKILL.md")
        assert isinstance(sfm.get("name"), str) and sfm["name"].strip()
        desc = str(sfm.get("description", ""))
        assert "Use when" in desc and "wallet" in desc.lower() and "MetaMask" in desc
        low = sbody.lower()
        for phrase in ("browser_tabs", "chrome-extension://", "chainid", "metaMask".lower(),
                       "re-lock", "./bin/bb.py fleet reset"):
            assert phrase in low, f"skill body missing {phrase!r}"
        assert "mainnet" in low and ("reject" in low or "refuse" in low)
        agents = (root / "agent" / "AGENTS.md").read_text(encoding="utf-8")
        alow = agents.lower()
        for phrase in ("accessibility tree first", "4 screenshots", "testnet-only",
                       "human_takeover_required", "https://127.0.0.1:301",
                       "playwright_*", "chrome-devtools_*"):
            assert phrase in alow, f"AGENTS.md missing {phrase!r}"
        return "skill frontmatter/playbook phrases and AGENTS.md contract checks pass"

    def h09() -> str:
        for overrides in (
            {"GPU_COUNT": "2", "BOTS": "2", "SLOT_CTX": "65536"},
            {"BOTS": "1"},
            {"BOTS": "8"},
        ):
            vcfg = make_cfg(root, overrides)
            probs = guardrails.validate_args(guardrails.build_args(vcfg), vcfg)
            assert not probs, f"variant {overrides} rejected: {probs}"
        bad_mutations = [
            (["--parallel", "8"], "8"),
            (["--ctx-size", "262144"], "262144"),
            (["--device", "ROCm0,ROCm1,ROCm2"], "ROCm0,ROCm1,ROCm2"),
            (["--tensor-split", "2,1,1,1"], "2,1,1,1"),
            (["--threads", "16"], "16"),
        ]
        for (flag, newval), _ in bad_mutations:
            mutated = list(args)
            idx = mutated.index(flag)
            mutated[idx + 1] = newval
            assert guardrails.validate_args(mutated, cfg), f"mutation {flag}={newval} not rejected"
        return "3 generic variants accepted; mismatched derivations rejected"

    def h10() -> str:
        files = ["README.md", "config/README.md"]
        for rel in files:
            p = root / rel
            assert p.is_file() and p.stat().st_size > 0, f"missing/empty {rel}"
        readme = (root / "README.md").read_text(encoding="utf-8")
        for phrase in ("./bin/bb.py init-host", "./bin/bb.py config", "./bin/bb.py deploy",
                       "./bin/bb.py up", "./bin/bb.py test",
                       "30080", "9220", "3010", "config/README.md",
                       "opencode --standalone debug agents", "#high"):
            assert phrase in readme, f"README missing {phrase!r}"
        cre = (root / "config" / "README.md").read_text(encoding="utf-8")
        for phrase in ("defaults.env", "host.env", "GPU_COUNT",
                       "HOST_DATA_ROOT", "HOST_LAN_IP", "LOCAL_APP_PORTS",
                       "GPU_COUNT=2", "BOTS=2", "SLOT_CTX=65536", "## Derivation"):
            assert phrase in cre, f"config/README.md missing {phrase!r}"
        assert "gitignore" in cre.lower()
        return "README and config guide present with required sections and links"

    def h11() -> str:
        # Assemble detector literals dynamically so this checker does not match itself.
        secret_header = "PRIVATE " + "KEY"
        hex_re = re.compile("0" + "x[0-9a-fA-F]{64}")
        hits = []
        for path in _scan_files(root):
            text = _read_text(path)
            if text is None:
                continue
            if secret_header in text or hex_re.search(text):
                hits.append(path.relative_to(root).as_posix())
        assert not hits, f"possible secret material in: {hits}"
        return "no private key blocks or 32-byte hex secrets in tracked text files"

    def h12() -> str:
        with tempfile.TemporaryDirectory() as td:
            fixture = Path(td)
            (fixture / "bin").mkdir()
            shutil.copytree(root / "config", fixture / "config")
            (fixture / "config" / "host.env").unlink(missing_ok=True)
            shutil.copy2(root / "bin" / "bb.py", fixture / "bin" / "bb.py")
            os.chmod(fixture / "bin" / "bb.py", 0o755)
            shutil.copytree(
                root / "lib", fixture / "lib",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            shutil.copytree(
                root / "agent", fixture / "agent",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            env = dict(os.environ)
            env.pop("BB_FAKE", None)
            r1 = subprocess.run(
                [str(fixture / "bin" / "bb.py"), "config"], cwd=str(fixture),
                capture_output=True, text=True, timeout=30, env=env,
            )
            assert r1.returncode == 0, f"bin/bb.py config failed: {r1.stderr}"
            assert "Next: ./bin/bb.py init-host" in r1.stderr, r1.stderr
            out = r1.stdout
            for phrase in ("GPU_DEVICES=ROCm0,ROCm1,ROCm2,ROCm3", "TENSOR_SPLIT=1,1,1,1",
                           "SLOTS=4", "LLM_URL=http://127.0.0.1:30080/v1", "## Sources",
                           "slot 0:", "cdp=http://127.0.0.1:9220"):
                assert phrase in out, f"bin/bb.py config output missing {phrase!r}"
            r2 = subprocess.run(
                [str(fixture / "bin" / "bb.py"), "slots"], cwd=str(fixture),
                capture_output=True, text=True, timeout=30, env=env,
            )
            assert r2.returncode == 0, f"bin/bb.py slots failed: {r2.stderr}"
            assert (fixture / ".state" / "slots" / "qa-0" / "opencode.jsonc").is_file()
        return "fresh-clone fixture (no host.env): config + slots exit 0"

    for cid, name, fn in [
        ("H-01", "forbidden-token scan", h01),
        ("H-02", "no hard-coded host constants in manifests/guardrails", h02),
        ("H-03", "opencode.jsonc V2 semantics", h03),
        ("H-04", "gitignore rules + git check-ignore", h04),
        ("H-05", "entrypoint/compile/no forbidden tooling", h05),
        ("H-06", "extension ID known-answer", h06),
        ("H-07", "agent V2 frontmatter/permissions/prompts", h07),
        ("H-08", "wallet skill + AGENTS.md contract", h08),
        ("H-09", "generic variants guardrails", h09),
        ("H-10", "README/config completeness", h10),
        ("H-11", "no secret material", h11),
        ("H-12", "offline CLI on fresh-clone fixture", h12),
    ]:
        runner.run(cid, name, fn)

    return runner.passed, runner.failed


def _parse_env_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def run_static_suite(root: Path) -> int:
    total_pass = 0
    total_fail = 0

    unit = subprocess.run(
        [sys.executable, "-m", "unittest", "tests.test_guardrails"],
        cwd=str(root), capture_output=True, text=True, timeout=180,
    )
    if unit.returncode == 0:
        total_pass += 1
        summary = [ln for ln in unit.stderr.splitlines() if ln.startswith("Ran ")]
        print(f"PASS unit-tests — {'; '.join(summary) or 'unittest ok'}")
    else:
        total_fail += 1
        print("FAIL unit-tests — unittest modules failed")
        print(unit.stdout)
        print(unit.stderr)

    passed, failed = run_static_checks(root)
    total_pass += passed
    total_fail += failed

    env = dict(os.environ)
    for label, argv in (
        ("cli-config", [str(root / "bin" / "bb.py"), "config"]),
    ):
        try:
            proc = subprocess.run(
                argv, cwd=str(root), capture_output=True, text=True, timeout=120, env=env
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            proc = None
            detail = str(exc)
        else:
            detail = (proc.stderr.strip() or proc.stdout.strip())[-400:]
        if proc is not None and proc.returncode == 0:
            total_pass += 1
            print(f"PASS {label} — exit 0")
        else:
            total_fail += 1
            code = proc.returncode if proc is not None else "?"
            print(f"FAIL {label} — exit {code}: {detail}")

    print(f"static summary: {total_pass} PASS, {total_fail} FAIL")
    return 0 if total_fail == 0 else 1
