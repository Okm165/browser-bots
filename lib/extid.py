"""Deterministic Chromium extension IDs and extension lock verification.

Chrome derives an unpacked extension ID from the public key in manifest.json:
take the DER public key (base64 in ``manifest["key"]``), SHA-256 it, keep the
first 32 hex characters (16 bytes), and map hex digits 0-9a-f to letters a-p.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

_HEX_TO_AP = str.maketrans("0123456789abcdef", "abcdefghijklmnop")


def extension_id_from_key(key_b64: str) -> str:
    try:
        der = base64.b64decode(key_b64, validate=True)
    except Exception as exc:
        raise ValueError(f"manifest key is not valid base64: {exc}") from exc
    digest_hex = hashlib.sha256(der).hexdigest()[:32]
    return digest_hex.translate(_HEX_TO_AP)


def extension_id_from_manifest(manifest: dict[str, Any]) -> str:
    key = manifest.get("key")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("manifest.json has no 'key' field")
    return extension_id_from_key(key)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_manifest(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("manifest.json is not a JSON object")
    return data


def verify_extensions(ext_root: Path | str, wallets: list[str]) -> list[dict[str, str]]:
    """Verify lock, archive digests, unpacked manifests and IDs.

    Returns rows ``{"wallet", "status" (PASS/FAIL/SKIP), "detail"}``.
    Missing lock/extensions yield SKIP rows (operator input absent); a present
    but inconsistent lock yields FAIL rows.
    """
    root = Path(ext_root)
    lock_path = root / "extensions.lock.json"
    if not lock_path.exists():
        return [
            {
                "wallet": w,
                "status": "SKIP",
                "detail": f"extensions not supplied: {lock_path} missing",
            }
            for w in wallets
        ]
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [{"wallet": "*", "status": "FAIL", "detail": f"invalid lock JSON: {exc}"}]
    if not isinstance(lock, dict):
        return [{"wallet": "*", "status": "FAIL", "detail": "lock must be a JSON object"}]

    rows: list[dict[str, str]] = []
    for wallet in wallets:
        entry = lock.get(wallet)
        if not isinstance(entry, dict):
            rows.append(
                {"wallet": wallet, "status": "FAIL", "detail": "missing lock entry"}
            )
            continue
        required = ("version", "archive", "archive_sha256", "extension_id")
        missing = [k for k in required if not isinstance(entry.get(k), str) or not entry[k]]
        if missing:
            rows.append(
                {
                    "wallet": wallet,
                    "status": "FAIL",
                    "detail": f"lock entry missing field(s): {', '.join(missing)}",
                }
            )
            continue
        archive_rel = entry["archive"]
        problems: list[str] = []
        archive_path = (root / archive_rel).resolve()
        try:
            archive_path.relative_to(root.resolve())
        except ValueError:
            problems.append(f"archive path escapes EXT_ROOT: {archive_rel}")
        if not archive_path.is_file():
            problems.append(f"archive not found: {archive_rel}")
        else:
            digest = _sha256_file(archive_path)
            if digest.lower() != entry["archive_sha256"].lower():
                problems.append(
                    f"archive sha256 mismatch (lock {entry['archive_sha256']}, got {digest})"
                )
        manifest_path = root / wallet / "manifest.json"
        if not manifest_path.is_file():
            problems.append(f"unpacked manifest not found: {wallet}/manifest.json")
        else:
            try:
                manifest = load_manifest(manifest_path)
                if str(manifest.get("version", "")) != entry["version"]:
                    problems.append(
                        f"manifest version {manifest.get('version')!r} != lock version {entry['version']!r}"
                    )
                computed = extension_id_from_manifest(manifest)
                if computed != entry["extension_id"]:
                    problems.append(
                        f"computed extension id {computed} != lock id {entry['extension_id']}"
                    )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                problems.append(f"manifest error: {exc}")
        if problems:
            rows.append({"wallet": wallet, "status": "FAIL", "detail": "; ".join(problems)})
        else:
            rows.append(
                {
                    "wallet": wallet,
                    "status": "PASS",
                    "detail": f"version={entry['version']} id={entry['extension_id']}",
                }
            )
    return rows
