#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safely merge the audit-report bundle settings into an AtlasClaw config."""

from __future__ import annotations

import argparse
import base64
import binascii
import ctypes
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any

from dotenv import dotenv_values


_LEGACY_JWT_SECRETS = frozenset({
    "atlasclaw-dev-secret",
    "atlasclaw-docker-secret-change-me",
    "change-me-to-a-secure-secret-key",
})
_MANAGED_ENV_KEYS = ("ATLASCLAW_JWT_SECRET", "ATLASCLAW_ENCRYPTION_KEY")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream, object_pairs_hook=_unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"cannot read valid config JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("config root must be a JSON object")
    return value


def _object_at(config: dict[str, Any], key: str) -> dict[str, Any]:
    value = config.get(key)
    if value is None:
        value = {}
        config[key] = value
    if not isinstance(value, dict):
        raise ValueError(f"config field {key!r} must be an object or null")
    return value


def _provider_dir(config: dict[str, Any], config_path: Path, app_root: Path) -> Path:
    if "providers_root" not in config:
        return app_root / "extensions" / "providers"
    root = config["providers_root"]
    if not isinstance(root, str):
        raise ValueError("config field 'providers_root' must be a path string")
    dotenv_path = config_path.parent / ".env"
    sidecar = dotenv_values(dotenv_path) if dotenv_path.is_file() else {}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in os.environ:
            return os.environ[name]
        value = sidecar.get(name)
        if value is None:
            raise ValueError(f"providers_root references missing environment variable: {name}")
        return value

    expanded = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", replace, root)
    path = Path(expanded).expanduser()
    base = path if path.is_absolute() else config_path.parent / path
    return base


def _validate_package(package: Path) -> None:
    required = ("provider.schema.json", "dbschema.json", "PROVIDER.md")
    missing = [name for name in required if not (package / name).is_file()]
    if missing:
        raise ValueError("audit-report provider package is incomplete")
    ocr_dir = package / "skills" / "document-desensitize" / "models"
    required_ocr = (
        "ch_PP-OCRv4_det_infer.onnx",
        "ch_PP-OCRv4_rec_infer.onnx",
        "ppocr_keys_v1.txt",
    )
    missing_ocr = [
        name for name in required_ocr
        if not (ocr_dir / name).is_file() or (ocr_dir / name).stat().st_size <= 0
    ]
    if missing_ocr:
        raise ValueError(
            f"audit-report offline OCR desensitization models are missing: {', '.join(missing_ocr)}"
        )
    try:
        schema = _load_json(package / "provider.schema.json")
    except ValueError as exc:
        raise ValueError("audit-report provider schema is invalid") from exc
    catalog = schema.get("catalog")
    if (
        schema.get("provider_type") != "audit-report"
        or not isinstance(catalog, dict)
        or catalog.get("requires_config_entry") is not True
    ):
        raise ValueError("audit-report provider schema must declare provider_type and catalog.requires_config_entry")


def merge_configuration(config: dict[str, Any], app_root: Path) -> bool:
    """Add only missing bundle keys and replace missing/legacy JWT secret placeholders."""
    changed = False
    if "providers_root" not in config:
        config["providers_root"] = str(app_root / "extensions" / "providers")
        changed = True
    if config.get("service_providers") is None:
        config["service_providers"] = {}
        changed = True
    providers = _object_at(config, "service_providers")
    audit = providers.get("audit-report")
    if audit is None:
        audit = {}
        providers["audit-report"] = audit
    if not isinstance(audit, dict):
        raise ValueError("config field 'service_providers.audit-report' must be an object or null")
    default = audit.get("default")
    if default is None:
        default = {}
        audit["default"] = default
    if not isinstance(default, dict):
        raise ValueError("config field 'service_providers.audit-report.default' must be an object or null")
    for key, folder in (("reports_dir", "reports"), ("standards_dir", "standards")):
        if key not in default:
            default[key] = str(app_root / "documents" / "provider" / "audit-report" / folder)
            changed = True

    auth = config.get("auth")
    if isinstance(auth, dict) and auth.get("enabled", True) is not False:
        provider_name = str(auth.get("provider", "none") or "none").strip().lower()
        if provider_name != "none":
            jwt_cfg = _object_at(auth, "jwt")
            raw_secret = jwt_cfg.get("secret_key")
            norm_secret = raw_secret.strip() if isinstance(raw_secret, str) else ""
            if not norm_secret or norm_secret.lower() in _LEGACY_JWT_SECRETS:
                jwt_cfg["secret_key"] = "${ATLASCLAW_JWT_SECRET}"
                changed = True
    return changed


