# -*- coding: utf-8 -*-
"""Tests for manifest-driven provider activation."""

import json
from pathlib import Path

import pytest

from app.atlasclaw.core.provider_activation import provider_is_configured
from app.atlasclaw.core.provider_registry import ServiceProviderRegistry
from app.atlasclaw.core.provider_activation import filter_unconfigured_opt_in_providers
from app.atlasclaw.core.provider_scanner import ProviderScanner
from app.atlasclaw.api.service_provider_schemas import clear_provider_schema_definitions


@pytest.fixture(autouse=True)
def _clear_provider_schema_catalog():
    clear_provider_schema_definitions()
    yield
    clear_provider_schema_definitions()


def _provider(root: Path, *, requires_config_entry: bool) -> Path:
    provider = root / "audit-report"
    provider.mkdir(parents=True)
    (provider / "provider.schema.json").write_text(
        json.dumps({
            "schema_version": 1,
            "provider_type": "audit-report",
            "catalog": {
                "requires_config_entry": requires_config_entry,
                "extension_only": True,
            },
        }),
        encoding="utf-8",
    )
    (provider / "PROVIDER.md").write_text("# Audit report\n", encoding="utf-8")
    return provider


def test_config_entry_gate_requires_named_json_instance(tmp_path: Path) -> None:
    provider = _provider(tmp_path, requires_config_entry=True)
    assert not provider_is_configured(provider, None)
    assert not provider_is_configured(provider, {})
    assert not provider_is_configured(provider, {"audit-report": {}})
    assert provider_is_configured(provider, {"audit-report": {"custom": {}}})


def test_registry_skips_opted_in_provider_but_keeps_regular_extensions(tmp_path: Path) -> None:
    providers = tmp_path / "providers"
    providers.mkdir()
    opted_in = _provider(providers, requires_config_entry=True)
    regular = providers / "regular"
    regular.mkdir()
    (regular / "PROVIDER.md").write_text("# Regular\n", encoding="utf-8")

    registry = ServiceProviderRegistry()
    registry.load_from_directory(providers, service_providers={})
    assert registry.get_template("audit-report") is None
    assert registry.get_template("regular") is not None

    registry = ServiceProviderRegistry()
    registry.load_from_directory(
        providers, service_providers={"audit-report": {"custom": {}}}
    )
    assert registry.get_template("audit-report") is not None


def test_scanner_skips_opted_in_provider_before_importing_auth(tmp_path: Path) -> None:
    providers = tmp_path / "providers"
    providers.mkdir()
    provider = _provider(providers, requires_config_entry=True)
    auth = provider / "auth"
    auth.mkdir()
    (auth / "must_not_load.py").write_text("raise RuntimeError('imported')", encoding="utf-8")

    result = ProviderScanner.scan_providers(providers, service_providers={})
    assert result["auth"] == []
    assert result["errors"] == []


def test_db_only_instance_is_filtered_and_nondefault_json_instance_does_not_add_default(
    tmp_path: Path,
) -> None:
    providers = tmp_path / "providers"
    providers.mkdir()
    _provider(providers, requires_config_entry=True)
    assert filter_unconfigured_opt_in_providers(
        {"audit-report": {"legacy-db": {}}}, {}, providers
    ) == {}

    registry = ServiceProviderRegistry()
    registry.load_from_directory(
        providers, service_providers={"audit-report": {"custom": {}}}
    )
    registry.load_instances_from_config({"audit-report": {"custom": {}}})
    assert registry.list_instances("audit-report") == ["custom"]
    assert registry.get_all_instance_configs() == {"audit-report": {"custom": {}}}


def test_db_config_cannot_register_disabled_package(tmp_path: Path) -> None:
    _provider(tmp_path, requires_config_entry=True)
    registry = ServiceProviderRegistry()
    registry.load_from_directory(tmp_path, service_providers={})
    registry.load_instances_from_config({"audit-report": {"default": {}}})
    assert registry.list_instances("audit-report") == []
    assert registry.get_all_instance_configs() == {}
    assert registry.get_provider_http_routes("audit-report") == ()


@pytest.mark.parametrize("instances", [{}, {"default": None}, {"": {}}, {"default": "invalid"}])
def test_invalid_config_entry_does_not_activate(tmp_path: Path, instances) -> None:
    provider = _provider(tmp_path, requires_config_entry=True)
    assert not provider_is_configured(provider, {"audit-report": instances})


def test_regular_extension_keeps_implicit_default(tmp_path: Path) -> None:
    _provider(tmp_path, requires_config_entry=False)
    registry = ServiceProviderRegistry()
    registry.load_from_directory(tmp_path, service_providers={})
    assert registry.list_instances("audit-report") == ["default"]


@pytest.mark.asyncio
async def test_catalog_filters_db_only_config_relative_to_config_file(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import app.atlasclaw.core.provider_catalog as catalog

    _provider(tmp_path / "providers", requires_config_entry=True)
    config = SimpleNamespace(providers_root="providers", service_providers={})
    monkeypatch.setattr(catalog, "get_config", lambda: config)
    monkeypatch.setattr(catalog, "get_config_path", lambda: tmp_path / "atlasclaw.json")

    async def db_instances(session):
        return {"audit-report": {"default": {}}, "regular": {"main": {}}}

    monkeypatch.setattr(catalog, "build_provider_instances_from_db", db_instances)
    assert await catalog.get_provider_catalog_instances(object()) == {"regular": {"main": {}}}
    config.service_providers = {"audit-report": {"default": {}}}
    assert "audit-report" in await catalog.get_provider_catalog_instances(object())
