# -*- coding: utf-8 -*-
"""Focused unit tests for PostgreSQL support with schema isolation."""

from __future__ import annotations

import importlib.util, json, sys
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Column, MetaData, String, Table, UniqueConstraint
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.exc import IntegrityError, OperationalError

from app.atlasclaw.core.config import ConfigManager
from app.atlasclaw.core.provider_cache import ProviderCache, _is_retryable_cache_error
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase, ProviderSchema, ResourcePolicy,
    _bounded_identifier, _identifier_limit, _is_provider_storage_conflict,
)
from app.atlasclaw.db.database import DatabaseConfig, DatabaseManager
from app.atlasclaw.db.reencrypt_secrets import _load_database_config

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class _PgErr(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.args, self.sqlstate, self.pgcode = (), code, code


def _pg_cfg(tmp_path: Path, **ov: Any) -> dict[str, Any]:
    ca = tmp_path / "ca.pem"
    ca.write_text("CA", encoding="utf-8")
    return {"database": {"type": "postgresql", "postgresql": {
        "host": "192.0.2.48", "port": 5432, "database": "app_db", "schema": "tenant_data",
        "user": "app_user", "password": "p@ss%w/rd^#1!", "sslmode": "verify-full", "sslrootcert": str(ca), **ov,
    }}}


@pytest.mark.parametrize("raw_text", [
    json.dumps({"database": {"type": "postgresql", "postgresql": {"password": "${ATLASCLAW_TEST_SECRET}", "host": "h", "database": "d", "user": "u", "sslcert": "/a.crt"}}}),
    json.dumps({"workspace": {"path": 123}, "database": {"type": "postgresql", "postgresql": {"password": "${ATLASCLAW_TEST_SECRET}", "host": "h", "database": "d", "user": "u", "sslmode": "disable"}}}),
    '{"database": {"type": "postgresql", "postgresql": {"password": "${ATLASCLAW_TEST_SECRET}"',
])
def test_config_fail_closed_and_secret_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw_text: str
) -> None:
    secret = "TOP_SECRET_CANARY_98765"
    monkeypatch.setenv("ATLASCLAW_TEST_SECRET", secret)
    cfg = tmp_path / "atlasclaw.json"
    cfg.write_text(raw_text, encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        ConfigManager(config_path=str(cfg)).load()
    out = capsys.readouterr()
    assert secret not in str(exc_info.value) and secret not in (out.out + out.err)


def test_database_config_and_path_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in ({"database": False}, {"database": {"type": "oracle"}}, _pg_cfg(tmp_path, schema="bad!"), _pg_cfg(tmp_path, schema=0)):
        with pytest.raises(ValueError):
            DatabaseConfig.from_config(bad)
    assert DatabaseConfig.from_config(_pg_cfg(tmp_path, schema="   ")).schema_name is None
    db_cfg = DatabaseConfig.from_config(_pg_cfg(tmp_path))
    assert (db_cfg.get_engine_url().drivername, db_cfg.schema_name) == ("postgresql+psycopg", "tenant_data")
    assert "p@ss" not in db_cfg.get_redacted_url() and db_cfg.get_connect_args()["options"] == '-csearch_path="tenant_data"'

    cfg_dir, sq_dir, cwd_dir = tmp_path / "conf", tmp_path / "sq_conf", tmp_path / "cwd"
    for d in (cfg_dir / "tls", sq_dir, cwd_dir):
        d.mkdir(parents=True)
    (cfg_dir / "tls" / "root.pem").write_text("CA", encoding="utf-8")
    (cfg_dir / "atlasclaw.json").write_text(json.dumps(_pg_cfg(tmp_path, sslrootcert="./tls/root.pem")), encoding="utf-8")
    (sq_dir / "atlasclaw.json").write_text(json.dumps({"database": {"type": "sqlite", "sqlite": {"path": "   "}}}), encoding="utf-8")
    monkeypatch.chdir(cwd_dir)
    assert _load_database_config(str(cfg_dir / "atlasclaw.json"))[0].postgresql_sslrootcert == str((cfg_dir / "tls" / "root.pem").resolve())
    assert ConfigManager(config_path=str(sq_dir / "atlasclaw.json")).load().database.sqlite.path == str((sq_dir / "data" / "atlasclaw.db").resolve())


@pytest.mark.asyncio
async def test_schema_verification_and_alembic_transaction_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def _bad_conn():
        yield SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: "public")))

    eng = SimpleNamespace(connect=_bad_conn, dispose=AsyncMock())
    monkeypatch.setattr("app.atlasclaw.db.database.create_async_engine", lambda *_a, **_kw: eng)
    mgr = DatabaseManager()
    monkeypatch.setattr(mgr, "_engine", None)
    with pytest.raises(RuntimeError, match="missing or inaccessible"):
        await mgr.initialize(DatabaseConfig.from_config(_pg_cfg(tmp_path)))
    assert eng.dispose.await_count == 1 and not mgr.is_initialized

    ev: dict[str, Any] = {"sql": []}
    fctx = SimpleNamespace(
        config=SimpleNamespace(config_file_name=None, attributes={"atlasclaw_db_config": DatabaseConfig.from_config(_pg_cfg(tmp_path))}, get_main_option=lambda _k, d="": d),
        is_offline_mode=lambda: True, begin_transaction=nullcontext, run_migrations=lambda: None,
        configure=lambda **kw: ev.update(kw=kw, in_tx=kw["connection"].in_transaction() if "connection" in kw else False),
        execute=lambda sql: ev["sql"].append(sql),
    )
    monkeypatch.setitem(sys.modules, "alembic", SimpleNamespace(context=fctx))
    spec = importlib.util.spec_from_file_location("test_alembic_env", PROJECT_ROOT / "migrations" / "env.py")
    assert spec and spec.loader
    env_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(env_mod)
    tx = {"on": False, "rb": False}
    env_mod.do_run_migrations(SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"), in_transaction=lambda: tx["on"],
        execute=lambda _s: (tx.update(on=True), SimpleNamespace(scalar_one_or_none=lambda: "tenant_data"))[1],
        rollback=lambda: tx.update(rb=True, on=False),
    ), target_schema="tenant_data")
    assert ev["sql"] == ['SET search_path TO "tenant_data"'] and tx["rb"] and not ev["in_tx"] and ev["kw"]["version_table_schema"] == "tenant_data"


