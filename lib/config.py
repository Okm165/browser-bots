"""Configuration layers, derivation and validation for browser-bots.

Layers (lowest to highest precedence):
  config/defaults.env   generic, tracked in git
  config/host.env       machine specialization, gitignored (may override any
                        generic key and owns the host-only keys)
  .state/tuned.env      auto-tune winner, gitignored (four tunables only)

The parser is strict: ``KEY=VALUE`` lines, ``#`` comments, no shell evaluation.
Everything else in the stack (manifests, fleet, tests, auto-tune) is derived
from the resulting Config object.
"""

from __future__ import annotations

import ipaddress
import posixpath
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

GENERIC_KEYS = (
    "LLM_NAMESPACE",
    "QA_NAMESPACE",
    "LLM_NAME",
    "LLM_ALIAS",
    "NODE_PORT",
    "BOTS",
    "SLOT_CTX",
    "CDP_PORT_BASE",
    "GUI_PORT_BASE",
    "BROWSER_WIDTH",
    "BROWSER_HEIGHT",
    "MODEL_REPO",
    "MODEL_QUANT",
    "MODEL_FILE",
    "MMPROJ_FILE",
    "LLAMA_IMAGE",
    "CHROMIUM_IMAGE",
    "INIT_IMAGE",
    "WALLETS",
    "THREADS",
    "THREADS_HTTP",
    "CACHE_RAM_MB",
    "REASONING_BUDGET",
)

HOST_ONLY_KEYS = (
    "GPU_COUNT",
    "HOST_DATA_ROOT",
    "HOST_LAN_IP",
    "LOCAL_APP_PORTS",
)

# Host-only keys every host layer must define (LOCAL_APP_PORTS is optional).
HOST_REQUIRED_KEYS = ("GPU_COUNT", "HOST_DATA_ROOT", "HOST_LAN_IP")

TUNABLE_KEYS = ("THREADS", "THREADS_HTTP", "CACHE_RAM_MB", "REASONING_BUDGET")

INT_KEYS = {
    "NODE_PORT",
    "BOTS",
    "SLOT_CTX",
    "CDP_PORT_BASE",
    "GUI_PORT_BASE",
    "BROWSER_WIDTH",
    "BROWSER_HEIGHT",
    "THREADS",
    "THREADS_HTTP",
    "CACHE_RAM_MB",
    "REASONING_BUDGET",
    "GPU_COUNT",
}

KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
WALLET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
INLINE_COMMENT_RE = re.compile(r"\s+#.*$")


class ConfigError(Exception):
    """Raised for missing, malformed or invalid configuration."""


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:  # pragma: no cover - filesystem error
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    for lineno, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        body = INLINE_COMMENT_RE.sub("", line).strip()
        if "=" not in body:
            raise ConfigError(f"{path}:{lineno}: malformed line (expected KEY=VALUE)")
        key, value = body.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not KEY_RE.match(key):
            raise ConfigError(f"{path}:{lineno}: invalid key {key!r}")
        if key in values:
            raise ConfigError(f"{path}:{lineno}: duplicate key {key}")
        # Values are deliberately NOT shell-evaluated or unquoted.
        values[key] = value
    return values


def _check_keys(path: Path, values: dict[str, str], allowed: set[str]) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise ConfigError(f"{path}: unknown key(s): {', '.join(unknown)}")


def _load_defaults(repo_root: Path) -> dict[str, str]:
    path = repo_root / "config" / "defaults.env"
    values = _parse_env_file(path)
    allowed = set(GENERIC_KEYS)
    _check_keys(path, values, allowed)
    missing = [k for k in GENERIC_KEYS if k not in values]
    if missing:
        raise ConfigError(f"{path}: missing key(s): {', '.join(missing)}")
    return values


def _load_host_layer(path: Path) -> dict[str, str]:
    values = _parse_env_file(path)
    allowed = set(GENERIC_KEYS) | set(HOST_ONLY_KEYS)
    _check_keys(path, values, allowed)
    missing = [k for k in HOST_REQUIRED_KEYS if k not in values]
    if missing:
        raise ConfigError(f"{path}: missing host-only key(s): {', '.join(missing)}")
    return values


def _load_tuned_layer(path: Path) -> dict[str, str]:
    values = _parse_env_file(path)
    allowed = set(TUNABLE_KEYS)
    _check_keys(path, values, allowed)
    return values


