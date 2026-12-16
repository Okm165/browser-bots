"""Single source of truth for llama-server arguments and tunable guardrails.

``build_args(cfg)`` produces the canonical ordered argument list from the
derived configuration. ``validate_args(args, cfg)`` parses an arbitrary list
and returns human-readable problems; an empty list means the args are exactly
the pinned deployment contract (with only the four grid tunables allowed to
vary inside their grids).
"""

from __future__ import annotations

import json
from typing import Any

TUNABLE_GRID: dict[str, tuple[int, ...]] = {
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

REASONING_KWARGS = {"reasoning_effort": "low", "preserve_thinking": True}
REASONING_KWARGS_JSON = json.dumps(REASONING_KWARGS, separators=(",", ":"))

# Required flags that take exactly one value, with their pinned values.
# Derived values are filled in per-config in ``expected_values(cfg)``.
PINNED_VALUE_FLAGS: tuple[str, ...] = (
    "--model",
    "--mmproj",
    "--mmproj-device",
    "--alias",
    "--host",
    "--port",
    "--device",
    "--split-mode",
    "--tensor-split",
    "--fit",
    "-ngl",
    "--n-cpu-moe",
    "-ot",
    "--load-mode",
    "--lazy-mode",
    "-fa",
    "-ctk",
    "-ctv",
    "--parallel",
    "--ctx-size",
    "-b",
    "-ub",
    "--image-max-tokens",
    "--reasoning",
    "--reasoning-format",
    "--chat-template-kwargs",
    "--temp",
    "--top-p",
    "--top-k",
    "--min-p",
    "--presence-penalty",
    "--repeat-penalty",
)

PRESENCE_FLAGS: tuple[str, ...] = (
    "--no-kv-unified",
    "--jinja",
    "--reasoning-preserve",
    "--metrics",
    "--slots",
)

TUNABLE_FLAGS: dict[str, str] = {
    "--threads": "THREADS",
    "--threads-http": "THREADS_HTTP",
    "--cache-ram": "CACHE_RAM_MB",
    "--reasoning-budget": "REASONING_BUDGET",
}

FORBIDDEN_FLAGS: tuple[str, ...] = (
    "--spec-type",
    "--model-draft",
    "--mmap",
    "--no-mmap",
    "--mlock",
    "--direct-io",
    "--kv-unified",
    "--no-mmproj",
    "--no-mmproj-offload",
    "--override-kv",
)
FORBIDDEN_PREFIXES: tuple[str, ...] = ("--spec-draft-",)
FORBIDDEN_SUBSTRINGS: tuple[str, ...] = ("LLAMA_ARG_MLOCK", "LLAMA_ARG_MMAP")
FORBIDDEN_ENV_ASSIGNMENTS: tuple[str, ...] = ("LLAMA_ARG_MLOCK=", "LLAMA_ARG_MMAP=")


def build_args(cfg: Any) -> list[str]:
    """Canonical llama-server args for ``cfg`` in pinned order."""
    return [
        "--model", cfg.MODEL_CONTAINER_PATH,
        "--mmproj", cfg.MMPROJ_CONTAINER_PATH,
        "--mmproj-device", cfg.MMPROJ_DEVICE,
        "--alias", cfg.LLM_ALIAS,
        "--host", "0.0.0.0",
        "--port", "8080",
        "--device", cfg.GPU_DEVICES,
        "--split-mode", "tensor",
        "--tensor-split", cfg.TENSOR_SPLIT,
        "--fit", "off",
        "-ngl", "99",
        "--n-cpu-moe", "0",
        "-ot", "per_layer_token_embd=CPU",
        "--load-mode", "dio",
        "--lazy-mode", "mlock",
        "-fa", "on",
        "-ctk", "q8_0",
        "-ctv", "q8_0",
        "--parallel", str(cfg.SLOTS),
        "--ctx-size", str(cfg.TOTAL_CTX),
        "--no-kv-unified",
        "-b", "2048",
        "-ub", "1024",
        "--image-max-tokens", "1024",
        "--cache-ram", str(cfg.CACHE_RAM_MB),
        "--threads", str(cfg.THREADS),
        "--threads-http", str(cfg.THREADS_HTTP),
        "--jinja",
        "--reasoning", "auto",
        "--reasoning-format", "deepseek",
        "--reasoning-preserve",
        "--reasoning-budget", str(cfg.REASONING_BUDGET),
        "--chat-template-kwargs", REASONING_KWARGS_JSON,
        "--temp", "1.0",
        "--top-p", "0.95",
        "--top-k", "20",
        "--min-p", "0.01",
        "--presence-penalty", "0.5",
        "--repeat-penalty", "1.0",
        "--metrics",
        "--slots",
    ]


def expected_values(cfg: Any) -> dict[str, str]:
    return {
        "--model": cfg.MODEL_CONTAINER_PATH,
        "--mmproj": cfg.MMPROJ_CONTAINER_PATH,
        "--mmproj-device": cfg.MMPROJ_DEVICE,
        "--alias": cfg.LLM_ALIAS,
        "--host": "0.0.0.0",
        "--port": "8080",
        "--device": cfg.GPU_DEVICES,
        "--split-mode": "tensor",
        "--tensor-split": cfg.TENSOR_SPLIT,
        "--fit": "off",
        "-ngl": "99",
        "--n-cpu-moe": "0",
        "-ot": "per_layer_token_embd=CPU",
        "--load-mode": "dio",
        "--lazy-mode": "mlock",
        "-fa": "on",
        "-ctk": "q8_0",
        "-ctv": "q8_0",
        "--parallel": str(cfg.SLOTS),
        "--ctx-size": str(cfg.TOTAL_CTX),
        "-b": "2048",
        "-ub": "1024",
        "--image-max-tokens": "1024",
        "--reasoning": "auto",
        "--reasoning-format": "deepseek",
        "--chat-template-kwargs": REASONING_KWARGS_JSON,
        "--temp": "1.0",
        "--top-p": "0.95",
        "--top-k": "20",
        "--min-p": "0.01",
        "--presence-penalty": "0.5",
        "--repeat-penalty": "1.0",
    }


def _is_flag(token: str) -> bool:
    return token.startswith("-") and token not in ("-", "--")


def _forbidden_hit(token: str) -> bool:
    if token in FORBIDDEN_FLAGS:
        return True
    if any(token.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
        return True
    head = token.split("=", 1)[0]
    return head in FORBIDDEN_FLAGS


def validate_args(args: list[str], cfg: Any) -> list[str]:
    """Return a list of problems; empty list means fully valid."""
    problems: list[str] = []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return ["args must be a list of strings"]

    parsed: dict[str, str | None] = {}
    duplicates: set[str] = set()
    i = 0
    while i < len(args):
        token = args[i]
        if _forbidden_hit(token):
            problems.append(f"forbidden flag present: {token}")
            # Consume a following non-flag value for clarity, then continue.
            i += 1
            if "=" not in token and i < len(args) and not _is_flag(args[i]):
                i += 1
            continue
        if token in FORBIDDEN_SUBSTRINGS or any(s in token for s in FORBIDDEN_SUBSTRINGS):
            problems.append(f"forbidden legacy environment reference: {token}")
            i += 1
            continue
        if not _is_flag(token):
            problems.append(f"unexpected positional token: {token}")
            i += 1
            continue
        if token in parsed:
            duplicates.add(token)
            # Skip its value if any, so parsing stays aligned.
            if token in TUNABLE_FLAGS or token in PINNED_VALUE_FLAGS:
                if i + 1 < len(args) and not _is_flag(args[i + 1]):
                    i += 2
                    continue
            i += 1
            continue
        if token in PRESENCE_FLAGS:
            if i + 1 < len(args) and not _is_flag(args[i + 1]):
                problems.append(f"{token} takes no value (got {args[i + 1]!r})")
                i += 2
                continue
            parsed[token] = None
            i += 1
            continue
        if token in PINNED_VALUE_FLAGS or token in TUNABLE_FLAGS:
            if i + 1 >= len(args) or _is_flag(args[i + 1]):
                problems.append(f"{token} is missing its value")
                i += 1
                continue
            parsed[token] = args[i + 1]
            i += 2
            continue
        problems.append(f"unknown flag: {token}")
        i += 1

    for dup in sorted(duplicates):
        problems.append(f"duplicate flag: {dup}")

    expected = expected_values(cfg)
    for flag in PINNED_VALUE_FLAGS:
        if flag not in parsed:
            problems.append(f"missing required flag: {flag}")
            continue
        value = parsed[flag]
        if flag == "--lazy-mode":
            if value not in ("mlock", "on"):
                problems.append(
                    f"--lazy-mode must be 'mlock' (or documented fallback 'on'), got {value!r}"
                )
            continue
        if flag == "--chat-template-kwargs":
            try:
                got = json.loads(value or "")
            except (json.JSONDecodeError, TypeError):
                problems.append(f"--chat-template-kwargs is not valid JSON: {value!r}")
                continue
            if got != REASONING_KWARGS:
                problems.append(
                    f"--chat-template-kwargs must equal {REASONING_KWARGS_JSON}, got {value!r}"
                )
            continue
        if value != expected[flag]:
            problems.append(f"{flag} must be {expected[flag]!r}, got {value!r}")

    for flag in PRESENCE_FLAGS:
        if flag not in parsed:
            problems.append(f"missing required flag: {flag}")

    for flag, key in TUNABLE_FLAGS.items():
        if flag not in parsed:
            problems.append(f"missing required flag: {flag}")
            continue
        raw = parsed[flag]
        try:
            val = int(raw if raw is not None else "", 10)
        except ValueError:
            problems.append(f"{flag} must be an integer, got {raw!r}")
            continue
        if val not in TUNABLE_GRID[key]:
            problems.append(f"{flag}={val} not in allowed grid {TUNABLE_GRID[key]}")

    # Explicit derived consistency checks (clearer diagnostics than value diffs).
    if "--device" in parsed and parsed["--device"] is not None:
        devices = str(parsed["--device"]).split(",")
        if len(devices) != cfg.GPU_COUNT:
            problems.append(
                f"--device lists {len(devices)} devices but GPU_COUNT={cfg.GPU_COUNT}"
            )
    if "--tensor-split" in parsed and parsed["--tensor-split"] is not None:
        entries = str(parsed["--tensor-split"]).split(",")
        if len(entries) != cfg.GPU_COUNT or any(e != "1" for e in entries):
            problems.append(
                f"--tensor-split must have {cfg.GPU_COUNT} entries all equal to 1"
            )
    if "--parallel" in parsed and parsed["--parallel"] is not None:
        try:
            if int(str(parsed["--parallel"]), 10) != cfg.BOTS:
                problems.append(f"--parallel must equal BOTS={cfg.BOTS}")
        except ValueError:
            pass
    if "--ctx-size" in parsed and parsed["--ctx-size"] is not None:
        try:
            if int(str(parsed["--ctx-size"]), 10) != cfg.BOTS * cfg.SLOT_CTX:
                problems.append(f"--ctx-size must equal BOTS*SLOT_CTX={cfg.BOTS * cfg.SLOT_CTX}")
        except ValueError:
            pass

    # Preserve order while removing exact duplicate messages.
    seen: set[str] = set()
    unique: list[str] = []
    for p in problems:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def args_to_dict(args: list[str]) -> dict[str, str | None]:
    """Best-effort flag map for reporting/analysis (not a validator)."""
    out: dict[str, str | None] = {}
    i = 0
    while i < len(args):
        token = args[i]
        if not _is_flag(token):
            i += 1
            continue
        head = token.split("=", 1)[0]
        if "=" in token:
            out[head] = token.split("=", 1)[1]
            i += 1
        elif token in PRESENCE_FLAGS:
            out[token] = None
            i += 1
        elif i + 1 < len(args) and not _is_flag(args[i + 1]):
            out[token] = args[i + 1]
            i += 2
        else:
            out[token] = None
            i += 1
    return out
