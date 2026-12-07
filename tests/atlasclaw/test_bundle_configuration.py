# -*- coding: utf-8 -*-
"""Tests for the Windows bundle configuration merger."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[2] / "build" / "windows" / "configure_bundle.py"
SPEC = importlib.util.spec_from_file_location("configure_bundle", SCRIPT.resolve())
assert SPEC and SPEC.loader
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


def provider(root: Path) -> None:
    package = root / "audit-report"
    package.mkdir(parents=True)
    (package / "provider.schema.json").write_text(
        '{"provider_type":"audit-report","catalog":{"requires_config_entry":true}}',
        encoding="utf-8",
    )
    (package / "dbschema.json").write_text("{}", encoding="utf-8")
    (package / "PROVIDER.md").write_text("provider", encoding="utf-8")


def setup_config(tmp_path: Path, value: dict) -> tuple[Path, Path]:
    app = tmp_path / "运行时 root"
    providers = app / "extensions" / "providers"
    provider(providers)
    config = tmp_path / "配置 文件.json"
    config.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return config, app


def test_adds_missing_settings_and_is_byte_idempotent(tmp_path: Path) -> None:
    config, app = setup_config(tmp_path, {"database": {"password": "secret"}})
    assert bundle.configure_bundle(config, app)
    first = config.read_bytes()
    assert not bundle.configure_bundle(config, app)
    assert config.read_bytes() == first
    value = json.loads(first)
    assert value["providers_root"] == str(app / "extensions" / "providers")
    assert value["service_providers"]["audit-report"]["default"]["reports_dir"] == str(
        app / "documents/provider/audit-report/reports"
    )
    assert value["database"] == {"password": "secret"}


def test_preserves_custom_and_blank_values_and_other_nested_data(tmp_path: Path) -> None:
    config, app = setup_config(
        tmp_path,
        {
            "providers_root": "../custom providers",
            "service_providers": {
                "audit-report": {
                    "default": {"reports_dir": "", "customer": {"x": 1}},
                    "production": {"reports_dir": "D:/customer/reports", "token": "secret"},
                },
                "private": {"default": {"token": "secret"}},
            },
            "unknown": {"keep": True},
        },
    )
    custom = config.parent / ".." / "custom providers"
    provider(custom)
    bundle.configure_bundle(config, app)
    value = json.loads(config.read_text(encoding="utf-8"))
    default = value["service_providers"]["audit-report"]["default"]
    assert default["reports_dir"] == ""
    assert default["customer"] == {"x": 1}
    assert Path(default["standards_dir"]).parts[-2:] == ("audit-report", "standards")
    assert value["providers_root"] == "../custom providers"
    assert value["service_providers"]["private"]["default"]["token"] == "secret"
    assert value["service_providers"]["audit-report"]["production"] == {
        "reports_dir": "D:/customer/reports",
        "token": "secret",
    }
    assert value["unknown"] == {"keep": True}


@pytest.mark.parametrize("content", ["{", '{"a":1,"a":2}', "[]"])
def test_invalid_json_fails_without_mutation(tmp_path: Path, content: str) -> None:
    config, app = setup_config(tmp_path, {})
    config.write_text(content, encoding="utf-8")
    before = config.read_bytes()
    with pytest.raises(ValueError):
        bundle.configure_bundle(config, app)
    assert config.read_bytes() == before


def test_invalid_shapes_fail_without_mutation(tmp_path: Path) -> None:
    config, app = setup_config(tmp_path, {"service_providers": []})
    before = config.read_bytes()
    with pytest.raises(ValueError):
        bundle.configure_bundle(config, app)
    assert config.read_bytes() == before


def test_check_validates_without_writing(tmp_path: Path) -> None:
    config, app = setup_config(tmp_path, {})
    before = config.read_bytes()
    assert bundle.configure_bundle(config, app, check=True)
    assert config.read_bytes() == before
    assert not (app / "documents").exists()


def test_check_accepts_staged_package_when_existing_runtime_has_none(tmp_path: Path) -> None:
    app = tmp_path / "runtime"
    config = tmp_path / "atlasclaw.json"
    config.write_text('{"providers_root":"./old providers"}', encoding="utf-8")
    before = config.read_bytes()
    staged = tmp_path / "payload" / "extensions" / "providers"
    provider(staged)
    assert bundle.configure_bundle(config, app, check=True, provider_package=staged / "audit-report")
    assert config.read_bytes() == before
    assert not (app / "documents").exists()


def test_schema_must_explicitly_require_config_entry(tmp_path: Path) -> None:
    config, app = setup_config(tmp_path, {})
    schema = app / "extensions" / "providers" / "audit-report" / "provider.schema.json"
    schema.write_text('{"provider_type":"audit-report","catalog":{}}', encoding="utf-8")
    before = config.read_bytes()
    with pytest.raises(ValueError, match="requires_config_entry"):
        bundle.configure_bundle(config, app)
    assert config.read_bytes() == before


def test_resolves_provider_root_from_sidecar_env_without_rewriting_value(tmp_path: Path) -> None:
    config, app = setup_config(tmp_path, {"providers_root": "${PROVIDERS_HOME}/providers"})
    custom_root = tmp_path / "provider home"
    provider(custom_root / "providers")
    (tmp_path / ".env").write_text(f"PROVIDERS_HOME={custom_root}\n", encoding="utf-8")
    bundle.configure_bundle(config, app)
    assert json.loads(config.read_text(encoding="utf-8"))["providers_root"] == "${PROVIDERS_HOME}/providers"


def test_process_environment_overrides_sidecar_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, app = setup_config(tmp_path, {"providers_root": "${PROVIDERS_HOME}"})
    sidecar_root = tmp_path / "sidecar"
    process_root = tmp_path / "process"
    provider(sidecar_root)
    provider(process_root)
    (tmp_path / ".env").write_text(f"PROVIDERS_HOME={sidecar_root}\n", encoding="utf-8")
    monkeypatch.setenv("PROVIDERS_HOME", str(process_root))
    bundle.configure_bundle(config, app)
    assert json.loads(config.read_text(encoding="utf-8"))["providers_root"] == "${PROVIDERS_HOME}"


def test_unset_provider_root_variable_fails_without_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, app = setup_config(tmp_path, {"providers_root": "${BUNDLE_MISSING_ROOT}"})
    monkeypatch.delenv("BUNDLE_MISSING_ROOT", raising=False)
    before = config.read_bytes()
    with pytest.raises(ValueError, match="BUNDLE_MISSING_ROOT"):
        bundle.configure_bundle(config, app)
    assert config.read_bytes() == before


def test_expands_user_home_in_provider_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "user home"
    provider(home / "providers")
    config, app = setup_config(tmp_path, {"providers_root": "~/providers"})
    monkeypatch.setenv("USERPROFILE", str(home))
    bundle.configure_bundle(config, app)
    assert json.loads(config.read_text(encoding="utf-8"))["providers_root"] == "~/providers"


def test_null_objects_are_treated_as_missing_but_invalid_nested_shapes_fail(tmp_path: Path) -> None:
    config, app = setup_config(tmp_path, {"service_providers": None})
    assert bundle.configure_bundle(config, app)
    value = json.loads(config.read_text(encoding="utf-8"))
    assert "audit-report" in value["service_providers"]

    config.write_text('{"service_providers":{"audit-report":{"default":[]}}}', encoding="utf-8")
    before = config.read_bytes()
    with pytest.raises(ValueError, match="default"):
        bundle.configure_bundle(config, app)
    assert config.read_bytes() == before


def test_missing_provider_package_fails_without_mutation(tmp_path: Path) -> None:
    config = tmp_path / "atlasclaw.json"
    app = tmp_path / "runtime"
    config.write_text("{}", encoding="utf-8")
    before = config.read_bytes()
    with pytest.raises(ValueError, match="incomplete"):
        bundle.configure_bundle(config, app)
    assert config.read_bytes() == before
