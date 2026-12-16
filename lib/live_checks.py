"""Live behavioral test suites (L2) and optional deep checks (L3).

Every probe prints ``PASS|FAIL|SKIP|WARN <ID> <name> — <detail>``. The same
HTTP/PNG helpers in this module are reused by ``lib/autotune.py`` so the test
suite and the tuner speak to the server identically.
"""

from __future__ import annotations

import base64
import concurrent.futures
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import statistics
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any

from lib import extid, fleet, gpuclock
from lib.guardrails import MAX_POD_MEMORY_GIB, MIN_VMLCK_KB
from lib.static_checks import parse_jsonc

# ---------------------------------------------------------------------------
# Shared HTTP / model / PNG helpers (also used by lib/autotune.py)
# ---------------------------------------------------------------------------


def request_timeout() -> float:
    try:
        return float(os.environ.get("REQUEST_TIMEOUT", "180"))
    except ValueError:
        return 180.0


def nonce(n: int = 8) -> str:
    return secrets.token_hex(max(2, n // 2))


def ssl_unverified() -> ssl.SSLContext:
    return ssl._create_unverified_context()


def http_get(url: str, timeout: float = 5.0, insecure: bool = True) -> dict[str, Any]:
    ctx = ssl_unverified() if (insecure and url.startswith("https://")) else None
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"status": resp.status, "body": body, "error": ""}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return {"status": exc.code, "body": body, "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "body": "", "error": str(exc)}


def http_get_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    res = http_get(url, timeout=timeout)
    data = None
    if res["body"]:
        try:
            data = json.loads(res["body"])
        except json.JSONDecodeError:
            pass
    return {**res, "data": data}


def post_json(url: str, payload: dict[str, Any], timeout: float = 180.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = None
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                pass
            return {"status": resp.status, "data": parsed, "raw": raw[:3000], "error": ""}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        return {"status": exc.code, "data": None, "raw": raw[:3000], "error": raw[:500] or f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "data": None, "raw": "", "error": str(exc)}


def build_chat_payload(
    cfg: Any,
    messages: list[dict[str, Any]],
    max_tokens: int = 512,
    temperature: float = 0.2,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    extra: dict[str, Any] | None = None,
    stream: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": cfg.LLM_ALIAS,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools is not None:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    if extra:
        payload.update(extra)
    if stream:
        payload["stream"] = True
    return payload


def chat(
    cfg: Any,
    messages: list[dict[str, Any]],
    max_tokens: int = 512,
    temperature: float = 0.2,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    extra: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    payload = build_chat_payload(cfg, messages, max_tokens, temperature, tools, tool_choice, extra)
    return post_json(cfg.LLM_URL + "/chat/completions", payload, timeout or request_timeout())


def chat_stream(
    cfg: Any,
    messages: list[dict[str, Any]],
    max_tokens: int = 256,
    temperature: float = 0.2,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Streaming chat; returns accumulated content/reasoning and first-token latency."""
    timeout = timeout or request_timeout()
    parsed = urllib.parse.urlsplit(cfg.LLM_URL + "/chat/completions")
    payload = build_chat_payload(cfg, messages, max_tokens, temperature, stream=True)
    body = json.dumps(payload).encode("utf-8")
    result: dict[str, Any] = {
        "status": None, "content": "", "reasoning": "", "first_token_s": None,
        "total_s": 0.0, "saw_done": False, "saw_finish": False, "error": "", "timings": None,
    }
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    t0 = time.monotonic()
    try:
        conn.request(
            "POST", parsed.path,
            body=body, headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        )
        resp = conn.getresponse()
        result["status"] = resp.status
        if resp.status != 200:
            raw = resp.read().decode("utf-8", errors="replace")
            result["error"] = raw[:500] or f"HTTP {resp.status}"
            result["total_s"] = time.monotonic() - t0
            return result
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        while True:
            line_b = resp.readline()
            if not line_b:
                break
            line = line_b.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            payload_str = line[len("data:"):].strip()
            if payload_str == "[DONE]":
                result["saw_done"] = True
                break
            try:
                chunk = json.loads(payload_str)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk, dict) and chunk.get("timings"):
                result["timings"] = chunk["timings"]
            choices = chunk.get("choices") if isinstance(chunk, dict) else None
            if not choices:
                continue
            choice = choices[0] or {}
            if choice.get("finish_reason"):
                result["saw_finish"] = True
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                content_parts.append(piece)
                if result["first_token_s"] is None:
                    result["first_token_s"] = time.monotonic() - t0
            rpiece = delta.get("reasoning_content")
            if rpiece:
                reasoning_parts.append(rpiece)
                if result["first_token_s"] is None:
                    result["first_token_s"] = time.monotonic() - t0
        result["content"] = "".join(content_parts)
        result["reasoning"] = "".join(reasoning_parts)
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
    finally:
        result["total_s"] = time.monotonic() - t0
        conn.close()
    return result


def message_content(data: dict[str, Any] | None) -> str:
    try:
        return str(data["choices"][0]["message"].get("content") or "")
    except (KeyError, IndexError, TypeError):
        return ""


def message_reasoning(data: dict[str, Any] | None) -> str:
    try:
        return str(data["choices"][0]["message"].get("reasoning_content") or "")
    except (KeyError, IndexError, TypeError):
        return ""


def message_tool_calls(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    try:
        calls = data["choices"][0]["message"].get("tool_calls") or []
        return list(calls)
    except (KeyError, IndexError, TypeError):
        return []


def response_timings(data: dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(data, dict) and isinstance(data.get("timings"), dict):
        return data["timings"]
    return {}


def completion_tokens(data: dict[str, Any] | None) -> int:
    timings = response_timings(data)
    for key in ("predicted_n", "completion_tokens"):
        if isinstance(timings.get(key), (int, float)):
            return int(timings[key])
    try:
        usage = data["usage"]
        val = usage.get("completion_tokens")
        if isinstance(val, (int, float)):
            return int(val)
    except (KeyError, TypeError):
        pass
    return 0


WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}

CREATE_ISSUE_TOOL = {
    "type": "function",
    "function": {
        "name": "create_issue",
        "description": "Create an issue with a title and body.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["title", "body"],
        },
    },
}

GET_BALANCE_TOOL = {
    "type": "function",
    "function": {
        "name": "get_balance",
        "description": "Get the token balance for an address.",
        "parameters": {
            "type": "object",
            "properties": {"address": {"type": "string"}},
            "required": ["address"],
        },
    },
}


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _png_encode(width: int, height: int, pixel_fn) -> bytes:
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend(pixel_fn(x, y))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + _png_chunk(b"IEND", b"")
    )


_PNG_CACHE: dict[tuple[str, int, int], bytes] = {}


def test_png(kind: str, width: int = 64, height: int = 64) -> bytes:
    """Generate a tiny deterministic PNG fixture with stdlib only."""
    key = (kind, width, height)
    if key in _PNG_CACHE:
        return _PNG_CACHE[key]
    if kind == "split-red-blue":
        half = width // 2

        def px(x: int, y: int) -> tuple[int, int, int]:
            return (255, 0, 0) if x < half else (0, 0, 255)

    elif kind == "green-white":
        cx, cy = width // 2, height // 2

        def px(x: int, y: int) -> tuple[int, int, int]:
            if abs(x - cx) < 100 and abs(y - cy) < 50:
                return (255, 255, 255)
            return (0, 220, 0)

    else:
        raise ValueError(f"unknown fixture kind {kind}")
    data = _png_encode(width, height, px)
    _PNG_CACHE[key] = data
    return data


def vision_messages(text: str, png: bytes) -> list[dict[str, Any]]:
    url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": url}},
            ],
        }
    ]


# ---------------------------------------------------------------------------
# kubectl helpers
# ---------------------------------------------------------------------------


def kubectl(args: list[str], timeout: float = 30.0, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["kubectl"] + args, capture_output=True, text=True, timeout=timeout, input=input_text
    )


def kubectl_json(args: list[str], timeout: float = 20.0) -> Any:
    try:
        proc = kubectl(args, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def kexec(cfg: Any, namespace: str, target: str, argv: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["kubectl", "exec", "-n", namespace, target, "--"] + argv,
        capture_output=True, text=True, timeout=timeout,
    )


def llm_pods(cfg: Any) -> list[dict[str, Any]]:
    data = kubectl_json([
        "get", "pods", "-n", cfg.LLM_NAMESPACE, "-l", f"app={cfg.LLM_NAME}", "-o", "json",
    ])
    return list((data or {}).get("items", []))


def pod_ready(pod: dict[str, Any]) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )


def pod_restarts(pod: dict[str, Any]) -> int:
    return sum(int(cs.get("restartCount", 0)) for cs in pod.get("status", {}).get("containerStatuses", []))


def llm_restarts(cfg: Any) -> int:
    return sum(pod_restarts(p) for p in llm_pods(cfg))


def health_ok(cfg: Any, timeout: float = 3.0) -> bool:
    res = http_get(f"http://127.0.0.1:{cfg.NODE_PORT}/health", timeout=timeout)
    return res["status"] == 200


def server_base(cfg: Any) -> str:
    return f"http://127.0.0.1:{cfg.NODE_PORT}"


def slots_data(cfg: Any) -> tuple[bool, Any]:
    res = http_get_json(server_base(cfg) + "/slots", timeout=5.0)
    if res["status"] != 200:
        return False, res.get("error") or res["status"]
    data = res.get("data")
    if isinstance(data, dict) and isinstance(data.get("slots"), list):
        data = data["slots"]
    return isinstance(data, list), data


def vmlck_kb(cfg: Any) -> int | None:
    proc = kexec(cfg, cfg.LLM_NAMESPACE, f"deploy/{cfg.LLM_NAME}", ["grep", "VmLck", "/proc/1/status"], timeout=15)
    if proc.returncode != 0:
        return None
    match = re.search(r"VmLck:\s+(\d+)\s+kB", proc.stdout)
    return int(match.group(1)) if match else None


def pod_memory_gib(cfg: Any) -> tuple[float | None, float | None, str]:
    proc = kexec(
        cfg, cfg.LLM_NAMESPACE, f"deploy/{cfg.LLM_NAME}",
        ["sh", "-c", "cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.max"], timeout=15,
    )
    if proc.returncode != 0:
        return None, None, (proc.stderr.strip() or "cgroup files unreadable")
    lines = proc.stdout.strip().splitlines()
    try:
        current = int(lines[0].strip())
    except (IndexError, ValueError):
        return None, None, proc.stdout.strip()
    current_gib = current / (1024 ** 3)
    max_gib = None
    if len(lines) > 1:
        raw = lines[1].strip()
        if raw.isdigit():
            max_gib = int(raw) / (1024 ** 3)
        else:
            return current_gib, None, f"memory.max={raw}"
    return current_gib, max_gib, "ok"


def deployment_args(cfg: Any) -> list[str] | None:
    data = kubectl_json(["get", "deploy", cfg.LLM_NAME, "-n", cfg.LLM_NAMESPACE, "-o", "json"])
    if not data:
        return None
    for container in data.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
        if container.get("name") == "llama-server":
            return list(container.get("args") or [])
    return None


def lazy_mode_of(args: list[str]) -> str | None:
    if "--lazy-mode" in args:
        idx = args.index("--lazy-mode")
        if idx + 1 < len(args):
            return args[idx + 1]
    return None


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class LiveRunner:
    def __init__(
        self, cfg: Any, root: Path, *, strict: bool, allow_reset: bool,
        verbose: bool, deep: bool,
    ) -> None:
        self.cfg = cfg
        self.root = root
        self.strict = strict
        self.allow_reset = allow_reset
        self.verbose = verbose
        self.deep = deep
        self.counts = {"PASS": 0, "FAIL": 0, "SKIP": 0, "WARN": 0}

    def record(self, status: str, tid: str, name: str, detail: str = "") -> bool:
        self.counts[status] = self.counts.get(status, 0) + 1
        line = f"{status} {tid} {name}"
        if detail:
            line += f" — {detail}"
        print(line, flush=True)
        return status in ("PASS", "WARN")

    def skip_prereq(self, ids: list[tuple[str, str]], prereq: str, prereq_id: str) -> None:
        for tid, name in ids:
            self.record("SKIP", tid, name, f"prerequisite {prereq_id} failed ({prereq})")


# ---------------------------------------------------------------------------
# LLM suite
# ---------------------------------------------------------------------------


def suite_llm(r: LiveRunner) -> None:
    cfg = r.cfg
    timeout = request_timeout()

    # LLM-01
    rollout = subprocess.run(
        ["kubectl", "rollout", "status", f"deploy/{cfg.LLM_NAME}", "-n", cfg.LLM_NAMESPACE, "--timeout=300s"],
        capture_output=True, text=True, timeout=330,
    )
    pods = llm_pods(cfg)
    health = http_get(server_base(cfg) + "/health", timeout=10)
    models = http_get_json(cfg.LLM_URL + "/models", timeout=10)
    model_ids = []
    if isinstance(models.get("data"), dict):
        model_ids = [m.get("id") for m in models["data"].get("data", []) if isinstance(m, dict)]
    base_ok = (
        rollout.returncode == 0
        and len(pods) == 1
        and pods[0].get("status", {}).get("phase") == "Running"
        and pod_ready(pods[0])
        and pod_restarts(pods[0]) == 0
        and health["status"] == 200
        and cfg.LLM_ALIAS in model_ids
    )
    r.record(
        "PASS" if base_ok else "FAIL", "LLM-01", "rollout/health/models",
        f"rollout={rollout.returncode} pods={len(pods)} ready={bool(pods and pod_ready(pods[0]))} "
        f"restarts={pod_restarts(pods[0]) if pods else '?'} health={health['status']} alias_in_models={cfg.LLM_ALIAS in model_ids}",
    )
    if not base_ok:
        r.skip_prereq([
            ("LLM-02", "single deployment/service/slots"), ("LLM-03", "VmLck/memory/restarts"),
            ("LLM-04", "non-stream chat"), ("LLM-05", "streaming chat"), ("LLM-06", "tool call"),
            ("LLM-07", "vision tiny"), ("LLM-08", "vision window-size"),
            ("LLM-09", "4-way concurrent isolation"), ("LLM-10", "negative template probe"),
            ("LLM-11", "prefix-cache soft check"),
        ], "LLM-01 failed", "LLM-01")
        return

    # LLM-02
    deps = kubectl_json(["get", "deploy", "-n", cfg.LLM_NAMESPACE, "-o", "json"]) or {"items": []}
    svcs = kubectl_json(["get", "svc", "-n", cfg.LLM_NAMESPACE, "-o", "json"]) or {"items": []}
    all_svcs = kubectl_json(["get", "svc", "-A", "-o", "json"]) or {"items": []}
    dep_names = [d["metadata"]["name"] for d in deps.get("items", [])]
    svc_items = svcs.get("items", [])
    svc_names = [s["metadata"]["name"] for s in svc_items]
    svc_nodeports = [
        p.get("nodePort")
        for s in svc_items for p in s.get("spec", {}).get("ports", []) if p.get("nodePort")
    ]
    forbidden_nodeport = cfg.NODE_PORT + 1
    other_forbidden = [
        f"{s['metadata']['namespace']}/{s['metadata']['name']}"
        for s in all_svcs.get("items", [])
        for p in s.get("spec", {}).get("ports", [])
        if p.get("nodePort") == forbidden_nodeport
    ]
    slots_ok, slots_payload = slots_data(cfg)
    llm02 = (
        dep_names == [cfg.LLM_NAME]
        and svc_names == [cfg.LLM_NAME]
        and cfg.NODE_PORT in svc_nodeports
        and forbidden_nodeport not in svc_nodeports
        and not other_forbidden
        and len(pods) == 1
        and slots_ok and len(slots_payload) == cfg.BOTS
    )
    r.record(
        "PASS" if llm02 else "FAIL", "LLM-02", "single deployment/service/slots",
        f"deployments={dep_names} services={svc_names} nodePorts={svc_nodeports} "
        f"slots={len(slots_payload) if isinstance(slots_payload, list) else slots_payload}",
    )

    # LLM-03
    args = deployment_args(cfg) or []
    lazy = lazy_mode_of(args)
    vmlck = vmlck_kb(cfg)
    cur_gib, max_gib, mem_detail = pod_memory_gib(cfg)
    restarts = llm_restarts(cfg)
    problems: list[str] = []
    if lazy == "mlock":
        if vmlck is None or vmlck < MIN_VMLCK_KB:
            problems.append(f"VmLck={vmlck} kB < {MIN_VMLCK_KB} kB (silent memlock failure?)")
    else:
        r.record("SKIP", "LLM-03-VMLCK", "VmLck gate: lazy-mode not mlock", f"lazy-mode={lazy}")
    if cur_gib is None:
        problems.append("memory.current unreadable")
    elif cur_gib >= MAX_POD_MEMORY_GIB:
        problems.append(f"memory.current={cur_gib:.1f} GiB >= {MAX_POD_MEMORY_GIB}")
    if max_gib is None and cur_gib is not None:
        # memory.max unreadable/non-numeric: report value but skip comparison.
        pass
    elif max_gib is not None and abs(max_gib - 80.0) > 0.05:
        problems.append(f"memory.max={max_gib:.2f} GiB != 80 GiB")
    if restarts != 0:
        problems.append(f"restartCount={restarts}")
    detail = (
        f"lazy={lazy} VmLck={vmlck} kB memory.current={cur_gib if cur_gib is None else round(cur_gib, 2)} GiB "
        f"memory.max={max_gib if max_gib is None else round(max_gib, 2)} GiB restarts={restarts} ({mem_detail})"
    )
    if problems:
        detail += " | " + "; ".join(problems)
    r.record("PASS" if not problems else "FAIL", "LLM-03", "VmLck/memory/restarts", detail)

    # LLM-04 non-stream chat
    n4 = nonce()
    res = chat(
        cfg,
        [
            {"role": "system", "content": "You are a terse QA bot. Reply with only the requested token."},
            {"role": "user", "content": f"Reply with exactly: OK-{n4}"},
        ],
        max_tokens=512, temperature=0.2,
    )
    content = message_content(res.get("data"))
    ok4 = res["status"] == 200 and f"OK-{n4}" in content
    r.record(
        "PASS" if ok4 else "FAIL", "LLM-04", "non-stream chat",
        f"status={res['status']} content={content[:60]!r} error={res['error'][:120]!r}",
    )

    # LLM-05 streaming chat
    n5 = nonce()
    sres = chat_stream(
        cfg,
        [
            {"role": "system", "content": "You are a terse QA bot. Reply with only the requested token."},
            {"role": "user", "content": f"Reply with exactly: ST-{n5}"},
        ],
        max_tokens=256, temperature=0.2,
    )
    ok5 = (
        sres["status"] == 200
        and f"ST-{n5}" in sres["content"]
        and (sres["saw_done"] or sres["saw_finish"])
        and sres["first_token_s"] is not None
    )
    r.record(
        "PASS" if ok5 else "FAIL", "LLM-05", "streaming chat",
        f"status={sres['status']} content={sres['content'][:60]!r} done={sres['saw_done']} "
        f"finish={sres['saw_finish']} first_chunk={sres['first_token_s']} error={sres['error'][:120]!r}",
    )

    # LLM-06 tool call
    res6 = chat(
        cfg,
        [{"role": "user", "content": "Call get_weather for Paris. Do not answer in text."}],
        max_tokens=1024, temperature=0.2, tools=[WEATHER_TOOL], tool_choice="auto",
    )
    calls = message_tool_calls(res6.get("data"))
    ok6 = False
    detail6 = f"status={res6['status']} tool_calls={len(calls)}"
    if res6["status"] == 200 and calls:
        fn = calls[0].get("function", {}) if isinstance(calls[0], dict) else {}
        name = fn.get("name")
        raw_args = fn.get("arguments")
        detail6 += f" name={name} args={str(raw_args)[:120]}"
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            ok6 = (
                name == "get_weather"
                and isinstance(parsed_args, dict)
                and "paris" in str(parsed_args.get("city", "")).lower()
            )
        except (json.JSONDecodeError, TypeError):
            ok6 = False
            detail6 += " (invalid JSON args)"
    r.record("PASS" if ok6 else "FAIL", "LLM-06", "tool call", detail6)

    # LLM-07 vision tiny (64x64 split red/blue)
    png7 = test_png("split-red-blue", 64, 64)
    res7 = chat(
        cfg, vision_messages("Which half is red, left or right? Reply with one word.", png7),
        max_tokens=512, temperature=0.2,
    )
    content7 = message_content(res7.get("data")).lower()
    ok7 = res7["status"] == 200 and "left" in content7 and "right" not in content7
    r.record(
        "PASS" if ok7 else "FAIL", "LLM-07", "vision tiny red/blue",
        f"status={res7['status']} content={content7[:80]!r} error={res7['error'][:120]!r}",
    )

    # LLM-08 vision window size (1440x900 green with white rect)
    png8 = test_png("green-white", cfg.BROWSER_WIDTH, cfg.BROWSER_HEIGHT)
    t8 = time.monotonic()
    res8 = chat(
        cfg,
        vision_messages("What color is the background outside the white rectangle? One word.", png8),
        max_tokens=512, temperature=0.2,
    )
    content8 = message_content(res8.get("data")).lower()
    pods8 = llm_pods(cfg)
    ready8 = bool(pods8) and pod_ready(pods8[0]) and pod_restarts(pods8[0]) == 0 and health_ok(cfg)
    ok8 = res8["status"] == 200 and "green" in content8 and ready8
    r.record(
        "PASS" if ok8 else "FAIL", "LLM-08", "vision window-size",
        f"status={res8['status']} content={content8[:80]!r} latency={time.monotonic() - t8:.1f}s "
        f"pod_ready={ready8} error={res8['error'][:120]!r}",
    )

    # LLM-09 4-way concurrent isolation x3 rounds
    rounds_ok = True
    round_details: list[str] = []
    restarts_before = llm_restarts(cfg)
    nstreams = cfg.BOTS
    for rnd in range(1, 4):
        base_n = nonce()
        tokens = [f"SLOT-{base_n}-{i}" for i in range(nstreams)]
        t_round = time.monotonic()

        def _call(i: int) -> dict[str, Any]:
            sr = chat_stream(
                cfg,
                [{"role": "user", "content": f"Reply with exactly: {tokens[i]}"}],
                max_tokens=512, temperature=0.2, timeout=180,
            )
            others = [tokens[j] for j in range(nstreams) if j != i]
            ok = (
                sr["status"] == 200
                and tokens[i] in sr["content"]
                and not any(other in sr["content"] for other in others)
            )
            return {"i": i, "ok": ok, "status": sr["status"], "content": sr["content"][:80],
                    "error": sr["error"][:80]}

        with concurrent.futures.ThreadPoolExecutor(max_workers=nstreams) as pool:
            results = list(pool.map(_call, range(nstreams)))
        elapsed = time.monotonic() - t_round
        all_ok = all(item["ok"] for item in results) and elapsed < 180
        rounds_ok = rounds_ok and all_ok
        bad = [it for it in results if not it["ok"]]
        round_details.append(
            f"r{rnd}:{'ok' if all_ok else 'FAIL'} {elapsed:.1f}s"
            + (f" bad={bad[:2]}" if bad else "")
        )
    slots_ok_after, slots_payload_after = slots_data(cfg)
    stuck = []
    if slots_ok_after and isinstance(slots_payload_after, list):
        for idx, slot in enumerate(slots_payload_after):
            if isinstance(slot, dict) and slot.get("is_processing"):
                stuck.append(idx)
    slots_clean = slots_ok_after and len(slots_payload_after) == nstreams and not stuck
    restarts_after = llm_restarts(cfg)
    ok9 = rounds_ok and slots_clean and restarts_after == restarts_before
    r.record(
        "PASS" if ok9 else "FAIL", "LLM-09", "4-way concurrent isolation",
        f"{'; '.join(round_details)}; slots_clean={slots_clean} stuck={stuck} "
        f"restarts={restarts_before}->{restarts_after}",
    )

    # LLM-10 informational negative template probe
    res10 = chat(
        cfg,
        [{"role": "user", "content": "Say hello."}],
        max_tokens=32, temperature=0.2,
        extra={"chat_template_kwargs": {"reasoning_effort": "medium"}},
    )
    if res10["status"] == 400:
        r.record("PASS", "LLM-10", "negative template probe", "HTTP 400 as expected for medium effort")
    elif res10["status"] == 200:
        r.record("WARN", "LLM-10", "negative template probe",
                 "HTTP 200: template drift; medium effort accepted (not a failure)")
    else:
        r.record("FAIL", "LLM-10", "negative template probe",
                 f"unexpected status={res10['status']} error={res10['error'][:150]!r}")

    # LLM-11 prefix-cache soft check (~8K tokens, identical prompt twice)
    n11 = nonce()
    filler = "The quick brown fox jumps over the lazy dog. " * 700
    prompt11 = filler + f"\nReply with exactly: CACHE-{n11}"

    def _timed_prompt() -> tuple[float, float, bool, str]:
        t0 = time.monotonic()
        resp = post_json(
            cfg.LLM_URL + "/chat/completions",
            build_chat_payload(
                cfg, [{"role": "user", "content": prompt11}],
                max_tokens=16, temperature=0.0,
            ),
            timeout=timeout,
        )
        wall = time.monotonic() - t0
        timings = response_timings(resp.get("data"))
        prompt_ms = timings.get("prompt_ms")
        if isinstance(prompt_ms, (int, float)) and prompt_ms > 0:
            return float(prompt_ms) / 1000.0, wall, True, f"prompt_ms={prompt_ms}"
        return wall, wall, False, f"wall={wall:.2f}s"

    try:
        first_s, _, server_t1, d1 = _timed_prompt()
        second_s, _, server_t2, d2 = _timed_prompt()
        ratio = second_s / first_s if first_s > 0 else 99.0
        source = "server_timings" if (server_t1 and server_t2) else "wall_clock"
        detail11 = f"first={first_s:.2f}s second={second_s:.2f}s ratio={ratio:.3f} source={source} ({d1}, {d2})"
        if ratio <= 0.85:
            r.record("PASS", "LLM-11", "prefix-cache soft check", detail11)
        else:
            r.record("WARN", "LLM-11", "prefix-cache soft check", detail11 + " (> 0.85, not a failure)")
    except Exception as exc:  # noqa: BLE001
        r.record("WARN", "LLM-11", "prefix-cache soft check", f"probe error: {exc}")


# ---------------------------------------------------------------------------
# Browser suite
# ---------------------------------------------------------------------------


def _fleet_all_up(cfg: Any) -> bool:
    return all(fleet.cdp_ready(s["cdp_port"], timeout=1.0) for s in cfg.slots)


def _ensure_fleet_for_suite(r: LiveRunner) -> tuple[bool, bool]:
    """Return (initially_up, started_by_us). Service script + FLEET-01."""
    cfg = r.cfg
    prior_up = _fleet_all_up(cfg)
    if prior_up:
        return True, False
    proc = subprocess.run(
        [str(r.root / "bb"), "fleet", "up"], cwd=str(r.root), capture_output=True, text=True, timeout=90
    )
    if proc.returncode != 0:
        print(f"note: ./bb fleet up failed: {proc.stderr.strip()[:200]}")
    return False, True


def _restore_fleet(r: LiveRunner, initially_up: bool, started_by_us: bool) -> None:
    if not started_by_us:
        return
    if initially_up:
        subprocess.run([str(r.root / "bb"), "fleet", "up"], cwd=str(r.root),
                       capture_output=True, text=True, timeout=90)
    else:
        subprocess.run([str(r.root / "bb"), "fleet", "down"], cwd=str(r.root),
                       capture_output=True, text=True, timeout=60)


def _node_bin() -> tuple[str | None, int]:
    node = shutil.which("node")
    if not node:
        return None, 0
    try:
        ver = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=5).stdout.strip()
        major = int(ver.lstrip("v").split(".")[0])
        return node, major
    except Exception:  # noqa: BLE001
        return node, 0


def suite_browsers(r: LiveRunner) -> None:
    cfg = r.cfg
    initially_up, started = _ensure_fleet_for_suite(r)
    try:
        # BR-01
        rollout = subprocess.run(
            ["kubectl", "rollout", "status", "statefulset/chromium", "-n", cfg.QA_NAMESPACE, "--timeout=180s"],
            capture_output=True, text=True, timeout=200,
        )
        pods_json = kubectl_json([
            "get", "pods", "-n", cfg.QA_NAMESPACE, "-l", "app=qa-chromium", "-o", "json",
        ]) or {"items": []}
        pods = pods_json.get("items", [])
        names = sorted(p["metadata"]["name"] for p in pods)
        expected_names = sorted(s["pod"] for s in cfg.slots)
        pods_ok = (
            rollout.returncode == 0
            and names == expected_names
            and all(
                p.get("status", {}).get("phase") == "Running"
                and pod_ready(p)
                and pod_restarts(p) <= 1
                for p in pods
            )
        )
        r.record(
            "PASS" if pods_ok else "FAIL", "BR-01", "chromium pods Ready",
            f"rollout={rollout.returncode} pods={names} ready={[pod_ready(p) for p in pods]} "
            f"restarts={[pod_restarts(p) for p in pods]}",
        )
        if not pods_ok:
            r.skip_prereq([
                ("BR-02", "CDP /json/version"), ("BR-03", "CDP loopback-bound"),
                ("BR-04", "Selkies HTTPS"), ("BR-05", "node CDP probe"), ("BR-06", "extensions page load"),
                ("BR-07", "reset slot 3"), ("BR-08", "forward binding 127.0.0.1"),
            ], "BR-01 failed", "BR-01")
            return

        # BR-02
        bad_versions = []
        for s in cfg.slots:
            res = http_get_json(s["cdp_url"] + "/json/version", timeout=5)
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            browser = str(data.get("Browser", ""))
            if not (res["status"] == 200 and browser.startswith("Chromium/") and data.get("webSocketDebuggerUrl")):
                bad_versions.append(f"slot{s['slot']}:status={res['status']},Browser={browser!r}")
        r.record(
            "PASS" if not bad_versions else "FAIL", "BR-02", "CDP /json/version",
            "all slots Chromium/ with webSocketDebuggerUrl" if not bad_versions else "; ".join(bad_versions),
        )

        # BR-03 CDP loopback-bound
        problems3: list[str] = []
        pod1_ip = ""
        for p in pods:
            if p["metadata"]["name"] == "chromium-1":
                pod1_ip = p.get("status", {}).get("podIP", "")
        if not pod1_ip:
            problems3.append("chromium-1 podIP missing")
        tcp = kexec(cfg, cfg.QA_NAMESPACE, "chromium-1", ["cat", "/proc/net/tcp"], timeout=15)
        if tcp.returncode != 0:
            problems3.append(f"cannot read /proc/net/tcp: {tcp.stderr.strip()[:100]}")
        else:
            listeners = []
            for line in tcp.stdout.splitlines()[1:]:
                fields = line.split()
                if len(fields) < 4:
                    continue
                local, state = fields[1], fields[3]
                if state != "0A":
                    continue
                addr_hex, port_hex = local.split(":")
                if int(port_hex, 16) == 9222:
                    listeners.append((addr_hex, state))
            if not listeners:
                problems3.append("no TCP listener on 9222")
            for addr_hex, _ in listeners:
                if addr_hex != "0100007F":
                    problems3.append(f"IPv4 listener bound to {addr_hex}, expected 0100007F (127.0.0.1)")
        tcp6 = kexec(cfg, cfg.QA_NAMESPACE, "chromium-1", ["cat", "/proc/net/tcp6"], timeout=15)
        if tcp6.returncode != 0:
            r.record("SKIP", "BR-03-TCP6", "tcp6 sub-check", "unreadable /proc/net/tcp6 in pod")
        else:
            allowed6 = {
                "00000000000000000000000001000000",
                "0000000000000000FFFF00000100007F",
            }
            for line in tcp6.stdout.splitlines()[1:]:
                fields = line.split()
                if len(fields) < 4 or fields[3] != "0A":
                    continue
                addr_hex, port_hex = fields[1].split(":")
                if int(port_hex, 16) == 9222 and addr_hex not in allowed6:
                    problems3.append(f"IPv6 listener bound to non-loopback {addr_hex}")
        if pod1_ip:
            target = f"http://{pod1_ip}:9222/json/version"
            for label, argv in (
                ("from chromium-0 podIP", ["sh", "-c", f"curl -m 3 -sS -o /dev/null {target}"]),
                ("from chromium-0 headless DNS", [
                    "sh", "-c",
                    f"curl -m 3 -sS -o /dev/null http://chromium-1.chromium-headless.{cfg.QA_NAMESPACE}.svc.cluster.local:9222/json/version",
                ]),
            ):
                proc = kexec(cfg, cfg.QA_NAMESPACE, "chromium-0", argv, timeout=15)
                if proc.returncode == 0:
                    problems3.append(f"{label}: CDP reachable (must be blocked)")
            host_res = http_get_json(target, timeout=3)
            if host_res["status"] is not None:
                problems3.append(f"from host podIP: CDP reachable (status {host_res['status']})")
        r.record(
            "PASS" if not problems3 else "FAIL", "BR-03", "CDP loopback-bound",
            "listener on 127.0.0.1:9222; podIP/DNS/host-podIP unreachable" if not problems3
            else "; ".join(problems3),
        )

        # BR-04 Selkies HTTPS
        problems4: list[str] = []
        openssl = shutil.which("openssl")
        cert_checked = 0
        for s in cfg.slots:
            res = http_get(s["gui_url"] + "/", timeout=6)
            if not (res["status"] is not None and 200 <= res["status"] < 400):
                problems4.append(f"slot{s['slot']}:HTTPS status={res['status']} err={res['error'][:80]}")
            if openssl:
                proc = subprocess.run(
                    [openssl, "s_client", "-connect", f"127.0.0.1:{s['gui_port']}",
                     "-servername", "localhost", "-showcerts"],
                    input="", capture_output=True, text=True, timeout=10,
                )
                cert_match = re.search(
                    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                    proc.stdout, re.S,
                )
                if not cert_match:
                    problems4.append(f"slot{s['slot']}:no TLS cert from openssl")
                else:
                    cert_proc = subprocess.run(
                        [openssl, "x509", "-noout", "-ext", "subjectAltName"],
                        input=cert_match.group(0), capture_output=True, text=True, timeout=10,
                    )
                    san = cert_proc.stdout.lower()
                    cert_checked += 1
                    if "localhost" not in san and "127.0.0.1" not in san:
                        problems4.append(f"slot{s['slot']}:SAN missing localhost/127.0.0.1")
        if not openssl:
            r.record("SKIP", "BR-04-CERT", "cert SAN sub-check", "openssl absent")
        r.record(
            "PASS" if not problems4 else "FAIL", "BR-04", "Selkies HTTPS",
            f"all {len(cfg.slots)} GUI endpoints HTTPS ok; certs checked={cert_checked}"
            if not problems4 else "; ".join(problems4),
        )

        # BR-05 node CDP probe
        node, major = _node_bin()
        if not node or major < 22:
            r.record("SKIP", "BR-05", "node CDP probe", "node >= 22 not available")
        else:
            probe = r.root / "lib" / "cdp_probe.mjs"
            data_url = "data:text/html," + urllib.parse.quote(
                "<title>bb-ok</title><h1 id=x>hello</h1>", safe=""
            )
            proc = subprocess.run(
                [node, str(probe), str(cfg.slots[0]["cdp_port"]), data_url,
                 "--expr", "document.getElementById('x').textContent"],
                capture_output=True, text=True, timeout=35,
            )
            parsed = None
            try:
                parsed = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else None
            except (json.JSONDecodeError, IndexError):
                parsed = None
            ok5 = (
                proc.returncode == 0 and isinstance(parsed, dict)
                and parsed.get("title") == "bb-ok" and parsed.get("result") == "hello"
            )
            r.record(
                "PASS" if ok5 else "FAIL", "BR-05", "node CDP probe",
                f"rc={proc.returncode} parsed={str(parsed)[:160]} err={proc.stderr.strip()[:120]}",
            )

        # BR-06 extensions page load
        ext_root = Path(cfg.EXT_ROOT)
        lock_path = Path(cfg.EXT_LOCK_PATH)
        missing = [
            w for w in cfg.wallets
            if not (ext_root / w / "manifest.json").is_file()
        ]
        if missing or not lock_path.is_file() or not node or major < 22:
            reason = (
                "extensions/lock not supplied" if (missing or not lock_path.is_file())
                else "node >= 22 not available"
            )
            r.record("SKIP", "BR-06", "extension page load", reason)
        else:
            try:
                lock = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                r.record("FAIL", "BR-06", "extension page load", f"invalid lock: {exc}")
            else:
                problems6: list[str] = []
                rows = extid.verify_extensions(cfg.EXT_ROOT, cfg.wallets)
                if any(row["status"] != "PASS" for row in rows):
                    problems6.extend(f"{row['wallet']}:{row['detail']}" for row in rows if row["status"] != "PASS")
                for wallet in cfg.wallets:
                    if problems6:
                        break
                    entry = lock.get(wallet, {})
                    ext_id = entry.get("extension_id", "")
                    loaded = False
                    last = ""
                    for page in ("home.html", "popup.html"):
                        proc = subprocess.run(
                            [node, str(r.root / "lib" / "cdp_probe.mjs"),
                             str(cfg.slots[0]["cdp_port"]),
                             f"chrome-extension://{ext_id}/{page}",
                             "--expr", "document.body ? document.body.innerText.trim().length : 0"],
                            capture_output=True, text=True, timeout=35,
                        )
                        parsed = None
                        try:
                            parsed = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else None
                        except (json.JSONDecodeError, IndexError):
                            parsed = None
                        last = f"{page}:rc={proc.returncode}"
                        if (
                            proc.returncode == 0 and isinstance(parsed, dict)
                            and str(parsed.get("url", "")).startswith(f"chrome-extension://{ext_id}/")
                            and (int(parsed.get("bodyTextLength") or 0) > 0 or int(parsed.get("bodyHtmlLength") or 0) > 0)
                        ):
                            loaded = True
                            break
                    if not loaded:
                        problems6.append(f"{wallet}: extension page failed ({last})")
                r.record(
                    "PASS" if not problems6 else "FAIL", "BR-06", "extension page load",
                    "extension pages loaded with deterministic IDs" if not problems6 else "; ".join(problems6),
                )

        # BR-07 reset slot 3 (only with --allow-reset)
        if not r.allow_reset:
            r.record("SKIP", "BR-07", "reset slot 3", "requires --allow-reset")
        else:
            before = kubectl_json(["get", "pod", "chromium-3", "-n", cfg.QA_NAMESPACE, "-o", "json"]) or {}
            old_uid = before.get("metadata", {}).get("uid", "")
            t0 = time.monotonic()
            proc = subprocess.run(
                [str(r.root / "bb"), "fleet", "reset", "3"],
                cwd=str(r.root), capture_output=True, text=True, timeout=120,
            )
            elapsed = time.monotonic() - t0
            after = kubectl_json(["get", "pod", "chromium-3", "-n", cfg.QA_NAMESPACE, "-o", "json"]) or {}
            new_uid = after.get("metadata", {}).get("uid", "")
            slot3 = cfg.slots[3]
            ok7 = (
                proc.returncode == 0
                and elapsed <= 90
                and fleet.cdp_ready(slot3["cdp_port"], timeout=2.0)
                and pod_ready(after)
                and bool(new_uid) and new_uid != old_uid
            )
            r.record(
                "PASS" if ok7 else "FAIL", "BR-07", "reset slot 3",
                f"rc={proc.returncode} elapsed={elapsed:.1f}s cdp={fleet.cdp_ready(slot3['cdp_port'], 2.0)} "
                f"fresh_uid={bool(new_uid) and new_uid != old_uid} out={proc.stdout.strip()[-160:]!r}",
            )

        # BR-08 forward binding on 127.0.0.1
        ss_bin = shutil.which("ss")
        if not ss_bin:
            r.record("SKIP", "BR-08", "forward binding", "ss not available")
        else:
            proc = subprocess.run([ss_bin, "-ltn"], capture_output=True, text=True, timeout=10)
            lines = proc.stdout.splitlines()
            problems8: list[str] = []
            for s in cfg.slots:
                for port in (s["cdp_port"], s["gui_port"]):
                    tokens = [ln.split()[3] for ln in lines if len(ln.split()) >= 4 and ln.split()[3].endswith(f":{port}")]
                    if not tokens:
                        problems8.append(f"port {port} not listening")
                    for tok in tokens:
                        if tok != f"127.0.0.1:{port}":
                            problems8.append(f"port {port} bound to {tok}")
            r.record(
                "PASS" if not problems8 else "FAIL", "BR-08", "forward binding",
                "all slot CDP/GUI ports bound to 127.0.0.1 only" if not problems8 else "; ".join(problems8),
            )
    finally:
        _restore_fleet(r, initially_up, started)


# ---------------------------------------------------------------------------
# Isolation suite
# ---------------------------------------------------------------------------


def _node_internal_ip(cfg: Any) -> str:
    data = kubectl_json(["get", "nodes", "-o", "json"])
    if data and data.get("items"):
        for addr in data["items"][0].get("status", {}).get("addresses", []):
            if addr.get("type") == "InternalIP":
                return str(addr.get("address"))
    return str(cfg.HOST_LAN_IP)


def _curl_in_chromium0(cfg: Any, url: str, max_time: int = 3) -> tuple[int, str, str]:
    proc = kexec(
        cfg, cfg.QA_NAMESPACE, "chromium-0",
        ["curl", "-m", str(max_time), "-sS", "-o", "/dev/null", "-w", "%{http_code}", url],
        timeout=max_time + 15,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def suite_isolation(r: LiveRunner) -> None:
    cfg = r.cfg
    pods = kubectl_json([
        "get", "pods", "-n", cfg.QA_NAMESPACE, "-l", "app=qa-chromium", "-o", "json",
    ]) or {"items": []}
    if not any(p["metadata"]["name"] == "chromium-0" and pod_ready(p) for p in pods.get("items", [])):
        r.skip_prereq([
            ("ISO-01", "host NodePort blocked"), ("ISO-02", "LAN/service CIDR ports blocked"),
            ("ISO-03", "metadata blocked"), ("ISO-04", "DNS resolves"),
            ("ISO-05", "public egress 443"), ("ISO-06", "CGNAT blocked"), ("ISO-07", "LLM pod IP blocked"),
        ], "chromium-0 not Ready", "BR-01")
        return
    host = _node_internal_ip(cfg)
    cni_hint = " — CNI NetworkPolicy enforcement appears absent"

    # ISO-01
    details1 = []
    iso01_ok = True
    for path in ("/health", "/v1/models"):
        url = f"http://{host}:{cfg.NODE_PORT}{path}"
        rc, code, err = _curl_in_chromium0(cfg, url, max_time=3)
        blocked = rc != 0
        iso01_ok = iso01_ok and blocked
        details1.append(f"{path}:{'blocked' if blocked else f'REACHABLE http {code}'}")
    r.record("PASS" if iso01_ok else "FAIL", "ISO-01", "host NodePort blocked",
             "; ".join(details1) + ("" if iso01_ok else cni_hint))

    # ISO-02
    urls2 = [
        f"http://{host}:80/", f"http://{host}:5173/", f"http://{host}:8545/",
        "http://10.43.0.1:443/",
    ]
    bad2 = []
    for url in urls2:
        rc, code, _ = _curl_in_chromium0(cfg, url, max_time=3)
        if rc == 0:
            bad2.append(f"{url}=http {code}")
    r.record("PASS" if not bad2 else "FAIL", "ISO-02", "LAN/service CIDR ports blocked",
             "all 4 blocked" if not bad2 else "REACHABLE: " + ", ".join(bad2))

    # ISO-03
    rc3, code3, _ = _curl_in_chromium0(cfg, "http://169.254.169.254/latest/meta-data/", max_time=2)
    r.record("PASS" if rc3 != 0 else "FAIL", "ISO-03", "metadata blocked",
             "blocked" if rc3 != 0 else f"REACHABLE http {code3}")

    # ISO-04 DNS resolves
    proc4 = kexec(cfg, cfg.QA_NAMESPACE, "chromium-0",
                  ["sh", "-c", "getent hosts one.one.one.one || nslookup one.one.one.one"],
                  timeout=15)
    # sh may be absent in hardened container; try direct getent fallback.
    if proc4.returncode != 0 or not proc4.stdout.strip():
        proc4 = kexec(cfg, cfg.QA_NAMESPACE, "chromium-0", ["getent", "hosts", "one.one.one.one"], timeout=10)
    iso04 = proc4.returncode == 0 and bool(proc4.stdout.strip())
    r.record("PASS" if iso04 else "FAIL", "ISO-04", "DNS resolves",
             f"output={proc4.stdout.strip()[:80]!r} err={proc4.stderr.strip()[:80]!r}")

    # ISO-05 public egress
    allow_public = os.environ.get("ALLOW_PUBLIC_EGRESS", "1") != "0"
    rc5, code5, err5 = _curl_in_chromium0(cfg, "https://example.com", max_time=10)
    if not allow_public:
        r.record("SKIP", "ISO-05", "public egress 443",
                 f"public egress disabled by operator (rc={rc5} http={code5 or '-'} err={err5[:80]})")
    else:
        iso05 = rc5 == 0 and code5 in ("200", "301", "302")
        r.record("PASS" if iso05 else "FAIL", "ISO-05", "public egress 443",
                 f"rc={rc5} http={code5 or '-'} err={err5[:100]}")

    # ISO-06 CGNAT blocked
    rc6, code6, _ = _curl_in_chromium0(cfg, "http://100.64.0.1/", max_time=2)
    r.record("PASS" if rc6 != 0 else "FAIL", "ISO-06", "CGNAT blocked",
             "blocked" if rc6 != 0 else f"REACHABLE http {code6}")

    # ISO-07 LLM pod IP:8080 blocked
    llm_pod_ips = [
        p.get("status", {}).get("podIP") for p in llm_pods(cfg) if p.get("status", {}).get("podIP")
    ]
    if not llm_pod_ips:
        r.record("FAIL", "ISO-07", "LLM pod IP blocked", "no LLM pod IP found")
    else:
        bad7 = []
        for ip in llm_pod_ips:
            rc7, code7, _ = _curl_in_chromium0(cfg, f"http://{ip}:8080/health", max_time=3)
            if rc7 == 0:
                bad7.append(f"{ip}=http {code7}")
        r.record("PASS" if not bad7 else "FAIL", "ISO-07", "LLM pod IP blocked",
                 "blocked" if not bad7 else "REACHABLE: " + ", ".join(bad7))


# ---------------------------------------------------------------------------
# Fleet suite
# ---------------------------------------------------------------------------


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _slot_ports(cfg: Any) -> list[int]:
    return [p for s in cfg.slots for p in (s["cdp_port"], s["gui_port"])]


def _run_bb(root: Path, args: list[str], timeout: float = 90.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(root / "bb")] + args, cwd=str(root), capture_output=True, text=True, timeout=timeout
    )


def suite_fleet(r: LiveRunner) -> None:
    cfg = r.cfg
    initially_up = _fleet_all_up(cfg)
    status_output = ""
    fl01_ok = False
    try:
        # FL-01
        down = _run_bb(r.root, ["fleet", "down"], timeout=60)
        ports_open = [p for p in _slot_ports(cfg) if _port_open(p)]
        ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True, timeout=10)
        orphans = []
        for line in ps.stdout.splitlines():
            if "port-forward" not in line or cfg.QA_NAMESPACE not in line:
                continue
            if any(f"pod/{s['pod']}" in line for s in cfg.slots):
                orphans.append(line.strip()[:120])
        up = _run_bb(r.root, ["fleet", "up"], timeout=90)
        st = _run_bb(r.root, ["fleet", "status"], timeout=30)
        status_output = st.stdout
        healthy_marker = f"{cfg.BOTS}/{cfg.BOTS} slots healthy"
        fl01_ok = (
            down.returncode == 0 and not ports_open and not orphans
            and up.returncode == 0 and st.returncode == 0
            and healthy_marker in status_output
            and status_output.count("reachable=yes") >= cfg.BOTS * 4
        )
        r.record(
            "PASS" if fl01_ok else "FAIL", "FL-01", "fleet down/up/status",
            f"down_rc={down.returncode} open_after_down={ports_open} orphans={len(orphans)} "
            f"up_rc={up.returncode} status_rc={st.returncode} healthy={healthy_marker in status_output}",
        )

        # FL-02
        bad_ports = [
            str(cfg.CDP_PORT_BASE + cfg.BOTS),
            str(cfg.GUI_PORT_BASE + cfg.BOTS),
            str(cfg.NODE_PORT + 1),
        ]
        problems2 = []
        for s in cfg.slots:
            if f"slot {s['slot']}:" not in status_output:
                problems2.append(f"missing slot {s['slot']}")
            if s["cdp_url"] not in status_output or s["gui_url"] not in status_output:
                problems2.append(f"missing urls for slot {s['slot']}")
        for bad in bad_ports:
            if bad in status_output:
                problems2.append(f"unexpected port {bad} in status")
        if f"slot {cfg.BOTS}:" in status_output:
            problems2.append("unexpected extra slot line")
        r.record(
            "PASS" if not problems2 else "FAIL", "FL-02", "status ports bounded",
            "only configured slots/ports present" if not problems2 else "; ".join(problems2),
        )

        # FL-03 worktrees
        wt_proc = _run_bb(r.root, ["worktrees"], timeout=60)
        wt_root = r.root / ".worktrees"
        dirs = sorted(p.name for p in wt_root.iterdir() if p.is_dir()) if wt_root.is_dir() else []
        expected_dirs = sorted(f"qa-{i}" for i in range(cfg.BOTS))
        problems3 = []
        if wt_proc.returncode != 0:
            problems3.append(f"worktrees rc={wt_proc.returncode}: {wt_proc.stderr.strip()[:120]}")
        if dirs != expected_dirs:
            problems3.append(f"dirs={dirs} expected={expected_dirs}")
        forbidden_ports_wt = bad_ports
        for s in cfg.slots:
            wt = r.root / s["worktree"]
            required = [
                "opencode.jsonc", "AGENTS.md",
                ".opencode/agents/web3-visual-qa.md",
                ".opencode/agents/perf-debugger.md",
                ".opencode/skills/web3-wallet-mv3/SKILL.md",
            ]
            for rel in required:
                if not (wt / rel).is_file():
                    problems3.append(f"qa-{s['slot']} missing {rel}")
            cfg_path = wt / "opencode.jsonc"
            if cfg_path.is_file():
                text = cfg_path.read_text(encoding="utf-8")
                if f"http://127.0.0.1:{s['cdp_port']}" not in text:
                    problems3.append(f"qa-{s['slot']} missing CDP {s['cdp_port']}")
                if cfg.LLM_URL not in text:
                    problems3.append(f"qa-{s['slot']} missing LLM {cfg.LLM_URL}")
                if s["cdp_port"] != cfg.CDP_PORT_BASE and f"127.0.0.1:{cfg.CDP_PORT_BASE}" in text:
                    problems3.append(f"qa-{s['slot']} still has slot-0 CDP port")
                for bad in forbidden_ports_wt:
                    if bad in text:
                        problems3.append(f"qa-{s['slot']} contains unexpected port {bad}")
        r.record(
            "PASS" if not problems3 else "FAIL", "FL-03", "worktrees qa-0..N-1",
            f"{len(dirs)} worktrees with slot configs/AGENTS/.opencode" if not problems3 else "; ".join(problems3[:6]),
        )

        # FL-04 invalid reset targets rejected without deleting pods
        before = kubectl_json([
            "get", "pods", "-n", cfg.QA_NAMESPACE, "-l", "app=qa-chromium", "-o", "json",
        ]) or {"items": []}
        uids_before = {p["metadata"]["name"]: p["metadata"]["uid"] for p in before.get("items", [])}
        bad_results = []
        for target in ("99", "x"):
            proc = _run_bb(r.root, ["fleet", "reset", target], timeout=20)
            bad_results.append((target, proc.returncode, (proc.stderr + proc.stdout).strip()))
        after = kubectl_json([
            "get", "pods", "-n", cfg.QA_NAMESPACE, "-l", "app=qa-chromium", "-o", "json",
        ]) or {"items": []}
        uids_after = {p["metadata"]["name"]: p["metadata"]["uid"] for p in after.get("items", [])}
        ok4 = (
            all(rc != 0 and "usage" in out.lower() for _, rc, out in bad_results)
            and uids_before == uids_after
        )
        r.record(
            "PASS" if ok4 else "FAIL", "FL-04", "invalid reset rejected",
            f"targets={[(t, rc) for t, rc, _ in bad_results]} pods_unchanged={uids_before == uids_after}",
        )
    finally:
        # FL-05 restore initial forward state
        if initially_up:
            _run_bb(r.root, ["fleet", "up"], timeout=90)
        else:
            _run_bb(r.root, ["fleet", "down"], timeout=60)
        if initially_up:
            final_ok = _fleet_all_up(cfg)
        else:
            final_ok = not any(_port_open(p) for p in _slot_ports(cfg))
        r.record(
            "PASS" if final_ok else "FAIL", "FL-05", "restore initial forward state",
            f"initially_up={initially_up} final_ok={final_ok}",
        )


# ---------------------------------------------------------------------------
# OpenCode suite
# ---------------------------------------------------------------------------


def _validate_worktree_config(r: LiveRunner, slot: dict[str, Any]) -> list[str]:
    cfg = r.cfg
    wt = r.root / slot["worktree"]
    problems: list[str] = []
    cfg_path = wt / "opencode.jsonc"
    if not cfg_path.is_file():
        return [f"missing {cfg_path}"]
    try:
        doc = parse_jsonc(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [f"JSONC parse error: {exc}"]
    provider = doc.get("providers", {}).get("local-rocm", {})
    if provider.get("settings", {}).get("baseURL") != cfg.LLM_URL:
        problems.append(f"baseURL != {cfg.LLM_URL}")
    if provider.get("compatibility", {}).get("reasoningField") != "reasoning_content":
        problems.append("reasoningField != reasoning_content")
    model = provider.get("models", {}).get("qwen4-35b-a3b", {})
    if model.get("capabilities", {}).get("reasoning", {}).get("effort") != ["low", "high", "xhigh"]:
        problems.append("effort list mismatch")
    if "medium" in json.dumps(model):
        problems.append("medium effort present")
    servers = doc.get("mcp", {}).get("servers", {})
    cdp = f"http://127.0.0.1:{slot['cdp_port']}"
    pw = servers.get("playwright", {})
    cd = servers.get("chrome-devtools", {})
    if pw.get("codemode") is not False or cd.get("codemode") is not False:
        problems.append("codemode must be false")
    pw_cmd = pw.get("command", [])
    cd_cmd = cd.get("command", [])
    if "--cdp-endpoint" not in pw_cmd or pw_cmd[pw_cmd.index("--cdp-endpoint") + 1] != cdp:
        problems.append(f"playwright cdp != {cdp}")
    if "--browserUrl" not in cd_cmd or cd_cmd[cd_cmd.index("--browserUrl") + 1] != cdp:
        problems.append(f"chrome-devtools cdp != {cdp}")
    # Substituted slot config must not leak the slot-0 CDP port when slot != 0.
    if slot["cdp_port"] != cfg.CDP_PORT_BASE:
        if f"127.0.0.1:{cfg.CDP_PORT_BASE}\"" in cfg_path.read_text(encoding="utf-8"):
            problems.append("slot-0 CDP port leaked")
    for rel in (
        "AGENTS.md", ".opencode/agents/web3-visual-qa.md",
        ".opencode/agents/perf-debugger.md",
        ".opencode/skills/web3-wallet-mv3/SKILL.md",
    ):
        if not (wt / rel).is_file():
            problems.append(f"missing {rel}")
    return problems


def suite_opencode(r: LiveRunner) -> None:
    cfg = r.cfg
    # OC-01
    wt_root = r.root / ".worktrees"
    if not all((r.root / s["worktree"] / "opencode.jsonc").is_file() for s in cfg.slots):
        _run_bb(r.root, ["worktrees"], timeout=60)
    problems: list[str] = []
    for s in cfg.slots:
        problems.extend(f"qa-{s['slot']}: {p}" for p in _validate_worktree_config(r, s))
    r.record(
        "PASS" if not problems else "FAIL", "OC-01", "worktree configs + agent trees",
        f"all {cfg.BOTS} slot worktrees valid" if not problems else "; ".join(problems[:6]),
    )

    opencode_bin = shutil.which("opencode")
    if not opencode_bin:
        r.record("SKIP", "OC-02", "opencode debug config", "opencode CLI not installed")
        r.record("SKIP", "OC-03", "opencode debug agents", "opencode CLI not installed")
    else:
        # OC-02
        wt0 = r.root / cfg.slots[0]["worktree"]
        try:
            proc = subprocess.run(
                [opencode_bin, "--standalone", "debug", "config"],
                cwd=str(wt0), capture_output=True, text=True, timeout=60,
            )
            docs = json.loads(proc.stdout) if proc.returncode == 0 else None
        except Exception as exc:  # noqa: BLE001
            proc = None
            docs = None
            detail2 = str(exc)
        problems2: list[str] = []
        if proc is None or proc.returncode != 0 or not isinstance(docs, list):
            problems2.append(
                f"debug config failed rc={proc.returncode if proc else '?'} "
                f"err={(proc.stderr[:160] if proc else detail2)}"
            )
        else:
            expected_path = str(wt0.resolve() / "opencode.jsonc")
            project = next(
                (d for d in docs if isinstance(d, dict) and d.get("path") == expected_path),
                None,
            )
            if not project:
                paths = [d.get("path") for d in docs if isinstance(d, dict)]
                problems2.append(f"project document {expected_path} not in {paths}")
            else:
                info = project.get("info", {})
                provider = info.get("providers", {}).get("local-rocm", {})
                if provider.get("settings", {}).get("baseURL") != cfg.LLM_URL:
                    problems2.append("provider baseURL mismatch")
                model = info.get("model", {})
                if model != {"providerID": "local-rocm", "model": "qwen4-35b-a3b"}:
                    problems2.append(f"model mismatch: {model}")
                servers = info.get("mcp", {}).get("servers", {})
                if set(servers) != {"playwright", "chrome-devtools"}:
                    problems2.append(f"mcp servers: {set(servers)}")
                for name in ("playwright", "chrome-devtools"):
                    server = servers.get(name, {})
                    if server.get("codemode") is not False:
                        problems2.append(f"{name} codemode != false")
                pw_cmd = servers.get("playwright", {}).get("command", [])
                cdp0 = f"http://127.0.0.1:{cfg.slots[0]['cdp_port']}"
                if "--cdp-endpoint" not in pw_cmd or pw_cmd[pw_cmd.index("--cdp-endpoint") + 1] != cdp0:
                    problems2.append("playwright cdp endpoint mismatch")
        r.record(
            "PASS" if not problems2 else "FAIL", "OC-02", "opencode debug config",
            "project opencode.jsonc loaded with provider/model/MCP semantics"
            if not problems2 else "; ".join(problems2),
        )

        # OC-03
        problems3: list[str] = []
        for slot_idx in (0, min(3, cfg.BOTS - 1)):
            wt = r.root / cfg.slots[slot_idx]["worktree"]
            try:
                proc = subprocess.run(
                    [opencode_bin, "--standalone", "debug", "agents"],
                    cwd=str(wt), capture_output=True, text=True, timeout=60,
                )
                agents = json.loads(proc.stdout) if proc.returncode == 0 else None
            except Exception as exc:  # noqa: BLE001
                agents = None
                problems3.append(f"qa-{slot_idx}: debug agents error {exc}")
                continue
            if not isinstance(agents, list):
                problems3.append(
                    f"qa-{slot_idx}: debug agents failed rc={proc.returncode} err={proc.stderr[:120]}"
                )
                continue
            by_id = {a.get("id"): a for a in agents if isinstance(a, dict)}
            for aid in ("web3-visual-qa", "perf-debugger"):
                if aid not in by_id:
                    problems3.append(f"qa-{slot_idx}: missing agent {aid}")
                    continue
                agent = by_id[aid]
                if agent.get("model") != {
                    "id": "qwen4-35b-a3b", "providerID": "local-rocm", "variant": "low",
                }:
                    problems3.append(f"qa-{slot_idx}/{aid}: model={agent.get('model')}")
                perms = agent.get("permissions", [])
                eff_map: dict[tuple[str, str], list[str]] = {}
                for rule in perms:
                    key = (rule.get("action"), rule.get("resource"))
                    eff_map.setdefault(key, []).append(rule.get("effect"))
                if aid == "web3-visual-qa":
                    if agent.get("mode") != "primary" or agent.get("steps") != 50:
                        problems3.append(f"qa-{slot_idx}/{aid}: mode/steps mismatch")
                    for action in ("edit", "shell", "chrome-devtools_*"):
                        if "deny" not in eff_map.get((action, "*"), []):
                            problems3.append(f"{aid}: missing deny {action}")
                    if "allow" not in eff_map.get(("subagent", "perf-debugger"), []):
                        problems3.append(f"{aid}: missing allow subagent perf-debugger")
                else:
                    if agent.get("mode") != "subagent" or agent.get("steps") != 25:
                        problems3.append(f"qa-{slot_idx}/{aid}: mode/steps mismatch")
                    if "deny" not in eff_map.get(("playwright_*", "*"), []):
                        problems3.append(f"{aid}: missing deny playwright_*")
                    if "allow" not in eff_map.get(("chrome-devtools_*", "*"), []):
                        problems3.append(f"{aid}: missing allow chrome-devtools_*")
            # Slot-specific CDP for slot 3
            if slot_idx == 3:
                try:
                    proc_cfg = subprocess.run(
                        [opencode_bin, "--standalone", "debug", "config"],
                        cwd=str(wt), capture_output=True, text=True, timeout=60,
                    )
                    docs3 = json.loads(proc_cfg.stdout) if proc_cfg.returncode == 0 else None
                    expected_path = str(wt.resolve() / "opencode.jsonc")
                    project3 = next(
                        (d for d in (docs3 or []) if isinstance(d, dict) and d.get("path") == expected_path),
                        None,
                    )
                    cdp3 = f"http://127.0.0.1:{cfg.slots[3]['cdp_port']}"
                    pw_cmd3 = (
                        project3.get("info", {}).get("mcp", {}).get("servers", {})
                        .get("playwright", {}).get("command", [])
                        if project3 else []
                    )
                    if "--cdp-endpoint" not in pw_cmd3 or pw_cmd3[pw_cmd3.index("--cdp-endpoint") + 1] != cdp3:
                        problems3.append(f"qa-3: playwright cdp != {cdp3}")
                except Exception as exc:  # noqa: BLE001
                    problems3.append(f"qa-3: debug config error {exc}")
        r.record(
            "PASS" if not problems3 else "FAIL", "OC-03", "opencode debug agents",
            "both custom agents with variant low, steps, permissions; slot-3 CDP wired"
            if not problems3 else "; ".join(problems3[:8]),
        )

    # OC-04 MCP flag help (informational)
    npx = shutil.which("npx")
    if not npx:
        r.record("SKIP", "OC-04", "MCP CLI flags", "npx not available")
    else:
        try:
            pw_help = subprocess.run(
                [npx, "-y", "@playwright/mcp@latest", "--help"],
                capture_output=True, text=True, timeout=90,
            )
            cd_help = subprocess.run(
                [npx, "-y", "chrome-devtools-mcp@latest", "--help"],
                capture_output=True, text=True, timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            r.record("SKIP", "OC-04", "MCP CLI flags", f"npx help unavailable: {exc}")
            return
        if pw_help.returncode != 0 or cd_help.returncode != 0:
            r.record("SKIP", "OC-04", "MCP CLI flags",
                     f"npx help unavailable (rc={pw_help.returncode}/{cd_help.returncode}; offline or npm blocked)")
        else:
            pw_has = "--cdp-endpoint" in (pw_help.stdout + pw_help.stderr)
            cd_has = "--browserUrl" in (cd_help.stdout + cd_help.stderr)
            ok = pw_has and cd_has
            r.record(
                "PASS" if ok else "FAIL", "OC-04", "MCP CLI flags",
                f"playwright --cdp-endpoint={pw_has}, chrome-devtools --browserUrl={cd_has}",
            )


# ---------------------------------------------------------------------------
# Deep tests (L3)
# ---------------------------------------------------------------------------


def _chat_short_latency(cfg: Any, token: str) -> tuple[bool, float]:
    t0 = time.monotonic()
    res = chat(
        cfg,
        [{"role": "user", "content": f"Reply with exactly: {token}"}],
        max_tokens=64, temperature=0.2, timeout=request_timeout(),
    )
    elapsed = time.monotonic() - t0
    return res["status"] == 200 and token in message_content(res.get("data")), elapsed


def suite_deep(r: LiveRunner) -> None:
    cfg = r.cfg
    timeout = max(request_timeout(), 600.0)
    # LLM-D1 long-context slot isolation
    ok_b1, lat1 = _chat_short_latency(cfg, f"IDLE-{nonce()}")
    ok_b2, lat2 = _chat_short_latency(cfg, f"IDLE-{nonce()}")
    if not (ok_b1 and ok_b2):
        r.record("FAIL", "LLM-D1", "long-context slot isolation", "idle baseline short requests failed")
    else:
        idle_avg = (lat1 + lat2) / 2
        needle = f"NEEDLE-{nonce()}"
        filler = "The quick brown fox jumps over the lazy dog. " * 9000
        long_prompt = filler + f"\nThe secret word is {needle}. Reply with exactly: {needle}"
        long_result: dict[str, Any] = {}

        def _long_call() -> None:
            long_result.update(chat(
                cfg,
                [{"role": "user", "content": long_prompt}],
                max_tokens=32, temperature=0.2, timeout=timeout,
            ))

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            fut_long = pool.submit(_long_call)
            time.sleep(1.0)

            def _short(idx: int) -> tuple[bool, float]:
                return _chat_short_latency(cfg, f"SHORT-{nonce()}-{idx}")

            fut_short1 = pool.submit(_short, 1)
            fut_short2 = pool.submit(_short, 2)
            short1 = fut_short1.result(timeout=timeout)
            short2 = fut_short2.result(timeout=timeout)
            fut_long.result(timeout=timeout)
        long_content = message_content(long_result.get("data"))
        long_ok = long_result.get("status") == 200 and needle in long_content
        shorts_ok = short1[0] and short2[0]
        short_avg = (short1[1] + short2[1]) / 2
        latency_ok = short_avg <= 1.5 * idle_avg
        cur_gib, _, _ = pod_memory_gib(cfg)
        restarts = llm_restarts(cfg)
        mem_ok = cur_gib is not None and cur_gib < MAX_POD_MEMORY_GIB
        ok = long_ok and shorts_ok and latency_ok and restarts == 0 and mem_ok
        r.record(
            "PASS" if ok else "FAIL", "LLM-D1", "long-context slot isolation",
            f"needle_ok={long_ok} shorts_ok={shorts_ok} short_avg={short_avg:.2f}s "
            f"idle_avg={idle_avg:.2f}s ratio={short_avg / idle_avg if idle_avg else 0:.2f} "
            f"restarts={restarts} memory={cur_gib if cur_gib is None else round(cur_gib, 1)}GiB",
        )

    # LLM-D2 32K prompt repeat
    filler2 = "The quick brown fox jumps over the lazy dog. " * 3000
    prompt2 = filler2 + f"\nReply with exactly: D2-{nonce()}"

    def _prompt_ms() -> tuple[float, bool, str]:
        t0 = time.monotonic()
        res = post_json(
            cfg.LLM_URL + "/chat/completions",
            build_chat_payload(cfg, [{"role": "user", "content": prompt2}], max_tokens=16, temperature=0.0),
            timeout=timeout,
        )
        wall = time.monotonic() - t0
        tim = response_timings(res.get("data"))
        if isinstance(tim.get("prompt_ms"), (int, float)):
            return float(tim["prompt_ms"]) / 1000.0, True, f"status={res['status']}"
        return wall, False, f"status={res['status']} wall"

    try:
        first, s1, d1 = _prompt_ms()
        second, s2, d2 = _prompt_ms()
        ok_d2 = second < first
        r.record(
            "PASS" if ok_d2 else "FAIL", "LLM-D2", "32K prompt repeat",
            f"first={first:.2f}s second={second:.2f}s ratio={second / first if first else 0:.3f} "
            f"source={'server_timings' if (s1 and s2) else 'wall_clock'} ({d1}, {d2})",
        )
    except Exception as exc:  # noqa: BLE001
        r.record("FAIL", "LLM-D2", "32K prompt repeat", f"error: {exc}")

    # BR-D1 Playwright MCP through real MCP stdio tools
    node, major = _node_bin()
    if not node or major < 22 or not shutil.which("npx"):
        r.record("SKIP", "BR-D1", "Playwright MCP smoke", "node>=22/npx not available")
    elif not fleet.cdp_ready(cfg.slots[0]["cdp_port"], timeout=2):
        r.record("SKIP", "BR-D1", "Playwright MCP smoke", "slot 0 CDP not reachable (fleet down?)")
    else:
        r.record(*_playwright_mcp_smoke(cfg, r.root))

    # OC-D1 headless OpenCode end-to-end
    opencode_bin = shutil.which("opencode")
    if not opencode_bin:
        r.record("SKIP", "OC-D1", "headless OpenCode run", "opencode CLI not installed")
    elif not fleet.cdp_ready(cfg.slots[0]["cdp_port"], timeout=2):
        r.record("SKIP", "OC-D1", "headless OpenCode run", "slot 0 CDP not reachable")
    else:
        wt0 = r.root / cfg.slots[0]["worktree"]
        env = dict(os.environ)
        cmd = [
            opencode_bin, "run", "--standalone", "--format", "json",
            "--agent", "web3-visual-qa",
            "Open data:text/html,<title>oc-ok</title> in the browser and reply with the page title only.",
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=str(wt0), capture_output=True, text=True, timeout=240, env=env
            )
            out = proc.stdout
            ok = proc.returncode == 0 and "oc-ok" in out
            detail = (
                f"rc={proc.returncode} oc-ok_in_output={'oc-ok' in out} "
                f"excerpt={(out or proc.stderr)[-200:]!r}"
            )
            r.record("PASS" if ok else "FAIL", "OC-D1", "headless OpenCode run", detail)
        except subprocess.TimeoutExpired:
            r.record("FAIL", "OC-D1", "headless OpenCode run", "timeout 240s")

    # BR-D2 wallet unlock flow with golden profile + extensions + lock
    ext_root = Path(cfg.EXT_ROOT)
    golden = Path(cfg.GOLDEN_ROOT)
    lock_ok = Path(cfg.EXT_LOCK_PATH).is_file()
    manifests_ok = all((ext_root / w / "manifest.json").is_file() for w in cfg.wallets)
    if not (lock_ok and manifests_ok and golden.is_dir() and any(golden.iterdir())
            and os.environ.get("BB_WALLET_PASSWORD")):
        r.record(
            "SKIP", "BR-D2", "wallet unlock flow",
            "requires verified extensions + lock + non-empty golden profile + BB_WALLET_PASSWORD",
        )
    else:
        r.record("SKIP", "BR-D2", "wallet unlock flow",
                 "operator wallet password flow is interactive; covered by skill playbook, no mainnet keys")


def _playwright_mcp_smoke(cfg: Any, root: Path) -> tuple[str, str, str]:
    """Minimal stdio MCP client: navigate, click button, verify text."""
    import selectors

    page = (
        "data:text/html,"
        + urllib.parse.quote(
            "<title>mcp-ok</title><button id=b onclick=\"document.getElementById('out').textContent='clicked'\">"
            "Go</button><div id=out>initial</div>",
            safe="",
        )
    )
    proc = subprocess.Popen(
        ["npx", "-y", "@playwright/mcp@latest", "--cdp-endpoint",
         f"http://127.0.0.1:{cfg.slots[0]['cdp_port']}"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    assert proc.stdin and proc.stdout

    def send(msg: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def read_response(req_id: int, timeout: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                time.sleep(0.05)
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == req_id:
                return msg
        raise TimeoutError(f"no response for id {req_id}")

    try:
        send({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "bb-deep", "version": "1.0"}},
        })
        read_response(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools_resp = read_response(2)
        names = [t.get("name") for t in tools_resp.get("result", {}).get("tools", [])]
        nav = next((n for n in names if n in ("browser_navigate", "navigate")), None)
        snapshot = next((n for n in names if n in ("browser_snapshot", "snapshot")), None)
        click = next((n for n in names if n in ("browser_click", "click")), None)
        if not (nav and snapshot and click):
            return ("FAIL", "BR-D1", "Playwright MCP smoke", f"missing tools in {names[:12]}")

        def call(req_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            send({"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                  "params": {"name": name, "arguments": arguments}})
            return read_response(req_id, timeout=90.0)

        call(3, nav, {"url": page})
        snap = call(4, snapshot, {})
        snap_text = json.dumps(snap)
        ref_match = re.search(r'button[^\n]*?"?ref"?\s*[:=]\s*"?(e\d+)', snap_text)
        # Prefer parsing structured content lines like `- button "Go" [ref=e3]`.
        ref_match = re.search(r"\[ref=(e\d+)\]", snap_text) or ref_match
        if not ref_match:
            return ("FAIL", "BR-D1", "Playwright MCP smoke", f"no button ref in snapshot excerpt: {snap_text[:200]}")
        ref = ref_match.group(1)
        # Locate the button-specific ref line if multiple refs exist.
        for m in re.finditer(r"button[^\n]{0,120}\[ref=(e\d+)\]", snap_text):
            ref = m.group(1)
            break
        call(5, click, {"element": "Go button", "ref": ref})
        snap2 = call(6, snapshot, {})
        ok = "clicked" in json.dumps(snap2)
        return (
            "PASS" if ok else "FAIL", "BR-D1", "Playwright MCP smoke",
            f"navigate/snapshot/click verified clicked={'clicked' in json.dumps(snap2)} tools={len(names)}",
        )
    except Exception as exc:  # noqa: BLE001
        return ("FAIL", "BR-D1", "Playwright MCP smoke", f"mcp error: {exc}")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def run_live(
    cfg: Any,
    root: Path,
    *,
    suite: str = "all",
    deep: bool = False,
    strict: bool = False,
    allow_reset: bool = False,
    verbose: bool = False,
) -> int:
    r = LiveRunner(cfg, root, strict=strict, allow_reset=allow_reset, verbose=verbose, deep=deep)
    suite_map = [
        ("llm", suite_llm),
        ("browsers", suite_browsers),
        ("isolation", suite_isolation),
        ("fleet", suite_fleet),
        ("opencode", suite_opencode),
    ]
    for name, fn in suite_map:
        if suite in ("all", name):
            try:
                fn(r)
            except Exception as exc:  # noqa: BLE001
                r.record("FAIL", f"{name.upper()}-SUITE", f"{name} suite crashed", f"{type(exc).__name__}: {exc}")
    if deep:
        try:
            suite_deep(r)
        except Exception as exc:  # noqa: BLE001
            r.record("FAIL", "DEEP-SUITE", "deep suite crashed", f"{type(exc).__name__}: {exc}")
    counts = r.counts
    print(
        f"live summary: {counts['PASS']} PASS, {counts['FAIL']} FAIL, "
        f"{counts['SKIP']} SKIP, {counts['WARN']} WARN"
    )
    if strict and counts["SKIP"] > 0:
        print("strict mode: SKIPs count as failures")
    return 1 if (counts["FAIL"] > 0 or (strict and counts["SKIP"] > 0)) else 0
