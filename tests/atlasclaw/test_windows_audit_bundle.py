# -*- coding: utf-8 -*-
"""Tests for Windows audit-report bundle runtime secret generation and upgrade wiring."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_DIR = REPO_ROOT / "build" / "windows-audit-bundle"


def _load_configure_bundle():
    script_path = BUNDLE_DIR / "configure_bundle.py"
    spec = importlib.util.spec_from_file_location("configure_bundle", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_fake_audit_package(app_root: Path) -> Path:
    pkg = app_root / "extensions" / "providers" / "audit-report"
    ocr = pkg / "skills" / "document-desensitize" / "models"
    ocr.mkdir(parents=True, exist_ok=True)
    (pkg / "PROVIDER.md").write_text("# audit-report\n", encoding="utf-8")
    (pkg / "dbschema.json").write_text("{}", encoding="utf-8")
    (pkg / "provider.schema.json").write_text(
        json.dumps(
            {
                "provider_type": "audit-report",
                "catalog": {"requires_config_entry": True},
            }
        ),
        encoding="utf-8",
    )
    for model_file in (
        "ch_PP-OCRv4_det_infer.onnx",
        "ch_PP-OCRv4_rec_infer.onnx",
        "ppocr_keys_v1.txt",
    ):
        (ocr / model_file).write_bytes(b"ok")
    return pkg


def test_configure_bundle_generates_sidecar_env_and_upgrades_legacy_jwt_secret(
    tmp_path: Path,
) -> None:
    module = _load_configure_bundle()
    app_root = tmp_path / "atlasclaw"
    cfg_dir = app_root / "config"
    cfg_dir.mkdir(parents=True)
    _create_fake_audit_package(app_root)

    cfg_path = cfg_dir / "atlasclaw.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workspace": {"path": str(app_root / "workspace")},
                "auth": {
                    "enabled": True,
                    "provider": "local",
                    "jwt": {"secret_key": "atlasclaw-dev-secret"},
                },
            }
        ),
        encoding="utf-8",
    )

    with patch.dict(os.environ, {}, clear=True):
        # --check mode must not create .env or mutate atlasclaw.json
        assert module.configure_bundle(cfg_path, app_root, check=True) is True
        assert not (cfg_dir / ".env").exists()
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["auth"]["jwt"]["secret_key"] == "atlasclaw-dev-secret"

        # Apply mode writes both config and .env
        assert module.configure_bundle(cfg_path, app_root, check=False) is True
        env_file = cfg_dir / ".env"
        assert env_file.is_file()
        env_vals = dict(
            line.split("=", 1)
            for line in env_file.read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.startswith("#")
        )
        assert env_vals["ATLASCLAW_JWT_SECRET"].strip()
        assert len(base64.b64decode(env_vals["ATLASCLAW_ENCRYPTION_KEY"], validate=True)) == 32
        saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_cfg["auth"]["jwt"]["secret_key"] == "${ATLASCLAW_JWT_SECRET}"

        # Second run is completely idempotent and preserves generated keys
        before_env = env_file.read_text(encoding="utf-8")
        assert module.configure_bundle(cfg_path, app_root, check=False) is False
        assert env_file.read_text(encoding="utf-8") == before_env


def test_configure_bundle_preserves_custom_jwt_and_replaces_quoted_blank_env_keys(
    tmp_path: Path,
) -> None:
    module = _load_configure_bundle()
    app_root = tmp_path / "atlasclaw"
    cfg_dir = app_root / "config"
    cfg_dir.mkdir(parents=True)
    _create_fake_audit_package(app_root)

    cfg_path = cfg_dir / "atlasclaw.json"
    cfg_path.write_text(
        json.dumps(
            {
                "providers_root": str(app_root / "extensions" / "providers"),
                "service_providers": {
                    "audit-report": {
                        "default": {
                            "reports_dir": str(app_root / "r"),
                            "standards_dir": str(app_root / "s"),
                        }
                    }
                },
                "auth": {
                    "enabled": True,
                    "provider": "local",
                    "jwt": {"secret_key": "existing-site-random-jwt-secret"},
                },
            }
        ),
        encoding="utf-8",
    )
    env_file = cfg_dir / ".env"
    env_file.write_text(
        '# comment preserved\nATLASCLAW_JWT_SECRET=""\nATLASCLAW_ENCRYPTION_KEY=\'\'\n',
        encoding="utf-8",
    )

    with patch.dict(os.environ, {}, clear=True):
        assert module.configure_bundle(cfg_path, app_root, check=False) is True
        text = env_file.read_text(encoding="utf-8")
        assert "# comment preserved" in text
        env_vals = dict(
            line.split("=", 1)
            for line in text.splitlines()
            if "=" in line and not line.startswith("#")
        )
        assert env_vals["ATLASCLAW_JWT_SECRET"] not in {"", '""', "''"}
        assert len(base64.b64decode(env_vals["ATLASCLAW_ENCRYPTION_KEY"], validate=True)) == 32
        saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_cfg["auth"]["jwt"]["secret_key"] == "existing-site-random-jwt-secret"

        # Invalid non-32-byte encryption key in .env is rejected during --check
        env_file.write_text(
            "ATLASCLAW_JWT_SECRET=ok\nATLASCLAW_ENCRYPTION_KEY=c2hvcnQ=\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="32 bytes"):
            module.configure_bundle(cfg_path, app_root, check=True)


def test_windows_install_and_upgrade_scripts_wire_reencryption() -> None:
    install_ps1 = (BUNDLE_DIR / "Install-AtlasClaw.ps1").read_text(encoding="utf-8")
    upgrade_ps1 = (BUNDLE_DIR / "Upgrade-AtlasClaw.ps1").read_text(encoding="utf-8")

    assert "secret_key='${ATLASCLAW_JWT_SECRET}'" in install_ps1
    assert "atlasclaw\\app\\atlasclaw\\db\\reencrypt_secrets.py" in install_ps1
    install_cfg_idx = install_ps1.rindex("configure_bundle.py")
    install_alembic_idx = install_ps1.index("'upgrade','head'", install_cfg_idx)
    install_apply_idx = install_ps1.index("'app.atlasclaw.db.reencrypt_secrets','--config',$configPath,'--apply'", install_alembic_idx)
    install_check_idx = install_ps1.index("'app.atlasclaw.db.reencrypt_secrets','--config',$configPath,'--check'", install_apply_idx)
    install_start_idx = install_ps1.index("Start-Service -Name AtlasClaw", install_check_idx)
    assert install_cfg_idx < install_alembic_idx < install_apply_idx < install_check_idx < install_start_idx

    assert "app\\atlasclaw\\db\\reencrypt_secrets.py" in upgrade_ps1
    assert "icacls.exe $configDir" in upgrade_ps1
    cfg_idx = upgrade_ps1.rindex("configure_bundle.py")
    alembic_idx = upgrade_ps1.index("alembic.ini", cfg_idx)
    apply_idx = upgrade_ps1.index("'app.atlasclaw.db.reencrypt_secrets','--config',$config,'--apply'", alembic_idx)
    check_idx = upgrade_ps1.index("'app.atlasclaw.db.reencrypt_secrets','--config',$config,'--check'", apply_idx)
    start_idx = upgrade_ps1.index("Start-Service AtlasClaw", check_idx)
    assert cfg_idx < alembic_idx < apply_idx < check_idx < start_idx
