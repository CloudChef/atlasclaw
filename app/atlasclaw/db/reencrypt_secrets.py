# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Offline migration tool to re-encrypt secrets written with the former built-in default key.

Usage:
    python -m app.atlasclaw.db.reencrypt_secrets --check
    python -m app.atlasclaw.db.reencrypt_secrets --apply
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.atlasclaw.core.config import ConfigManager
from app.atlasclaw.core.encryption import EncryptionError, EncryptionService, FORMAT_PREFIX
from app.atlasclaw.db.database import DatabaseConfig, init_database
from app.atlasclaw.db.models import (
    ChannelModel,
    ModelConfigModel,
    ServiceProviderConfigModel,
    TokenModel,
)

# Former built-in default key, used only to decrypt data written before the fix.
LEGACY_DEFAULT_ENCRYPTION_KEY = "YXRsYXNjbGF3LWRlZmF1bHQtMzJieXRlLWtleSEhISE="

_ENV_VAR_RE = re.compile(r"\$\{([^}]+)\}")

# (table, model, column, is_json)
_TARGETS = (
    ("tokens", TokenModel, "api_key_encrypted", False),
    ("model_configs", ModelConfigModel, "api_key", False),
    ("service_provider_configs", ServiceProviderConfigModel, "config", True),
    ("channels", ChannelModel, "config", True),
)


@dataclass
class TableStats:
    current: int = 0
    legacy: int = 0
    migrated: int = 0
    skipped: int = 0
    errors: int = 0


@dataclass
class ReencryptReport:
    tables: dict[str, TableStats] = field(
        default_factory=lambda: {name: TableStats() for name, *_ in _TARGETS}
    )
    errors: list[str] = field(default_factory=list)

    @property
    def total_legacy(self) -> int:
        return sum(s.legacy for s in self.tables.values())

    @property
    def total_migrated(self) -> int:
        return sum(s.migrated for s in self.tables.values())


def build_legacy_encryption_service() -> EncryptionService:
    return EncryptionService(key=base64.b64decode(LEGACY_DEFAULT_ENCRYPTION_KEY))


def find_encrypted_config_paths(config_file: Path) -> list[str]:
    """Return dotted JSON paths containing `enc:v1:` values in atlasclaw.json."""
    matches: list[str] = []

    def _walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, f"{prefix}.{k}" if prefix else str(k))
        elif isinstance(node, list):
            for i, item in enumerate(node):
                _walk(item, f"{prefix}[{i}]")
        elif isinstance(node, str) and node.startswith("enc:") and FORMAT_PREFIX in node:
            matches.append(prefix)

    _walk(json.loads(config_file.read_text(encoding="utf-8-sig")), "")
    return matches


def _reencrypt_value(
    value: Any, *, is_json: bool, new: EncryptionService, legacy: EncryptionService
) -> tuple[str, Any]:
    if not isinstance(value, str) or not value.startswith(FORMAT_PREFIX):
        return "skipped", None
    try:
        (new.decrypt_json if is_json else new.decrypt)(value)
        return "current", None
    except EncryptionError:
        pass
    try:
        plaintext = (legacy.decrypt_json if is_json else legacy.decrypt)(value)
    except EncryptionError:
        return "error", None
    return "legacy", (new.encrypt_json if is_json else new.encrypt)(plaintext)


async def reencrypt_database_secrets(
    session: AsyncSession, *, new_service: EncryptionService, apply: bool = False
) -> ReencryptReport:
    """Scan and optionally re-encrypt legacy default-key ciphertexts in one session."""
    legacy = build_legacy_encryption_service()
    report = ReencryptReport()
    for table, model, column, is_json in _TARGETS:
        stats = report.tables[table]
        for row in (await session.execute(select(model))).scalars().all():
            status, replacement = _reencrypt_value(
                getattr(row, column), is_json=is_json, new=new_service, legacy=legacy
            )
            if status == "error":
                stats.errors += 1
                report.errors.append(f"{table}(id={row.id}): failed to decrypt with both keys")
                continue
            setattr(stats, status, getattr(stats, status) + 1)
            if status == "legacy" and apply:
                setattr(row, column, replacement)
                stats.migrated += 1
    return report


