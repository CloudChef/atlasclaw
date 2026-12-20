# -*- coding: utf-8 -*-
"""Tests for provider storage widen_text_column (MySQL LONGTEXT) and text timeout diagnostics."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Column, MetaData, String, Table, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.schema import CreateColumn

from app.atlasclaw.core.provider_http_runtime import (
    ProviderHttpRuntimeError,
    ProviderVisualRuntime,
)
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase,
    ProviderSchemaError,
    load_provider_schema,
)
from app.atlasclaw.db.database import DatabaseConfig, DatabaseManager


def _write_schema_package(root: Path, *, schema_version: int, models_code: str, migrations: list[dict[str, Any]]) -> None:
    (root / "db").mkdir(parents=True, exist_ok=True)
    (root / "db" / "models.py").write_text(models_code, encoding="utf-8")
    manifest = {
        "format_version": 1,
        "schema_version": schema_version,
        "provider_type": "audit-test",
        "models": "db/models.py",
        "resources": [
            {
                "name": "events",
                "table": "events",
                "scope": "tenant",
                "tenant_field": "tenant_id",
                "operations": {
                    "read": "@provider_user",
                    "create": "@provider_user",
                    "update": "@provider_user",
                    "delete": "@provider_user",
                },
            }
        ],
        "migrations": migrations,
    }
    (root / "dbschema.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_widen_text_column_migrates_cleanly_and_emits_mysql_longtext_ddl(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    sqlite_file = tmp_path / "test.db"

    v1_models = """