class Config:
    """Effective configuration with attribute access for keys and derivatives."""

    def __init__(
        self,
        values: dict[str, Any],
        derived: dict[str, Any],
        sources: dict[str, str],
        meta: dict[str, Any],
    ) -> None:
        self._values = dict(values)
        self._derived = dict(derived)
        self._sources = dict(sources)
        self._meta = dict(meta)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._values:
            return self._values[name]
        if name in self._derived:
            return self._derived[name]
        if name in self._meta:
            return self._meta[name]
        raise AttributeError(name)

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return getattr(self, key)
        except AttributeError:
            return default

    @property
    def values(self) -> dict[str, Any]:
        return dict(self._values)

    @property
    def derived(self) -> dict[str, Any]:
        return dict(self._derived)

    @property
    def sources(self) -> dict[str, str]:
        return dict(self._sources)

    @property
    def meta(self) -> dict[str, Any]:
        return dict(self._meta)

    @property
    def slots(self) -> list[dict[str, Any]]:
        return list(self._derived["SLOTS_TABLE"])

    @property
    def local_app_ports(self) -> list[int]:
        return list(self._derived["LOCAL_PORTS"])

    @property
    def wallets(self) -> list[str]:
        return list(self._derived["WALLET_LIST"])

    def as_dict(self) -> dict[str, Any]:
        return {
            "values": self.values,
            "derived": self.derived,
            "sources": self.sources,
            "meta": self.meta,
        }


def _to_int(path_label: str, key: str, value: str) -> int:
    try:
        return int(value, 10)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{path_label}: {key} must be an integer, got {value!r}") from exc


def _build_config(
    defaults: dict[str, str],
    host: dict[str, str],
    tuned: dict[str, str],
    meta: dict[str, Any],
) -> Config:
    values_str: dict[str, str] = {}
    sources: dict[str, str] = {}
    for layer_name, layer in (("defaults", defaults), ("host", host), ("tuned", tuned)):
        for key, value in layer.items():
            values_str[key] = value
            sources[key] = layer_name

    values: dict[str, Any] = {}
    for key, value in values_str.items():
        if key in INT_KEYS:
            values[key] = _to_int(sources[key], key, value)
        else:
            values[key] = value

    cfg = Config(values, {}, sources, meta)
    validate_config(cfg)

    wallet_list = [w.strip() for w in values["WALLETS"].split(",")]
    local_ports: list[int] = []
    if values.get("LOCAL_APP_PORTS", "").strip():
        for part in values["LOCAL_APP_PORTS"].split(","):
            local_ports.append(int(part.strip(), 10))

    model_dir = posixpath.basename(values["MODEL_REPO"].rstrip("/"))
    host_data_root = values["HOST_DATA_ROOT"].rstrip("/") or "/"
    models_root = posixpath.join(host_data_root, ".models")
    ext_root = posixpath.join(host_data_root, ".extensions")
    golden_root = posixpath.join(host_data_root, ".browser-golden-profile")
    model_container_dir = posixpath.join("/models", model_dir)
    model_file = values["MODEL_FILE"]
    shard2_file = (
        model_file.replace("00001-of-00002", "00002-of-00002")
        if "00001-of-00002" in model_file
        else ""
    )

    derived: dict[str, Any] = {
        "SLOTS": values["BOTS"],
        "TOTAL_CTX": values["BOTS"] * values["SLOT_CTX"],
        "GPU_DEVICES": ",".join(f"ROCm{i}" for i in range(values["GPU_COUNT"])),
        "TENSOR_SPLIT": ",".join("1" for _ in range(values["GPU_COUNT"])),
        "MMPROJ_DEVICE": f"ROCm{values['GPU_COUNT'] - 1}",
        "GPU_RESOURCE": str(values["GPU_COUNT"]),
        "MODEL_DIR": model_dir,
        "MODELS_ROOT": models_root,
        "EXT_ROOT": ext_root,
        "GOLDEN_ROOT": golden_root,
        "HOST_MODEL_DIR": posixpath.join(models_root, model_dir),
        "MODEL_CONTAINER_DIR": model_container_dir,
        "MODEL_CONTAINER_PATH": posixpath.join(
            model_container_dir, values["MODEL_QUANT"], model_file
        ),
        "MMPROJ_CONTAINER_PATH": posixpath.join(model_container_dir, values["MMPROJ_FILE"]),
        "MODEL_SHARD1_HOST_PATH": posixpath.join(
            models_root, model_dir, values["MODEL_QUANT"], model_file
        ),
        "MODEL_SHARD2_FILE": shard2_file,
        "MODEL_SHARD2_HOST_PATH": (
            posixpath.join(models_root, model_dir, values["MODEL_QUANT"], shard2_file)
            if shard2_file
            else ""
        ),
        "MMPROJ_HOST_PATH": posixpath.join(models_root, model_dir, values["MMPROJ_FILE"]),
        "EXT_LOCK_PATH": posixpath.join(ext_root, "extensions.lock.json"),
        "LLM_URL": f"http://127.0.0.1:{values['NODE_PORT']}/v1",
        "EXTENSION_FLAGS": ",".join(f"/extensions/{w}" for w in wallet_list),
        "WINDOW_SIZE": f"{values['BROWSER_WIDTH']},{values['BROWSER_HEIGHT']}",
        "WALLET_LIST": wallet_list,
        "LOCAL_PORTS": local_ports,
    }

    slots_table = []
    for i in range(values["BOTS"]):
        cdp_port = values["CDP_PORT_BASE"] + i
        gui_port = values["GUI_PORT_BASE"] + i
        slots_table.append(
            {
                "slot": i,
                "pod": f"chromium-{i}",
                "cdp_port": cdp_port,
                "cdp_url": f"http://127.0.0.1:{cdp_port}",
                "gui_port": gui_port,
                "gui_url": f"https://127.0.0.1:{gui_port}",
                "worktree": f".worktrees/qa-{i}",
                "llm_url": derived["LLM_URL"],
            }
        )
    derived["SLOTS_TABLE"] = slots_table
    for key in derived:
        sources.setdefault(key, "derived")

    return Config(values, derived, sources, meta)