@pytest.mark.asyncio
async def test_provider_cache_and_storage_pg_contracts() -> None:
    assert (_identifier_limit("mysql"), _identifier_limit("postgresql"), len(_bounded_identifier("a" * 80, max_length=63))) == (64, 63, 63)
    assert all(_is_retryable_cache_error(OperationalError("s", {}, _PgErr(c))) and _is_provider_storage_conflict(OperationalError("s", {}, _PgErr(c)), "postgresql") for c in ("40P01", "40001", "55P03"))
    assert not _is_provider_storage_conflict(OperationalError("s", {}, _PgErr("23505")), "postgresql")

    sqls: list[str] = []
    comp = lambda s: str(s.compile(dialect=pg_dialect.dialect())).upper()  # noqa: E731
    pg_bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    await ProviderCache._lock_entry(SimpleNamespace(get_bind=lambda: pg_bind, execute=AsyncMock(
        side_effect=lambda s: (sqls.append(comp(s)), SimpleNamespace(scalar_one=lambda: None))[1])), "ns", "h")
    assert "ON CONFLICT" in sqls[0] and "DO NOTHING" in sqls[0]

    tname, ops = "very_long_provider_table_name_for_pg_namedatalen_63_check", {"create": "c", "read": "r", "update": "u", "delete": "d"}
    tbl = Table(tname, MetaData(), Column("id", String(64), primary_key=True), Column("owner_id", String(64), nullable=False), Column("code", String(64), nullable=False), UniqueConstraint("code", name="uq_code"))
    class _Mgr:
        is_initialized, engine, _config = True, pg_bind, SimpleNamespace(db_type="postgresql", schema_name="tenant_data")
    db = ProviderDatabase(_Mgr(), ProviderSchema("sample", 1, 1, Path("m.py"), {"record": ResourcePolicy("record", tname, "owner", ops, "owner_id")}, {"record": tbl}), "sample", "inst-1", "u1", allowed_operations=tuple(ops.values()))
    await db.initialize(read_only=True)
    assert len(db._tables["record"].name) == 63
    sqls.clear()
    row = {"id": "r1", "owner_id": "u1", "code": "C1", "instance_namespace": db.namespace_for("record")}
    sess = SimpleNamespace(bind=pg_bind, execute=AsyncMock(side_effect=lambda s, *_a: (sqls.append(comp(s)), SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row)))[1]))
    tok = db._session_var.set(sess)
    try:
        await db.create_if_absent("record", {"id": "r1", "code": "C1"})
        await db.create_or_get_by_unique_key("record", {"id": "r2", "code": "C1"}, ["code"])
        assert "ON CONFLICT (ID, INSTANCE_NAMESPACE) DO NOTHING" in sqls[0] and "FOR UPDATE" in sqls[1] and "FOR UPDATE" in sqls[3]
        sess.execute = AsyncMock(side_effect=IntegrityError("insert", {}, _PgErr("23505")))
        with pytest.raises(IntegrityError):
            await db.create_if_absent("record", {"id": "r1", "code": "C1"})
    finally:
        db._session_var.reset(tok)
