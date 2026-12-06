# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., All rights reserved.
"""Database-backed provider cache: migration, retention, leases and isolation."""

import asyncio
import json
import sqlite3

import pytest
import pytest_asyncio

from app.atlasclaw.api.service_provider_schemas import load_provider_schema_definition
from app.atlasclaw.bootstrap.startup_helpers import run_alembic_upgrade
from app.atlasclaw.core.provider_cache import CacheNamespaceError, ProviderCache, build_provider_cache
from app.atlasclaw.db.database import DatabaseConfig, init_database

NAMESPACES = {"reports:cve": 86400, "reports:support": None, "reports:disabled": 0}


def _isolate_alembic(monkeypatch):
    """Make migrations/env.py use the test URL instead of the configured database."""
    import app.atlasclaw.core.config as core_config

    def no_config():
        raise RuntimeError("isolated test database")

    monkeypatch.setattr(core_config, "get_config", no_config)


@pytest_asyncio.fixture
async def database(tmp_path, monkeypatch):
    """Create the schema through Alembic exactly as a production node does."""
    _isolate_alembic(monkeypatch)
    config = DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "cache.db"))
    await run_alembic_upgrade(config)
    manager = await init_database(config)
    yield tmp_path / "cache.db"
    await manager.close()


def _age(path, seconds):
    with sqlite3.connect(path) as db:
        db.execute("UPDATE extension_cache_entries SET checked_at = checked_at - ?", (seconds,))


def test_migration_016_creates_cache_table(tmp_path, monkeypatch):
    _isolate_alembic(monkeypatch)
    config = DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "fresh.db"))
    asyncio.run(run_alembic_upgrade(config))
    with sqlite3.connect(tmp_path / "fresh.db") as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    assert "extension_cache_entries" in tables
    assert "extension_cache_policies" not in tables
    assert version == "016"


@pytest.mark.asyncio
async def test_claim_store_hit_and_fenced_late_writer(database):
    cache = ProviderCache("sample", NAMESPACES)
    assert (await cache.claim("reports:cve", "k", "old")).status == "claimed"
    assert (await cache.claim("reports:cve", "k", "new")).status == "busy"
    with sqlite3.connect(database) as db:
        db.execute("UPDATE extension_cache_entries SET lease_until = 0")
    assert (await cache.claim("reports:cve", "k", "new")).status == "claimed"
    assert not await cache.renew("reports:cve", "k", "old")
    assert await cache.store("reports:cve", "k", "old", {"v": 0}) is None
    stored = await cache.store("reports:cve", "k", "new", {"v": 1})
    assert stored.payload == {"v": 1} and stored.expires_at == stored.checked_at + 86400
    claim = await cache.claim("reports:cve", "k", "third")
    assert claim.status == "hit" and claim.entry.payload == {"v": 1}
    assert (await cache.lookup("reports:cve", ["k", "missing"]))["k"].payload == {"v": 1}


@pytest.mark.asyncio
async def test_ttl_expiry_none_and_zero(database):
    cache = ProviderCache("sample", NAMESPACES)
    assert await cache.get_ttl("reports:cve") == 86400
    assert await cache.get_ttl("reports:support") is None
    for namespace in ("reports:cve", "reports:support"):
        await cache.claim(namespace, "k", "w")
        await cache.store(namespace, "k", "w", {"ns": namespace})
    _age(database, 90000)
    assert await cache.lookup("reports:cve", ["k"]) == {}
    support = (await cache.lookup("reports:support", ["k"]))["k"]
    assert support.expires_at is None and support.expires_at_iso is None

    assert (await cache.claim("reports:disabled", "k", "w")).cacheable is False
    assert await cache.put("reports:disabled", "k", {"x": 1}) is None
    assert await cache.lookup("reports:disabled", ["k"]) == {}


@pytest.mark.asyncio
async def test_validator_put_release_and_invalidate(database):
    cache = ProviderCache("sample", NAMESPACES)
    assert await cache.put("reports:support", "k", {"end": "2000-01"})
    stale = lambda entry: entry.payload["end"] > "2001"  # noqa: E731
    assert await cache.lookup("reports:support", ["k"], valid=stale) == {}
    assert (await cache.claim("reports:support", "k", "w", valid=stale)).status == "claimed"
    # A leased key is not overwritten by an unleased derived write.
    assert await cache.put("reports:support", "k", {"end": "2099-01"}) is None
    await cache.release("reports:support", "k", "w")
    assert (await cache.lookup("reports:support", ["k"]))["k"].payload == {"end": "2000-01"}
    assert await cache.invalidate("reports:support", ["k", "k"]) == 1
    assert await cache.lookup("reports:support", ["k"]) == {}


@pytest.mark.asyncio
async def test_concurrent_claims_grant_one_lease(database):
    cache = ProviderCache("sample", NAMESPACES)
    results = await asyncio.gather(*(cache.claim("reports:cve", "k", f"node{i}") for i in range(5)))
    assert sorted(claim.status for claim in results) == ["busy"] * 4 + ["claimed"]


@pytest.mark.asyncio
async def test_lease_inputs_are_validated(database):
    cache = ProviderCache("sample", NAMESPACES)
    with pytest.raises(ValueError):
        await cache.claim("reports:cve", "k", "x" * 33)
    with pytest.raises(ValueError):
        await cache.claim("reports:cve", "k", "owner", lease_seconds=0)
    with pytest.raises(ValueError):
        ProviderCache("p" * 64, {"n" * 130: None})


@pytest.mark.asyncio
async def test_namespaces_are_declared_and_isolated(database):
    first, second = ProviderCache("first", NAMESPACES), ProviderCache("second", NAMESPACES)
    await first.put("reports:cve", "k", {"owner": "first"})
    assert await second.lookup("reports:cve", ["k"]) == {}
    with pytest.raises(CacheNamespaceError):
        await first.lookup("undeclared", ["k"])
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT namespace FROM extension_cache_entries").fetchall() == [("first:reports:cve",)]


def test_manifest_declares_cache_namespaces(tmp_path):
    manifest = tmp_path / "provider.schema.json"
    manifest.write_text(json.dumps({
        "schema_version": 1,
        "provider_type": "sample",
        "catalog": {"display_name": "Sample", "extension_only": True},
        "extensions": {"version": 1, "cache": {"namespaces": {
            "reports:cve": {"default_ttl": 86400},
            "reports:support": {"default_ttl": None},
            "reports:disabled": {"default_ttl": 0},
            "Bad Name": {"default_ttl": 1},
            "negative": {"default_ttl": -5},
        }}},
    }), encoding="utf-8")
    definition = load_provider_schema_definition(manifest)
    assert definition.cache_namespaces == NAMESPACES
    assert isinstance(build_provider_cache(definition), ProviderCache)