def validate_config(cfg: Config) -> None:
    """Validate bounds and cross-field constraints. Raises ConfigError."""
    problems: list[str] = []

    def check_int(key: str, lo: int, hi: int) -> None:
        val = getattr(cfg, key)
        if not isinstance(val, int) or isinstance(val, bool):
            problems.append(f"{key} must be an integer")
        elif not (lo <= val <= hi):
            problems.append(f"{key}={val} outside allowed range {lo}..{hi}")

    check_int("BOTS", 1, 8)
    check_int("SLOT_CTX", 65536, 262144)
    check_int("GPU_COUNT", 2, 8)
    check_int("NODE_PORT", 30000, 32767)
    check_int("BROWSER_WIDTH", 640, 3840)
    check_int("BROWSER_HEIGHT", 480, 2160)
    check_int("CDP_PORT_BASE", 1, 65535)
    check_int("GUI_PORT_BASE", 1, 65535)

    try:
        from lib.guardrails import TUNABLE_GRID

        for key, grid in TUNABLE_GRID.items():
            val = getattr(cfg, key)
            if val not in grid:
                problems.append(f"{key}={val} not in allowed grid {grid}")
    except Exception as exc:  # pragma: no cover
        problems.append(f"cannot validate tunables: {exc}")

    # Port range checks (only when bases parse as ints).
    bases_ok = all(
        isinstance(getattr(cfg, k, None), int)
        for k in ("CDP_PORT_BASE", "GUI_PORT_BASE", "BOTS")
    )
    if bases_ok:
        bots = cfg.BOTS
        cdp_lo, cdp_hi = cfg.CDP_PORT_BASE, cfg.CDP_PORT_BASE + bots - 1
        gui_lo, gui_hi = cfg.GUI_PORT_BASE, cfg.GUI_PORT_BASE + bots - 1
        if cdp_lo < 1 or cdp_hi > 65535:
            problems.append(f"CDP port range {cdp_lo}..{cdp_hi} invalid")
        if gui_lo < 1 or gui_hi > 65535:
            problems.append(f"GUI port range {gui_lo}..{gui_hi} invalid")
        if max(cdp_lo, gui_lo) <= min(cdp_hi, gui_hi):
            problems.append(
                f"CDP port range {cdp_lo}..{cdp_hi} overlaps GUI range {gui_lo}..{gui_hi}"
            )

    # Wallets.
    wallets = [w.strip() for w in str(cfg.WALLETS).split(",")]
    if not str(cfg.WALLETS).strip() or any(not w for w in wallets):
        problems.append("WALLETS must be a non-empty comma-separated list")
    else:
        for wallet in wallets:
            if wallet in (".", "..") or ".." in wallet or not WALLET_RE.match(wallet):
                problems.append(f"WALLETS entry {wallet!r} is not a safe directory name")
        if len(set(wallets)) != len(wallets):
            problems.append("WALLETS contains duplicates")

    # Host data root.
    host_root = str(cfg.HOST_DATA_ROOT)
    if not host_root.startswith("/") or "\x00" in host_root:
        problems.append(f"HOST_DATA_ROOT must be an absolute path, got {host_root!r}")

    # LAN IP / optional local app ports.
    try:
        ipaddress.IPv4Address(str(cfg.HOST_LAN_IP))
    except ValueError:
        problems.append(f"HOST_LAN_IP is not a valid IPv4 address: {cfg.HOST_LAN_IP!r}")

    local_raw = str(cfg.get("LOCAL_APP_PORTS", "")).strip()
    if local_raw:
        try:
            ports = [int(p.strip(), 10) for p in local_raw.split(",")]
            if not ports or any(p < 1 or p > 65535 for p in ports):
                problems.append("LOCAL_APP_PORTS must list TCP ports 1..65535")
            if any(not p.strip() for p in local_raw.split(",")):
                problems.append("LOCAL_APP_PORTS contains an empty entry")
        except ValueError:
            problems.append(f"LOCAL_APP_PORTS contains a non-numeric port: {local_raw!r}")

    # Required non-empty strings.
    for key in (
        "LLM_NAMESPACE",
        "QA_NAMESPACE",
        "LLM_NAME",
        "LLM_ALIAS",
        "MODEL_REPO",
        "MODEL_QUANT",
        "MODEL_FILE",
        "MMPROJ_FILE",
        "LLAMA_IMAGE",
        "CHROMIUM_IMAGE",
        "INIT_IMAGE",
    ):
        val = str(cfg.get(key, ""))
        if not val.strip():
            problems.append(f"{key} must not be empty")

    if problems:
        raise ConfigError("invalid configuration: " + "; ".join(problems))


