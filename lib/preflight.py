"""Read-only preflight gate for the host and deployment configuration.

Prints ``PASS|WARN|FAIL <name> — <detail>`` lines and returns an exit code:
0 when there is no FAIL (and no WARN with --strict), 1 otherwise, 2 on setup
errors. Live commands reuse the same derived Config as preflight.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from lib import extid, gpuclock


class Reporter:
    def __init__(self, strict: bool = False) -> None:
        self.strict = strict
        self.counts = {"PASS": 0, "WARN": 0, "FAIL": 0}

    def add(self, status: str, name: str, detail: str) -> None:
        self.counts[status] = self.counts.get(status, 0) + 1
        print(f"{status} {name} — {detail}")

    def code(self) -> int:
        if self.counts["FAIL"] > 0:
            return 1
        if self.strict and self.counts["WARN"] > 0:
            return 1
        return 0

    def summary(self) -> str:
        return (
            f"preflight summary: {self.counts['PASS']} PASS, "
            f"{self.counts['WARN']} WARN, {self.counts['FAIL']} FAIL"
        )


def _kubectl(args: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["kubectl"] + args, capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _kubectl_json(args: list[str], timeout: float = 15.0) -> Any:
    proc = _kubectl(args, timeout=timeout)
    if proc is None or proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def _mem_bytes(quantity: Any) -> float | None:
    if quantity is None:
        return None
    text = str(quantity)
    units = {
        "Ki": 1024,
        "Mi": 1024**2,
        "Gi": 1024**3,
        "Ti": 1024**4,
        "K": 1000,
        "M": 1000**2,
        "G": 1000**3,
        "T": 1000**4,
    }
    match = re.fullmatch(r"([0-9.]+)([A-Za-z]+)?", text)
    if not match:
        return None
    value = float(match.group(1))
    suffix = match.group(2) or ""
    return value * units.get(suffix, 1)


def _cpu_millis(quantity: Any) -> float | None:
    if quantity is None:
        return None
    text = str(quantity)
    match = re.fullmatch(r"([0-9.]+)(m)?", text)
    if not match:
        return None
    value = float(match.group(1))
    return value if match.group(2) else value * 1000.0


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def _fleet_supervisor_alive(root: Path, slot: int) -> bool:
    pf = root / ".state" / "fleet" / f"slot-{slot}.pid"
    if not pf.exists():
        return False
    try:
        pid = int(pf.read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return False
    return "_fleet-supervise" in cmdline and str(slot) in cmdline


def run(cfg: Any, strict: bool = False) -> int:
    rep = Reporter(strict=strict)

    # 1. kubectl + node Ready + InternalIP.
    nodes = _kubectl_json(["get", "nodes", "-o", "json"])
    node: dict[str, Any] = {}
    node_ip = ""
    if not nodes or not nodes.get("items"):
        rep.add("FAIL", "cluster", "kubectl cannot reach the cluster or no nodes found")
    else:
        node = nodes["items"][0]
        ready = any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in node.get("status", {}).get("conditions", [])
        )
        for addr in node.get("status", {}).get("addresses", []):
            if addr.get("type") == "InternalIP":
                node_ip = addr.get("address", "")
                break
        if ready:
            rep.add(
                "PASS",
                "cluster",
                f"node {node.get('metadata', {}).get('name')} Ready, InternalIP={node_ip or '?'}",
            )
        else:
            rep.add("FAIL", "cluster", "node is not Ready")

    # 2. GPU allocatable count vs GPU_COUNT.
    alloc = node.get("status", {}).get("allocatable", {}) if node else {}
    gpu_raw = alloc.get("amd.com/gpu")
    if gpu_raw is not None:
        try:
            alloc_gpus = int(gpu_raw)
        except (TypeError, ValueError):
            alloc_gpus = -1
        if alloc_gpus == cfg.GPU_COUNT:
            rep.add(
                "PASS",
                "gpus",
                f"allocatable amd.com/gpu={alloc_gpus} equals GPU_COUNT={cfg.GPU_COUNT}",
            )
        else:
            rep.add(
                "FAIL",
                "gpus",
                f"allocatable amd.com/gpu={alloc_gpus} != GPU_COUNT={cfg.GPU_COUNT}; "
                "run ./bb init-host --force (all available GPUs must be used)",
            )
    else:
        if Path("/dev/kfd").exists() and list(Path("/dev/dri").glob("renderD*")):
            rep.add(
                "WARN",
                "gpus",
                "amd.com/gpu not advertised by a device plugin; raw /dev/kfd + /dev/dri present "
                "but raw-device mode is not configured in manifests",
            )
        else:
            rep.add("FAIL", "gpus", "no amd.com/gpu allocatable resource and no /dev/kfd device")

    # 3. No other pods requesting GPUs.
    pods = _kubectl_json(["get", "pods", "-A", "-o", "json"]) or {"items": []}
    other_gpu_pods: list[str] = []
    for pod in pods.get("items", []):
        ns = pod.get("metadata", {}).get("namespace", "")
        name = pod.get("metadata", {}).get("name", "")
        labels = pod.get("metadata", {}).get("labels", {}) or {}
        if ns == cfg.LLM_NAMESPACE and labels.get("app") == cfg.LLM_NAME:
            continue
        phase = pod.get("status", {}).get("phase", "")
        if phase in ("Succeeded", "Failed"):
            continue
        uses_gpu = False
        for container in (
            pod.get("spec", {}).get("containers", [])
            + pod.get("spec", {}).get("initContainers", [])
        ):
            res = container.get("resources", {}) or {}
            for section in ("requests", "limits"):
                if (res.get(section) or {}).get("amd.com/gpu"):
                    uses_gpu = True
        if uses_gpu:
            other_gpu_pods.append(f"{ns}/{name}")
    if other_gpu_pods:
        rep.add("FAIL", "gpu-pods", f"other pods request GPUs: {', '.join(other_gpu_pods)}")
    else:
        rep.add("PASS", "gpu-pods", "no other pods requesting amd.com/gpu")

    # 4. NodePort claim.
    services = _kubectl_json(["get", "svc", "-A", "-o", "json"]) or {"items": []}
    conflict = None
    ours = False
    for svc in services.get("items", []):
        ns = svc.get("metadata", {}).get("namespace", "")
        name = svc.get("metadata", {}).get("name", "")
        for port in svc.get("spec", {}).get("ports", []):
            if port.get("nodePort") == cfg.NODE_PORT:
                if ns == cfg.LLM_NAMESPACE and name == cfg.LLM_NAME:
                    ours = True
                else:
                    conflict = f"{ns}/{name}"
    if conflict:
        rep.add("FAIL", "nodeport", f"NodePort {cfg.NODE_PORT} already claimed by {conflict}")
    elif ours:
        rep.add("PASS", "nodeport", f"NodePort {cfg.NODE_PORT} owned by our service")
    else:
        rep.add("PASS", "nodeport", f"NodePort {cfg.NODE_PORT} free")

    # 5. LAN IP / LOCAL_APP_PORTS.
    try:
        ipaddress.IPv4Address(cfg.HOST_LAN_IP)
        ip_valid = True
    except ValueError:
        ip_valid = False
    if cfg.local_app_ports:
        if not ip_valid:
            rep.add("FAIL", "lan-ip", f"HOST_LAN_IP invalid: {cfg.HOST_LAN_IP!r}")
        elif node_ip and cfg.HOST_LAN_IP != node_ip:
            rep.add(
                "WARN",
                "lan-ip",
                f"HOST_LAN_IP={cfg.HOST_LAN_IP} differs from node InternalIP={node_ip} "
                f"(LOCAL_APP_PORTS={cfg.LOCAL_APP_PORTS})",
            )
        else:
            rep.add(
                "PASS",
                "lan-ip",
                f"HOST_LAN_IP={cfg.HOST_LAN_IP} matches node, LOCAL_APP_PORTS={cfg.LOCAL_APP_PORTS}",
            )
    else:
        rep.add(
            "PASS" if ip_valid else "FAIL",
            "lan-ip",
            f"HOST_LAN_IP={cfg.HOST_LAN_IP}; LOCAL_APP_PORTS unset (full isolation egress)",
        )

    # 6. Node resources (informational fit check).
    cpu_alloc = _cpu_millis(alloc.get("cpu"))
    mem_alloc = _mem_bytes(alloc.get("memory"))
    if cpu_alloc and mem_alloc:
        need_cpu = 8000 + cfg.BOTS * 500
        need_mem = 40 * 1024**3 + cfg.BOTS * 1024**3
        fits = need_cpu <= cpu_alloc and need_mem <= mem_alloc
        detail = (
            f"allocatable cpu={alloc.get('cpu')} memory={alloc.get('memory')}; "
            f"requests need cpu={need_cpu / 1000:.1f} memory={need_mem / 1024**3:.0f}Gi"
        )
        rep.add("PASS" if fits else "WARN", "node-resources", detail)
    else:
        rep.add("WARN", "node-resources", "could not read node allocatable cpu/memory")

    # 7. CNI NetworkPolicy support.
    labels = node.get("metadata", {}).get("labels", {}) if node else {}
    annotations = node.get("metadata", {}).get("annotations", {}) if node else {}
    if labels.get("node.kubernetes.io/instance-type") == "k3s" or "k3s.io/hostname" in annotations:
        rep.add("PASS", "cni", "k3s detected (bundled kube-router enforces NetworkPolicy)")
    else:
        cmd_pods = _kubectl_json(["get", "pods", "-n", "kube-system", "-o", "json"]) or {"items": []}
        names = " ".join(
            pod.get("metadata", {}).get("name", "") for pod in cmd_pods.get("items", [])
        ).lower()
        if any(k in names for k in ("calico", "cilium", "antrea")):
            rep.add("PASS", "cni", "policy-capable CNI detected in kube-system")
        else:
            rep.add(
                "WARN",
                "cni",
                "could not confirm a NetworkPolicy-enforcing CNI; isolation tests may fail",
            )

    # 8. Model files.
    problems: list[str] = []
    sizes: list[str] = []
    checks = [
        (cfg.MODEL_SHARD1_HOST_PATH, 40_000_000_000, "shard1"),
        (cfg.MMPROJ_HOST_PATH, 900_000_000, "mmproj"),
    ]
    if cfg.MODEL_SHARD2_HOST_PATH:
        checks.insert(1, (cfg.MODEL_SHARD2_HOST_PATH, 21_000_000_000, "shard2"))
    for path_str, min_size, label in checks:
        p = Path(path_str)
        if not p.exists():
            problems.append(f"{label} missing: {p}")
        else:
            size = p.stat().st_size
            sizes.append(f"{label}={size / 1e9:.2f}GB")
            if size < min_size:
                problems.append(f"{label} too small ({size} < {min_size}): {p}")
    if problems:
        rep.add("FAIL", "model", "; ".join(problems) + " — run ./bb models download")
    else:
        rep.add("PASS", "model", f"{', '.join(sizes)} under {cfg.HOST_MODEL_DIR}")

    # 9. Extensions + lock.
    missing_ext = [
        w for w in cfg.wallets if not (Path(cfg.EXT_ROOT) / w / "manifest.json").is_file()
    ]
    lock_path = Path(cfg.EXT_LOCK_PATH)
    if missing_ext or not lock_path.is_file():
        rep.add(
            "WARN",
            "extensions",
            f"operator input absent: missing lock {lock_path} or manifests for {missing_ext}; "
            "wallet tests will SKIP until supplied and verified",
        )
    else:
        rows = extid.verify_extensions(cfg.EXT_ROOT, cfg.wallets)
        failed = [r for r in rows if r["status"] != "PASS"]
        if failed:
            rep.add(
                "FAIL",
                "extensions",
                "; ".join(f"{r['wallet']}: {r['detail']}" for r in failed),
            )
        else:
            rep.add("PASS", "extensions", f"{len(rows)} extension(s) verified against lock")

    # 10. Golden profile.
    golden = Path(cfg.GOLDEN_ROOT)
    if golden.is_dir() and any(golden.iterdir()):
        rep.add("PASS", "golden-profile", f"{golden} non-empty")
    else:
        rep.add(
            "WARN",
            "golden-profile",
            f"{golden} missing/empty (optional operator-provided testnet-only profile)",
        )

    # 11. Host slot ports free or owned by fleet supervisors.
    occupied: list[str] = []
    owned: list[str] = []
    for s in cfg.slots:
        for port in (s["cdp_port"], s["gui_port"]):
            if _port_open(port):
                if _fleet_supervisor_alive(Path(cfg.meta["repo_root"]), s["slot"]):
                    owned.append(str(port))
                else:
                    occupied.append(f"{port}")
    if occupied:
        rep.add("FAIL", "slot-ports", f"ports in use by unknown processes: {', '.join(occupied)}")
    elif owned:
        rep.add("PASS", "slot-ports", f"slot ports owned by running fleet supervisors ({len(owned)})")
    else:
        rep.add(
            "PASS",
            "slot-ports",
            f"all slot ports free ({cfg.CDP_PORT_BASE}..{cfg.CDP_PORT_BASE + cfg.BOTS - 1}, "
            f"{cfg.GUI_PORT_BASE}..{cfg.GUI_PORT_BASE + cfg.BOTS - 1})",
        )

    # 12. Tools.
    kubectl_ok = shutil.which("kubectl") is not None
    rep.add(
        "PASS" if kubectl_ok else "FAIL",
        "tool-kubectl",
        shutil.which("kubectl") or "kubectl not found",
    )
    hf_tool = shutil.which("hf") or shutil.which("huggingface-cli")
    rep.add(
        "PASS" if hf_tool else "WARN",
        "tool-hf",
        hf_tool or "neither hf nor huggingface-cli found (needed for ./bb models download)",
    )
    node_bin = shutil.which("node")
    node_ok = False
    node_detail = "node not found (CDP probe tests will SKIP)"
    if node_bin:
        try:
            ver = subprocess.run(
                [node_bin, "--version"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
            major = int(ver.lstrip("v").split(".")[0]) if ver.startswith("v") else 0
            node_ok = major >= 22
            node_detail = f"{node_bin} {ver}" + ("" if node_ok else " (<22, optional probe needs >=22)")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            node_detail = f"{node_bin} (version unreadable)"
    rep.add("PASS" if node_ok else "WARN", "tool-node", node_detail)
    opencode_bin = shutil.which("opencode")
    if opencode_bin:
        try:
            ver = subprocess.run(
                [opencode_bin, "--version"], capture_output=True, text=True, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            ver = "version unknown"
        rep.add("PASS", "tool-opencode", f"{opencode_bin} {ver}")
    else:
        rep.add("WARN", "tool-opencode", "opencode not found (OpenCode suite will SKIP)")

    # 13. GPU clocks (never fail).
    cards = gpuclock.read_all()
    if not cards:
        rep.add("WARN", "gpu-clocks", "no AMD GPU sysfs entries found")
    else:
        not_high = [str(c["card"]) for c in cards if c["dpm_level"] != "high"]
        detail = "; ".join(
            f"{c['card']} dpm={c['dpm_level']} sclk={c['active_sclk_mhz']}/{c['max_sclk_mhz']}MHz"
            for c in cards
        )
        if not_high:
            rep.add(
                "WARN",
                "gpu-clocks",
                f"DPM != high on {', '.join(not_high)} ({detail}); consider sudo ./bb gpu-clock high",
            )
        else:
            rep.add("PASS", "gpu-clocks", detail)

    print(rep.summary())
    return rep.code()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(0)