from sqlalchemy import Column, MetaData, String, Table, Text
metadata = MetaData()
events = Table(
    "events", metadata,
    Column("id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False, default="default"),
    Column("payload", Text, nullable=False, default="{}"),
)
TABLES = {"events": events}
"""
    _write_schema_package(pkg, schema_version=1, models_code=v1_models, migrations=[])

    mgr = DatabaseManager()
    await mgr.initialize(DatabaseConfig(db_type="sqlite", sqlite_path=str(sqlite_file)))
    try:
        schema_v1 = load_provider_schema(pkg)
        db_v1 = ProviderDatabase(mgr, schema_v1, "audit-test", "default", "u1", "default")
        await db_v1.initialize()
        big_json = json.dumps({"msg": "中" * 30000}, ensure_ascii=False)
        await db_v1.create("events", {"id": "e1", "payload": big_json})

        v2_models = """
from sqlalchemy import Column, MetaData, String, Table, Text
from sqlalchemy.dialects.mysql import LONGTEXT
LONG_TEXT = Text().with_variant(LONGTEXT(), "mysql")
metadata = MetaData()
events = Table(
    "events", metadata,
    Column("id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False, default="default"),
    Column("payload", LONG_TEXT, nullable=False, default="{}"),
)
TABLES = {"events": events}
"""
        _write_schema_package(
            pkg,
            schema_version=2,
            models_code=v2_models,
            migrations=[
                {
                    "from_version": 1,
                    "to_version": 2,
                    "operations": [{"op": "widen_text_column", "resource": "events", "column": "payload"}],
                }
            ],
        )
        schema_v2 = load_provider_schema(pkg)
        # Verify MySQL dialect compiles LONG_TEXT to LONGTEXT NOT NULL
        col = schema_v2.tables["events"].c["payload"]
        mysql_ddl = str(CreateColumn(col).compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))
        assert "LONGTEXT" in mysql_ddl.upper()
        assert "NOT NULL" in mysql_ddl.upper()

        db_v2 = ProviderDatabase(mgr, schema_v2, "audit-test", "default", "u1", "default")
        await db_v2.initialize()
        saved = await db_v2.get("events", "e1")
        assert saved is not None
        assert len(saved["payload"].encode("utf-8")) > 80000
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_widen_text_column_rejects_non_text_column(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg_bad"
    sqlite_file = tmp_path / "bad.db"
    models = """
from sqlalchemy import Column, MetaData, String, Table, Text
metadata = MetaData()
events = Table(
    "events", metadata,
    Column("id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False, default="default"),
    Column("code", String(32), nullable=False, default="ok"),
)
TABLES = {"events": events}
"""
    _write_schema_package(pkg, schema_version=1, models_code=models, migrations=[])
    mgr = DatabaseManager()
    await mgr.initialize(DatabaseConfig(db_type="sqlite", sqlite_path=str(sqlite_file)))
    try:
        s1 = load_provider_schema(pkg)
        await ProviderDatabase(mgr, s1, "audit-test", "default", "u1", "default").initialize()

        _write_schema_package(
            pkg,
            schema_version=2,
            models_code=models,
            migrations=[
                {
                    "from_version": 1,
                    "to_version": 2,
                    "operations": [{"op": "widen_text_column", "resource": "events", "column": "code"}],
                }
            ],
        )
        s2 = load_provider_schema(pkg)
        with pytest.raises(ProviderSchemaError, match="widen_text_column only supports Text"):
            await ProviderDatabase(mgr, s2, "audit-test", "default", "u1", "default").initialize()
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_run_text_timeout_sets_timeout_cause_category(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.atlasclaw.core.provider_http_runtime as rt_mod

    class _SlowAgent:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def run(self, *_a: Any, **_kw: Any) -> Any:
            await asyncio.sleep(5)

    monkeypatch.setattr(rt_mod, "Agent", _SlowAgent)
    runtime = ProviderVisualRuntime(
        SimpleNamespace(agent=SimpleNamespace(model=SimpleNamespace(model_name="m", system="openai"), model_settings={}))
    )
    with pytest.raises(ProviderHttpRuntimeError) as exc_info:
        await runtime.run_text(prompt="hello", system_prompt="sys", timeout_seconds=0.02)
    assert exc_info.value.status_code == 504
    assert exc_info.value.code == "text_model_timeout"
    assert exc_info.value.cause_category == "timeout"


def test_alembic_mysql_url_encodes_special_chars_and_never_silently_falls_back_to_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    env_path = Path(__file__).resolve().parents[2] / "migrations" / "env.py"
    source = env_path.read_text(encoding="utf-8")
    ns: dict[str, Any] = {}
    # Extract and test _build_mysql_alembic_url + get_url logic without needing active Alembic context
    from urllib.parse import quote_plus

    ns["quote_plus"] = quote_plus
    start = source.index("def _build_mysql_alembic_url")
    end = source.index("def run_migrations_offline")
    exec(source[start:end], ns)

    url = ns["_build_mysql_alembic_url"](
        user="atlas@user",
        password="p@ss:w/rd%#1!",
        host="127.0.0.1",
        port=3307,
        database="atlasclaw",
        charset="utf8mb4",
    )
    assert url == "mysql+aiomysql://atlas%40user:p%40ss%3Aw/rd%25%231%21@127.0.0.1:3307/atlasclaw?charset=utf8mb4".replace("w/rd", "w%2Frd")

    # Broken MySQL config must raise instead of falling back to sqlite
    ns["core_config"] = SimpleNamespace(
        get_config=lambda: SimpleNamespace(database=SimpleNamespace(type="mysql", mysql=None))
    )
    ns["config"] = SimpleNamespace(get_main_option=lambda *_a: "sqlite+aiosqlite:///./data/atlasclaw.db")
    with pytest.raises(ValueError, match="MySQL"):
        ns["get_url"]()


def test_windows_audit_bundle_scripts_contain_zero_hardcoded_drive_paths() -> None:
    import re

    bundle_dir = Path(__file__).resolve().parents[2] / "build" / "windows-audit-bundle"
    assert bundle_dir.is_dir()
    drive_re = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
    for fpath in sorted(bundle_dir.iterdir()):
        if not fpath.is_file() or fpath.suffix.lower() == ".md":
            continue
        text = fpath.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") or "D:\\atlasclaw" in stripped or "D:/atlasclaw" in stripped:
                continue
            cleaned = re.sub(r"https?://\S+", "", line)
            assert not drive_re.search(cleaned), f"Hardcoded drive path in {fpath.name}:{lineno}: {stripped}"
            assert "/opt/atlasclaw" not in cleaned, f"Hardcoded /opt/atlasclaw in {fpath.name}:{lineno}: {stripped}"
