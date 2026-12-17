#!/usr/bin/env python3
"""Long-horizon mission supervisor (standalone; no bb.py changes needed).

Bounded agent turns against one resumable OpenCode session, watchdogs between
turns, state pod-side (evidence/* via the qa sidecar, port 940<slot>).

Usage: python3 tools/mission.py --slot 0 --hours 8 --max-turns 200
"""
import argparse, json, os, shutil, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TURN_PROMPT = """Resume from the files (fact.json, journal tail, mission.json).
Advance the mission however you judge best. Leave a trail a stranger could follow.
End with STATE: done|progressing|blocked and NEXT: one line."""


def base(slot):
    return "http://127.0.0.1:940" + str(slot)


def call(slot, tool, args):
    req = urllib.request.Request(base(slot) + "/call/" + tool,
        data=json.dumps(args).encode(), headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def read_state(slot):
    try:
        req = urllib.request.Request(base(slot) + "/file?path=mission.json")
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(json.loads(r.read())["text"])
    except Exception:
        return None


def write_state(slot, state):
    call(slot, "files_write", {"path": "mission.json", "text": json.dumps(state, indent=1)})


def block(url):
    req = urllib.request.Request(url, data=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode(),
        headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return int(json.loads(r.read())["result"], 16)


def watchdog(slot, rpcs):
    problems = []
    try:
        with urllib.request.urlopen(base(slot) + "/health", timeout=3) as r:
            if r.status != 200:
                problems.append("sidecar unhealthy")
    except Exception as e:
        problems.append("sidecar unreachable: " + str(e))
    for url in rpcs:  # optional chain-progress probes (--rpc or QA_RPC_URLS)
        try:
            b1 = block(url); time.sleep(3)
            if block(url) <= b1:
                problems.append("chain not advancing: " + url)
        except Exception as e:
            problems.append("rpc probe " + url + ": " + str(e))
    return problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", type=int, default=0)
    ap.add_argument("--hours", type=float, default=8.0)
    ap.add_argument("--max-turns", type=int, default=200)
    ap.add_argument("--rpc", action="append", default=None,
                    help="optional RPC URL to require block progress (repeatable)")
    ap.add_argument("--agent", default="web3-visual-qa")
    a = ap.parse_args()
    rpcs = a.rpc or [u for u in os.environ.get("QA_RPC_URLS", "").split(",") if u]
    slot_dir = ROOT / ".state" / ("slots/qa-" + str(a.slot))
    if not slot_dir.exists():
        sys.exit("slot dir missing: " + str(slot_dir))
    try:
        if read_state(a.slot) is None:
            write_state(a.slot, {"jobs": [], "session": None, "turns": 0})
    except Exception as e:
        sys.exit("sidecar unreachable on slot " + str(a.slot) + ": " + str(e))
    deadline = time.time() + a.hours * 3600
    opencode = shutil.which("opencode")
    if not opencode:
        sys.exit("opencode not on PATH")
    turn = 0
    while time.time() < deadline and turn < a.max_turns:
        problems = watchdog(a.slot, rpcs)
        if problems:
            print("[mission] watchdog:", problems, "- retry in 60s", flush=True)
            time.sleep(60); continue
        turn += 1
        cmd = [opencode, "--standalone", "run", "--continue", "--format", "json",
               "--agent", a.agent, "--auto", TURN_PROMPT]
        t0 = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=14400,
                               cwd=str(slot_dir))
            out, rc = p.stdout + chr(10) + p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            out, rc = "turn timeout (resuming same session)", 124
        state = read_state(a.slot) or {}
        state["turns"] = turn
        if len(out) > 400000:
            state["rotations"] = state.get("rotations", 0) + 1
            print("[mission] large transcript; consider rotating the session", flush=True)
        try:
            write_state(a.slot, state)
        except Exception as e:
            print("[mission] state write failed:", e, flush=True)
        print("[mission] turn", turn, "rc", rc, int(time.time() - t0), "s;", out[-300:], flush=True)
        if "STATE: done" in out:
            print("[mission] DONE", flush=True); return 0
        if rc != 0:
            time.sleep(30)
    print("[mission] budget exhausted", flush=True); return 1


if __name__ == "__main__":
    sys.exit(main())
