from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

import scripts.provider_db_init as provider_db_init
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase, ProviderStorageError, _instance_state_key, load_provider_schema,
)
from app.atlasclaw.db.database import DatabaseConfig, init_database


@pytest.mark.asyncio
async def test_explicit_initializer_gates_new_schema_when_declared_legacy_source_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers_root = tmp_path / "providers"
    provider_root = providers_root / "demo"
    provider_root.mkdir(parents=True)
    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    (legacy_root / "legacy.db").write_bytes(b"legacy data")
    (provider_root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"models.py","legacy_sources":[{"config_key":"legacy_dir",'
        '"file":"legacy.db"}],"resources":[]}',
        encoding="utf-8",
    )
    (provider_root / "models.py").write_text("TABLES={}\n", encoding="utf-8")

    config_values = {
        "database": {"type": "sqlite", "sqlite": {"path": str(tmp_path / "core.db")}},
        "service_providers": {"demo": {"default": {"legacy_dir": str(legacy_root)}}},
    }
    config = SimpleNamespace(
        providers_root=str(providers_root),
        workspace=SimpleNamespace(path=str(tmp_path / "workspace")),
        model_dump=lambda **_kwargs: config_values,
    )
    monkeypatch.setattr(provider_db_init, "ConfigManager", lambda _path: SimpleNamespace(load=lambda: config))

    class Manager:
        async def close(self):
            pass

    manager = Manager()
    monkeypatch.setattr(provider_db_init, "init_database", lambda _config: _async_value(manager))
    calls = []

    class ProviderDB:
        def __init__(self, *_args, **_kwargs):
            pass

        async def initialize(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(provider_db_init, "ProviderDatabase", ProviderDB)

    result = await provider_db_init._initialize(str(tmp_path / "atlasclaw.json"), None)

    assert result == 0
    assert calls == [{"allow_migration_required": True, "gate_new_schema": True}]
    calls.clear()
    result = await provider_db_init._initialize(
        str(tmp_path / "atlasclaw.json"), None, verify_only=True,
    )
    assert result == 0
    assert calls == [{"verify_only": True}]


@pytest.mark.asyncio
async def test_initializer_rejects_unselected_empty_instance_before_database_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers_root = tmp_path / "providers"
    provider_root = providers_root / "demo"
    provider_root.mkdir(parents=True)
    (provider_root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"models.py","resources":[]}', encoding="utf-8",
    )
    (provider_root / "models.py").write_text("TABLES={}\n", encoding="utf-8")
    config_values = {"database": {}, "service_providers": {"demo": {"configured": {}}}}
    config = SimpleNamespace(
        providers_root=str(providers_root),
        workspace=SimpleNamespace(path=str(tmp_path / "workspace")),
        model_dump=lambda **_kwargs: config_values,
    )
    monkeypatch.setattr(provider_db_init, "ConfigManager", lambda _path: SimpleNamespace(load=lambda: config))
    calls = []
    monkeypatch.setattr(
        provider_db_init, "init_database",
        lambda _config: calls.append("init") or _async_value(None),
    )

    with pytest.raises(RuntimeError, match="unknown or unselected configured instances"):
        await provider_db_init._initialize(
            str(tmp_path / "atlasclaw.json"), None, {"misspelled"},
        )
    assert calls == []


@pytest.mark.asyncio
async def test_real_initializer_registers_pending_empty_instance_for_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers_root = tmp_path / "providers"
    provider_root = providers_root / "demo"
    provider_root.mkdir(parents=True)
    (provider_root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"models.py","resources":[{"name":"items","table":"items",'
        '"scope":"owner","owner_field":"owner_id","operations":'
        '{"read":"items.read","create":"items.write"}}]}',
        encoding="utf-8",
    )
    (provider_root / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String\n"
        "m=MetaData()\nTABLES={'items':Table('items',m,Column('id',String(64),primary_key=True),"
        "Column('owner_id',String(64),nullable=False),Column('value',String(64),nullable=False))}\n",
        encoding="utf-8",
    )
    config_values = {
        "database": {"type": "sqlite", "sqlite": {"path": str(tmp_path / "core.db")}},
        "service_providers": {"demo": {"first": {}, "empty": {}}},
    }
    config = SimpleNamespace(
        providers_root=str(providers_root),
        workspace=SimpleNamespace(path=str(tmp_path / "workspace")),
        model_dump=lambda **_kwargs: config_values,
    )
    monkeypatch.setattr(provider_db_init, "ConfigManager", lambda _path: SimpleNamespace(load=lambda: config))

    await provider_db_init._initialize(str(tmp_path / "atlasclaw.json"), None)
    await provider_db_init._initialize(str(tmp_path / "atlasclaw.json"), None, {"empty"})

    manager = await init_database(DatabaseConfig.from_config(config_values))
    runtime = ProviderDatabase(
        manager, load_provider_schema(provider_root), "demo", "empty", "user",
        allowed_operations=("items.read", "items.write"),
    )
    try:
        await runtime.initialize()
        created = await runtime.create("items", {"id": "ready", "value": "runtime"})
        assert created["value"] == "runtime"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_verify_only_accepts_ready_sqlite_provider_and_never_initializes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, provider_root = _real_provider_config(tmp_path, monkeypatch)
    await provider_db_init._initialize(str(tmp_path / "atlasclaw.json"), None)
    result = await provider_db_init._initialize(
        str(tmp_path / "atlasclaw.json"), None, verify_only=True,
    )
    assert result == 0


@pytest.mark.asyncio
async def test_verify_only_rejects_migration_required_without_mutating_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, provider_root = _real_provider_config(tmp_path, monkeypatch)
    await provider_db_init._initialize(str(tmp_path / "atlasclaw.json"), None)
    manager = await init_database(DatabaseConfig.from_config(config.model_dump()))
    try:
        schema = load_provider_schema(provider_root)
        database = ProviderDatabase(
            manager, schema, "demo", "default", "tester",
            allowed_operations=("items.read", "items.write"),
        )
        await database.initialize(verify_only=True)
        created = await database.create("items", {"id": "keep", "value": "unchanged"})
        assert created["value"] == "unchanged"
        async with manager.engine.begin() as connection:
            await connection.execute(text(
                "UPDATE atlasclaw_provider_schema_state SET status='migration_required' "
                "WHERE provider_type='demo' AND instance_namespace=:instance"
            ), {"instance": _instance_state_key("default")})
        async with manager.engine.connect() as connection:
            before = await connection.execute(text(
                "SELECT status FROM atlasclaw_provider_schema_state "
                "WHERE provider_type='demo' AND instance_namespace=:instance"
            ), {"instance": _instance_state_key("default")})
            before_status = before.scalar_one()
            before_data = (await connection.execute(text(
                f"SELECT id, value FROM {database._tables['items'].name} WHERE id='keep'"
            ))).one()
        with pytest.raises(ProviderStorageError, match="not verified and activated"):
            await provider_db_init._initialize(
                str(tmp_path / "atlasclaw.json"), None, verify_only=True,
            )
        manager = await init_database(DatabaseConfig.from_config(config.model_dump()))
        async with manager.engine.connect() as connection:
            after_status = (await connection.execute(text(
                "SELECT status FROM atlasclaw_provider_schema_state "
                "WHERE provider_type='demo' AND instance_namespace=:instance"
            ), {"instance": _instance_state_key("default")})).scalar_one()
            after_data = (await connection.execute(text(
                f"SELECT id, value FROM {database._tables['items'].name} WHERE id='keep'"
            ))).one()
        assert before_status == after_status == "migration_required"
        assert before_data == after_data == ("keep", "unchanged")
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_verify_only_rejects_empty_instance_registration_before_database_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _real_provider_config(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        provider_db_init, "init_database",
        lambda _config: calls.append("init") or _async_value(None),
    )
    with pytest.raises(ValueError, match="cannot be combined"):
        await provider_db_init._initialize(
            str(tmp_path / "atlasclaw.json"), None, {"default"}, verify_only=True,
        )
    assert calls == []


def _real_provider_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    providers_root = tmp_path / "providers"
    provider_root = providers_root / "demo"
    provider_root.mkdir(parents=True)
    (provider_root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"models.py","resources":[{"name":"items","table":"items",'
        '"scope":"owner","owner_field":"owner_id","operations":'
        '{"read":"items.read","create":"items.write"}}]}', encoding="utf-8",
    )
    (provider_root / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String\n"
        "m=MetaData()\nTABLES={'items':Table('items',m,Column('id',String(64),primary_key=True),"
        "Column('owner_id',String(64),nullable=False),Column('value',String(64),nullable=False))}\n",
        encoding="utf-8",
    )
    config_values = {
        "database": {"type": "sqlite", "sqlite": {"path": str(tmp_path / "core.db")}},
        "service_providers": {"demo": {"default": {}}},
    }
    config = SimpleNamespace(
        providers_root=str(providers_root),
        workspace=SimpleNamespace(path=str(tmp_path / "workspace")),
        model_dump=lambda **_kwargs: config_values,
    )
    monkeypatch.setattr(provider_db_init, "ConfigManager", lambda _path: SimpleNamespace(load=lambda: config))
    return config, provider_root


async def _async_value(value):
    return value