def _expand_env_value(obj: Any) -> Any:
    if isinstance(obj, str):
        return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), obj)
    if isinstance(obj, dict):
        return {k: _expand_env_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env_value(item) for item in obj]
    return obj


def _resolve_config_file(config_path: str | None) -> Path:
    explicit = config_path or os.environ.get("ATLASCLAW_CONFIG")
    if explicit:
        return Path(explicit).expanduser().resolve()
    for candidate in ConfigManager.DEFAULT_CONFIG_PATHS:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return path.resolve()
    return Path("atlasclaw.json").expanduser().resolve()


def _load_sidecar_dotenv(cfg_file: Path) -> None:
    dotenv_path = cfg_file.parent / ".env"
    if dotenv_path.is_file():
        load_dotenv(dotenv_path=dotenv_path, override=False)


def _load_database_config(config_path: str | None) -> tuple[DatabaseConfig, Path]:
    """Read the `database` section directly so a broken config never falls back to defaults."""
    cfg_file = _resolve_config_file(config_path)
    _load_sidecar_dotenv(cfg_file)
    raw_db = json.loads(cfg_file.read_text(encoding="utf-8-sig")).get("database")
    if not isinstance(raw_db, dict):
        raise RuntimeError(f"No database section configured in {cfg_file}")

    db_cfg = _expand_env_value(raw_db)
    if db_cfg.get("type", "sqlite") == "sqlite":
        sqlite_cfg = dict(db_cfg.get("sqlite") or {})
        p = Path(sqlite_cfg.get("path") or "./data/atlasclaw.db").expanduser()
        sqlite_cfg["path"] = str(p if p.is_absolute() else (cfg_file.parent / p).resolve())
        db_cfg["sqlite"] = sqlite_cfg
    db_cfg["echo"] = False
    return DatabaseConfig.from_config({"database": db_cfg}), cfg_file


async def _run_cli(args: argparse.Namespace) -> int:
    cfg_file = _resolve_config_file(args.config)
    _load_sidecar_dotenv(cfg_file)
    new_service = EncryptionService()
    db_config, cfg_file = _load_database_config(str(cfg_file))

    db_manager = await init_database(db_config)
    try:
        async with db_manager.get_session() as session:
            report = await reencrypt_database_secrets(session, new_service=new_service, apply=args.apply)
            if not args.apply or report.errors:
                await session.rollback()
    finally:
        await db_manager.close()

    print(f"[reencrypt_secrets] Mode: {'APPLY' if args.apply else 'CHECK'}")
    for name, s in report.tables.items():
        print(f"  - {name}: current={s.current}, legacy={s.legacy}, migrated={s.migrated}, skipped={s.skipped}, errors={s.errors}")

    config_enc_paths = find_encrypted_config_paths(cfg_file)
    if config_enc_paths:
        print("[reencrypt_secrets] WARNING: re-encrypt these `enc:v1:` values in atlasclaw.json manually:", file=sys.stderr)
        for path in config_enc_paths:
            print(f"  - {path}", file=sys.stderr)

    if report.errors:
        print("[reencrypt_secrets] ERROR: decryption failed; rolled back:", file=sys.stderr)
        for err in report.errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    if not args.apply and report.total_legacy:
        print(f"[reencrypt_secrets] Found {report.total_legacy} legacy record(s). Run with --apply.", file=sys.stderr)
        return 1
    print(f"[reencrypt_secrets] OK: migrated={report.total_migrated}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.atlasclaw.db.reencrypt_secrets")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Read-only; exit 1 if legacy or undecryptable rows exist.")
    mode.add_argument("--apply", action="store_true", help="Re-encrypt legacy rows in one transaction.")
    parser.add_argument("--config", default=None, help="Path to atlasclaw.json (defaults to ATLASCLAW_CONFIG).")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run_cli(args))
    except Exception as exc:
        print(f"[reencrypt_secrets] FATAL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