def _strip_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        val = val[1:-1].strip()
    return val


def _validate_encryption_key_b64(key_b64: str) -> None:
    try:
        decoded = base64.b64decode(key_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"ATLASCLAW_ENCRYPTION_KEY is not valid base64: {exc}") from exc
    if len(decoded) != 32:
        raise ValueError(
            f"ATLASCLAW_ENCRYPTION_KEY must decode to 32 bytes, got {len(decoded)} bytes"
        )


def _atomic_write_bytes(target_path: Path, encoded: bytes) -> None:
    existing = target_path.exists()
    mode = target_path.stat().st_mode if existing else 0o600
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=target_path.parent,
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, mode)
        if os.name == "nt" and existing:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            replace_file = kernel32.ReplaceFileW
            replace_file.argtypes = [
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            replace_file.restype = ctypes.c_int
            if not replace_file(str(target_path), temp_name, None, 0, None, None):
                raise OSError(ctypes.get_last_error(), "ReplaceFileW failed")
        else:
            os.replace(temp_name, target_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def ensure_runtime_env(config_path: Path, check: bool = False) -> bool:
    """Ensure sidecar config/.env contains valid non-empty JWT and encryption keys."""
    dotenv_path = config_path.resolve().parent / ".env"
    kept: list[str] = []
    file_values: dict[str, str] = {}
    dropped_empty = False

    if dotenv_path.is_file():
        lines = dotenv_path.read_text(encoding="utf-8-sig").splitlines()
        for line in lines:
            stripped = line.strip()
            if "=" in stripped and not stripped.startswith("#"):
                raw_key, raw_val = stripped.split("=", 1)
                key = raw_key.strip()
                if key in _MANAGED_ENV_KEYS:
                    val = _strip_env_value(raw_val)
                    if not val:
                        dropped_empty = True
                        continue
                    file_values[key] = val
            kept.append(line)

    env_enc = _strip_env_value(os.environ.get("ATLASCLAW_ENCRYPTION_KEY", ""))
    if env_enc:
        _validate_encryption_key_b64(env_enc)
    if "ATLASCLAW_ENCRYPTION_KEY" in file_values:
        _validate_encryption_key_b64(file_values["ATLASCLAW_ENCRYPTION_KEY"])

    missing: list[str] = []
    if "ATLASCLAW_JWT_SECRET" not in file_values:
        env_jwt = _strip_env_value(os.environ.get("ATLASCLAW_JWT_SECRET", ""))
        missing.append(f"ATLASCLAW_JWT_SECRET={env_jwt or secrets.token_urlsafe(48)}")
    if "ATLASCLAW_ENCRYPTION_KEY" not in file_values:
        generated_enc = env_enc or base64.b64encode(os.urandom(32)).decode("ascii")
        missing.append(f"ATLASCLAW_ENCRYPTION_KEY={generated_enc}")

    needs_write = bool(missing or dropped_empty or not dotenv_path.is_file())
    if needs_write and not check:
        content = ("\n".join([*kept, *missing]) + "\n").encode("utf-8")
        _atomic_write_bytes(dotenv_path, content)
    return needs_write


def configure_bundle(
    config_path: Path,
    app_root: Path,
    check: bool = False,
    provider_package: Path | None = None,
) -> bool:
    config_path = config_path.resolve()
    app_root = app_root.resolve()
    config = _load_json(config_path)
    package = provider_package if provider_package is not None else _provider_dir(config, config_path, app_root) / "audit-report"
    _validate_package(package)
    config_changed = merge_configuration(config, app_root)
    env_changed = ensure_runtime_env(config_path, check=check)
    if config_changed and not check:
        encoded = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write_bytes(config_path, encoded)
    return config_changed or env_changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--app-root", required=True, type=Path)
    parser.add_argument("--provider-package", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        original = _load_json(args.config.resolve())
        resolved_provider_root = _provider_dir(original, args.config.resolve(), args.app_root.resolve())
        changed = configure_bundle(args.config, args.app_root, args.check, args.provider_package)
        print(json.dumps({
            "changed": changed,
            "config": str(args.config.resolve()),
            "providers_root": str(resolved_provider_root.resolve()),
        }, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"changed": False, "config": str(args.config.resolve()), "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