def load_config(
    repo_root: Path | str | None = None,
    *,
    require_host: bool = False,
    host_path: Path | str | None = None,
    include_tuned: bool = True,
    allow_example_fallback: bool = True,
) -> Config:
    """Load and validate the layered configuration.

    When ``config/host.env`` is absent:
      * ``require_host=True`` raises ConfigError mentioning ``./bb init-host``;
      * otherwise, if allowed, ``config/host.env.example`` is used as the host
        layer for offline previews and a note is recorded in ``cfg.meta``.
    """
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    defaults = _load_defaults(root)

    meta: dict[str, Any] = {
        "repo_root": str(root),
        "note": "",
        "host_fallback": False,
        "host_layer_present": False,
        "host_layer_path": "",
        "tuned_layer_present": False,
    }

    if host_path is not None:
        hp = Path(host_path)
        if not hp.is_absolute():
            hp = root / hp
        host = _load_host_layer(hp)
        meta["host_layer_present"] = True
        meta["host_layer_path"] = str(hp)
        meta["note"] = f"host layer: {hp}"
    else:
        hp = root / "config" / "host.env"
        if hp.exists():
            host = _load_host_layer(hp)
            meta["host_layer_present"] = True
            meta["host_layer_path"] = str(hp)
            meta["note"] = f"host layer: {hp}"
        elif require_host:
            raise ConfigError(
                f"missing {hp}: run ./bb init-host (or copy config/host.env.example to config/host.env)"
            )
        elif allow_example_fallback and (root / "config" / "host.env.example").exists():
            host = _load_host_layer(root / "config" / "host.env.example")
            meta["host_fallback"] = True
            meta["host_layer_path"] = str(root / "config" / "host.env.example")
            meta["note"] = (
                "config/host.env not found; using config/host.env.example as host layer "
                "(offline preview only — run ./bb init-host for this host)"
            )
        else:
            raise ConfigError(
                f"missing {hp}: run ./bb init-host (or copy config/host.env.example to config/host.env)"
            )

    tuned: dict[str, str] = {}
    tuned_path = root / ".state" / "tuned.env"
    if include_tuned:
        if tuned_path.exists():
            tuned = _load_tuned_layer(tuned_path)
            meta["tuned_layer_present"] = True
            meta["tuned_layer_path"] = str(tuned_path)
        else:
            meta["tuned_layer_path"] = str(tuned_path)

    return _build_config(defaults, host, tuned, meta)


def format_config(cfg: Config) -> str:
    """Human-readable effective config, derivation and source layers."""
    lines: list[str] = []
    if cfg.meta.get("note"):
        lines.append(f"# {cfg.meta['note']}")
    lines.append("# Effective configuration (precedence: defaults < host < tuned)")
    lines.append("")
    lines.append("## Values")
    for key in sorted(cfg.values):
        lines.append(f"{key}={cfg.values[key]}  [{cfg.sources.get(key, '?')}]")
    lines.append("")
    lines.append("## Derived")
    skip = {"SLOTS_TABLE"}
    for key in sorted(cfg.derived):
        if key in skip:
            continue
        val = cfg.derived[key]
        if isinstance(val, list):
            val = ",".join(str(v) for v in val)
        lines.append(f"{key}={val}  [derived]")
    lines.append("")
    lines.append("## Slots")
    for slot in cfg.slots:
        lines.append(
            f"slot {slot['slot']}: pod={slot['pod']} cdp={slot['cdp_url']} "
            f"gui={slot['gui_url']} worktree={slot['worktree']} llm={slot['llm_url']}"
        )
    lines.append("")
    lines.append("## Sources")
    for key in sorted(cfg.sources):
        if key in cfg.values or key in cfg.derived and key != "SLOTS_TABLE":
            lines.append(f"{key} <- {cfg.sources[key]}")
    return "\n".join(lines)


def config_to_json_dict(cfg: Config) -> dict[str, Any]:
    data = cfg.as_dict()
    data["slots"] = cfg.slots
    return data
