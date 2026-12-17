"""Host-side fleet operations: port-forward supervisor, status, reset, slot runtime dirs.

Each slot owns one detached supervisor process (its own process group) that
runs ``kubectl port-forward`` for the slot's Chromium pod and reconnects when
the pod is replaced. Runtime state lives under ``.state/fleet/``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SLOT_POD_PORT_CDP = 9222
SLOT_POD_PORT_GUI = 3001
SLOT_POD_PORT_QA = 9400
DEFAULT_TEMPLATE_CDP = "http://127.0.0.1:9220"
DEFAULT_TEMPLATE_LLM = "http://127.0.0.1:30080/v1"


def fleet_dir(root: Path) -> Path:
    return root / ".state" / "fleet"


def pid_file(root: Path, slot: int) -> Path:
    return fleet_dir(root) / f"slot-{slot}.pid"


def log_file(root: Path, slot: int) -> Path:
    return fleet_dir(root) / f"slot-{slot}.log"


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_port_closed(port: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _port_open(port, timeout=0.2):
            return True
        time.sleep(0.2)
    return not _port_open(port, timeout=0.2)


def _http_get(url: str, timeout: float = 2.0, insecure_tls: bool = False) -> tuple[int | None, str]:
    ctx = None
    if url.startswith("https://"):
        ctx = ssl._create_unverified_context()
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
            return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception as exc:  # noqa: BLE001 - reachability probe
        return None, str(exc)


def cdp_ready(port: int, timeout: float = 1.5) -> bool:
    code, body = _http_get(f"http://127.0.0.1:{port}/json/version", timeout=timeout)
    if code != 200:
        return False
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and "webSocketDebuggerUrl" in data


def gui_ready(port: int, timeout: float = 2.5) -> bool:
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(f"https://127.0.0.1:{port}/", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return 200 <= resp.status < 400
    except urllib.error.HTTPError as exc:
        return 200 <= exc.code < 400
    except Exception:  # noqa: BLE001
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            fields = stat.read_text().split()
            if len(fields) > 2 and fields[2] == "Z":
                return False
        except OSError:
            pass
    return True


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]


def _is_our_supervisor(pid: int, root: Path, slot: int) -> bool:
    args = _cmdline(pid)
    if not args:
        return False
    joined = " ".join(args)
    script = Path(args[1]).name if len(args) > 1 else ""
    return (
        "_fleet-supervise" in args
        and str(slot) in args
        and script in ("bb", "bb.py")
        and str(root) in joined
    )


def _find_supervisor_pids(root: Path, slots: list[int]) -> list[int]:
    """Find any live fleet supervisors for this repo, even without pid files."""
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        if any(_is_our_supervisor(pid, root, slot) for slot in slots):
            found.append(pid)
    return found


def _decode_kubectl_port_forward_pids(cfg: Any, slots: list[int]) -> list[int]:
    """Find orphan kubectl port-forward processes for our slot pods."""
    pods = {f"pod/chromium-{i}" for i in slots}
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        args = _cmdline(pid)
        if not args:
            continue
        if "port-forward" not in args:
            continue
        if cfg.QA_NAMESPACE not in args:
            continue
        if any(arg in pods for arg in args):
            found.append(pid)
    return found


def _terminate_process_group(pid: int, timeout: float = 4.0) -> None:
    def _send(sig: int) -> None:
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, sig)
            except OSError:
                pass

    _send(signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    if _pid_alive(pid):
        _send(signal.SIGKILL)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)


def _terminate_pid(pid: int, timeout: float = 3.0) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def supervise_slot(cfg: Any, slot: int) -> int:
    """Foreground supervisor loop for one slot (invoked by ``bin/bb.py fleet _fleet-supervise``)."""
    info = cfg.slots[slot]
    cmd = [
        "kubectl",
        "port-forward",
        "-n",
        cfg.QA_NAMESPACE,
        "--address",
        "127.0.0.1",
        f"pod/{info['pod']}",
        f"{info['cdp_port']}:{SLOT_POD_PORT_CDP}",
        f"{info['gui_port']}:{SLOT_POD_PORT_GUI}",
        f"{SLOT_POD_PORT_QA + slot}:{SLOT_POD_PORT_QA}",
    ]
    stop = {"flag": False}

    def _handle(signum: int, _frame: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    while not stop["flag"]:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"{stamp} slot {slot}: starting {' '.join(cmd)}", flush=True)
        proc = subprocess.Popen(cmd, stdout=sys.stdout, stderr=sys.stderr, stdin=subprocess.DEVNULL)
        while proc.poll() is None and not stop["flag"]:
            time.sleep(0.2)
        if stop["flag"]:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            print(f"slot {slot}: supervisor stopped", flush=True)
            return 0
        print(f"slot {slot}: kubectl exited with {proc.returncode}; retrying in 1s", flush=True)
        end = time.monotonic() + 1.0
        while time.monotonic() < end and not stop["flag"]:
            time.sleep(0.1)
    return 0


def _slot_ready(slot_info: dict[str, Any], timeout: float = 1.0) -> bool:
    return (
        cdp_ready(slot_info["cdp_port"], timeout=timeout)
        and gui_ready(slot_info["gui_port"], timeout=max(timeout, 2.0))
    )


def up(cfg: Any, root: Path, wait_seconds: float = 45.0) -> int:
    state = fleet_dir(root)
    state.mkdir(parents=True, exist_ok=True)
    bb_path = root / "bin" / "bb.py"
    for slot_info in cfg.slots:
        slot = slot_info["slot"]
        pf = pid_file(root, slot)
        old_pid = 0
        alive = False
        if pf.exists():
            try:
                old_pid = int(pf.read_text().strip())
            except (OSError, ValueError):
                old_pid = 0
            alive = old_pid > 0 and _is_our_supervisor(old_pid, root, slot)
        if alive and _slot_ready(slot_info):
            print(f"slot {slot}: supervisor pid={old_pid} already healthy; leaving running")
            continue
        if alive:
            _terminate_process_group(old_pid)
        pf.unlink(missing_ok=True)
        for orphan in _decode_kubectl_port_forward_pids(cfg, [slot]):
            _terminate_pid(orphan)
        with log_file(root, slot).open("ab") as log_fh:
            proc = subprocess.Popen(
                [sys.executable, str(bb_path), "fleet", "_fleet-supervise", str(slot)],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        pf.write_text(f"{proc.pid}\n", encoding="utf-8")

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if all(_slot_ready(s) for s in cfg.slots):
            break
        time.sleep(0.4)

    ok_all = True
    for s in cfg.slots:
        ready = _slot_ready(s)
        ok_all = ok_all and ready
        print(
            f"slot {s['slot']}: pod={s['pod']} cdp={s['cdp_url']} gui={s['gui_url']} "
            f"slot_dir={s['slot_dir']} ready={'yes' if ready else 'NO'}"
        )
    if not ok_all:
        print(
            "fleet up: one or more CDP/GUI endpoints did not become ready "
            f"within {int(wait_seconds)}s (see {state}/slot-*.log)",
            file=sys.stderr,
        )
        return 1
    return 0


def down(cfg: Any, root: Path) -> int:
    state = fleet_dir(root)
    stopped: list[int] = []
    for s in cfg.slots:
        slot = s["slot"]
        pf = pid_file(root, slot)
        if pf.exists():
            try:
                pid = int(pf.read_text().strip())
            except (OSError, ValueError):
                pid = 0
            if pid > 0 and _is_our_supervisor(pid, root, slot):
                _terminate_process_group(pid)
                stopped.append(slot)
            pf.unlink(missing_ok=True)
    # Clean up any orphan supervisors (e.g. pid files lost by `just clean`)
    # and their kubectl port-forward children, then any stray forwards.
    all_slots = [s["slot"] for s in cfg.slots]
    for _ in range(3):
        strays = _find_supervisor_pids(root, all_slots)
        if not strays:
            break
        for pid in strays:
            _terminate_process_group(pid)
        time.sleep(0.3)
    for _ in range(3):
        orphans = _decode_kubectl_port_forward_pids(cfg, all_slots)
        if not orphans:
            break
        for pid in orphans:
            _terminate_pid(pid)
        time.sleep(0.3)
    ports = [p for s in cfg.slots for p in (s["cdp_port"], s["gui_port"])]
    still_open = []
    for port in ports:
        if not _wait_port_closed(port, timeout=8.0 if not still_open else 0.1):
            still_open.append(port)
    remaining = _decode_kubectl_port_forward_pids(cfg, all_slots)
    print(f"fleet down: stopped supervisors {stopped or 'none'}; orphan processes: {len(remaining)}")
    if still_open:
        print(f"fleet down: ports still listening: {still_open}", file=sys.stderr)
    if remaining:
        print(f"fleet down: orphan pids still present: {remaining}", file=sys.stderr)
    return 1 if (still_open or remaining) else 0


def _pod_status(cfg: Any) -> dict[str, dict[str, Any]]:
    cmd = [
        "kubectl", "get", "pods", "-n", cfg.QA_NAMESPACE,
        "-l", "app=qa-chromium", "-o", "json", "--request-timeout=8s",
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if out.returncode != 0:
        return {}
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in data.get("items", []):
        name = item.get("metadata", {}).get("name", "")
        status = item.get("status", {})
        ready = any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in status.get("conditions", [])
        )
        restarts = sum(cs.get("restartCount", 0) for cs in status.get("containerStatuses", []))
        result[name] = {
            "phase": status.get("phase"),
            "ready": ready,
            "restarts": restarts,
            "uid": item.get("metadata", {}).get("uid", ""),
        }
    return result


def status(cfg: Any, root: Path) -> tuple[bool, list[str]]:
    pods = _pod_status(cfg)
    lines: list[str] = []
    healthy = 0
    for s in cfg.slots:
        slot = s["slot"]
        pod_name = s["pod"]
        pod = pods.get(pod_name, {})
        pod_ok = bool(pod.get("ready")) and pod.get("phase") == "Running"
        pf = pid_file(root, slot)
        pid = 0
        if pf.exists():
            try:
                pid = int(pf.read_text().strip())
            except (OSError, ValueError):
                pid = 0
        alive = pid > 0 and _pid_alive(pid)
        cdp = cdp_ready(s["cdp_port"], timeout=1.5)
        gui = gui_ready(s["gui_port"], timeout=2.5)
        slot_ok = pod_ok and alive and cdp and gui
        if slot_ok:
            healthy += 1
        lines.append(
            f"slot {slot}: pod={pod_name} ready={'yes' if pod_ok else 'no'} "
            f"pid={pid or '-'} alive={'yes' if alive else 'no'} "
            f"cdp={s['cdp_url']} reachable={'yes' if cdp else 'no'} "
            f"gui={s['gui_url']} reachable={'yes' if gui else 'no'}"
        )
    lines.append(f"fleet: {healthy}/{len(cfg.slots)} slots healthy")
    return healthy == len(cfg.slots), lines


def reset(cfg: Any, root: Path, target: str, timeout: float = 150.0) -> tuple[bool, list[str]]:
    """Reset one Chromium pod (or all) and wait for Ready + CDP reconnect."""
    valid_slots = [s["slot"] for s in cfg.slots]
    if target == "all":
        targets = valid_slots
    else:
        if not re.fullmatch(r"\d+", str(target)):
            raise ValueError(f"invalid slot {target!r}; usage: ./bin/bb.py fleet reset <0..{cfg.BOTS - 1}|all>")
        slot = int(target)
        if slot not in valid_slots:
            raise ValueError(f"invalid slot {slot}; usage: ./bin/bb.py fleet reset <0..{cfg.BOTS - 1}|all>")
        targets = [slot]
    slot_map = {s["slot"]: s for s in cfg.slots}
    lines: list[str] = []
    overall = True
    for slot in targets:
        info = slot_map[slot]
        pod_name = info["pod"]
        t0 = time.monotonic()
        old_uid = _pod_status(cfg).get(pod_name, {}).get("uid", "")
        delete_cmd = [
            "kubectl", "delete", "pod", "-n", cfg.QA_NAMESPACE, pod_name,
            "--ignore-not-found", "--timeout=60s",
        ]
        delete_proc = subprocess.run(delete_cmd, capture_output=True, text=True, timeout=75)
        if delete_proc.returncode != 0:
            lines.append(f"reset {pod_name}: FAIL delete: {delete_proc.stderr.strip()}")
            overall = False
            continue
        deadline = t0 + timeout
        new_info: dict[str, Any] = {}
        ready_elapsed = 0.0
        while time.monotonic() < deadline:
            candidate = _pod_status(cfg).get(pod_name, {})
            uid = candidate.get("uid", "")
            if (
                candidate.get("phase") == "Running"
                and candidate.get("ready")
                and uid and uid != old_uid
            ):
                new_info = candidate
                ready_elapsed = time.monotonic() - t0
                break
            time.sleep(1.0)
        if not new_info:
            lines.append(
                f"reset {pod_name}: FAIL not Ready within {timeout:.0f}s "
                f"(pod missing or not replaced)"
            )
            overall = False
            continue
        cdp_ok = False
        while time.monotonic() < deadline:
            if cdp_ready(info["cdp_port"], timeout=1.0):
                cdp_ok = True
                break
            time.sleep(0.5)
        cdp_elapsed = time.monotonic() - t0
        new_uid = new_info.get("uid", "")
        fresh = bool(new_uid) and new_uid != old_uid
        ok = cdp_ok and fresh and bool(new_info.get("ready"))
        overall = overall and ok
        lines.append(
            f"reset {pod_name}: {'PASS' if ok else 'FAIL'} ready={ready_elapsed:.1f}s "
            f"cdp_reconnect={cdp_elapsed:.1f}s cdp={'yes' if cdp_ok else 'no'} "
            f"fresh_uid={'yes' if fresh else 'no'} uid={old_uid[:8] or '?'}->{new_uid[:8] or '?'}"
        )
    return overall, lines


def slots(cfg: Any, root: Path) -> list[str]:
    """Generate per-slot OpenCode runtime dirs under .state/slots/qa-<i>.

    These dirs hold only generated OpenCode config/agent/skill files. No repo
    checkout or git worktree is created; browser profile/cache/downloads stay
    in each Chromium pod's ephemeral /config volume.
    """
    template_path = root / "agent" / "opencode.jsonc"
    if not template_path.exists():
        raise RuntimeError(f"missing template: {template_path}")
    template = template_path.read_text(encoding="utf-8")
    if DEFAULT_TEMPLATE_CDP not in template or DEFAULT_TEMPLATE_LLM not in template:
        raise RuntimeError(
            "agent/opencode.jsonc must contain slot-0 defaults "
            f"{DEFAULT_TEMPLATE_CDP} and {DEFAULT_TEMPLATE_LLM} before substitution"
        )
    agents_md = root / "agent" / "AGENTS.md"
    opencode_src = root / "agent" / ".opencode"
    if not agents_md.exists() or not opencode_src.is_dir():
        raise RuntimeError("agent/AGENTS.md and agent/.opencode/ are required")
    created: list[str] = []
    for s in cfg.slots:
        slot_dir = root / s["slot_dir"]
        slot_dir.mkdir(parents=True, exist_ok=True)
        rendered = template.replace(
            DEFAULT_TEMPLATE_CDP, f"http://127.0.0.1:{s['cdp_port']}"
        ).replace(
            DEFAULT_TEMPLATE_LLM, f"http://127.0.0.1:{cfg.NODE_PORT}/v1"
        ).replace(
            "http://127.0.0.1:9400", f"http://127.0.0.1:{9400 + s['slot']}"
        )
        (slot_dir / "opencode.jsonc").write_text(rendered, encoding="utf-8")
        shutil.copy2(agents_md, slot_dir / "AGENTS.md")
        if (slot_dir / ".opencode").exists():
            shutil.rmtree(slot_dir / ".opencode")
        shutil.copytree(opencode_src, slot_dir / ".opencode")
        created.append(str(slot_dir))
        print(
            f"slot {s['slot']}: dir={s['slot_dir']} cdp=http://127.0.0.1:{s['cdp_port']} "
            f"llm=http://127.0.0.1:{cfg.NODE_PORT}/v1"
        )
    return created
