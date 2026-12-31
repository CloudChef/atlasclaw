# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Tests for the legacy default-key re-encryption tool."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from app.atlasclaw.core.encryption import EncryptionService
from app.atlasclaw.db.database import DatabaseConfig, init_database
from app.atlasclaw.db.models import (
    ChannelModel,
    ModelConfigModel,
    ServiceProviderConfigModel,
    TokenModel,
)
from app.atlasclaw.db.reencrypt_secrets import (
    build_legacy_encryption_service,
    find_encrypted_config_paths,
    main as reencrypt_cli_main,
    reencrypt_database_secrets,
)

NEW_KEY = b"N" * 32
LEGACY = build_legacy_encryption_service()
NEW = EncryptionService(key=NEW_KEY)


async def _in_session(db_path: Path, fn):
    mgr = await init_database(DatabaseConfig(db_type="sqlite", sqlite_path=str(db_path)))
    await mgr.create_tables()
    try:
        async with mgr.get_session() as session:
            return await fn(session)
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_reencrypt_all_four_tables_and_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "r.db"

    async def seed(s):
        s.add_all(
            [
                TokenModel(name="t-old", provider="openai", model="gpt", api_key_encrypted=LEGACY.encrypt("sk-1")),
                TokenModel(name="t-new", provider="openai", model="gpt", api_key_encrypted=NEW.encrypt("sk-2")),
                ModelConfigModel(name="m-old", provider="openai", model_id="gpt", api_key=LEGACY.encrypt("sk-3")),
                ServiceProviderConfigModel(provider_type="p", instance_name="i1", config=LEGACY.encrypt_json({"k": "v"})),
                ServiceProviderConfigModel(provider_type="p", instance_name="plain", config={"k": "plain"}),
                ChannelModel(name="c1", type="feishu", config=LEGACY.encrypt_json({"app": "sec"})),
            ]
        )

    await _in_session(db, seed)
    applied = await _in_session(db, lambda s: reencrypt_database_secrets(s, new_service=NEW, apply=True))
    assert (applied.total_legacy, applied.total_migrated, applied.errors) == (4, 4, [])

    async def verify(s):
        assert NEW.decrypt((await s.execute(select(TokenModel.api_key_encrypted).where(TokenModel.name == "t-old"))).scalar_one()) == "sk-1"
        assert NEW.decrypt((await s.execute(select(ModelConfigModel.api_key))).scalar_one()) == "sk-3"
        assert NEW.decrypt_json((await s.execute(select(ServiceProviderConfigModel.config).where(ServiceProviderConfigModel.instance_name == "i1"))).scalar_one()) == {"k": "v"}
        assert NEW.decrypt_json((await s.execute(select(ChannelModel.config))).scalar_one()) == {"app": "sec"}
        return await reencrypt_database_secrets(s, new_service=NEW)

    again = await _in_session(db, verify)
    assert (again.total_legacy, again.errors) == (0, [])


def test_reencrypt_cli_exit_codes_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, cfg = tmp_path / "cli.db", tmp_path / "atlasclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "database": {"type": "sqlite", "sqlite": {"path": str(db)}},
                "model": {"tokens": [{"api_key": "enc:v1:default:ZmFrZQ=="}]},
            }
        ),
        encoding="utf-8",
    )
    assert find_encrypted_config_paths(cfg) == ["model.tokens[0].api_key"]

    legacy_ct = LEGACY.encrypt("sk-legacy")
    other_ct = EncryptionService(key=b"O" * 32).encrypt("sk-other")

    async def seed(s):
        s.add_all(
            [
                TokenModel(name="good", provider="openai", model="gpt", api_key_encrypted=legacy_ct),
                TokenModel(name="bad", provider="openai", model="gpt", api_key_encrypted=other_ct),
            ]
        )

    asyncio.run(_in_session(db, seed))
    monkeypatch.setenv("ATLASCLAW_ENCRYPTION_KEY", base64.b64encode(NEW_KEY).decode())
    args = ["--config", str(cfg)]

    # An undecryptable row fails the run and rolls back everything.
    assert reencrypt_cli_main(["--apply", *args]) == 1

    async def good_ct(s):
        return (await s.execute(select(TokenModel.api_key_encrypted).where(TokenModel.name == "good"))).scalar_one()

    assert asyncio.run(_in_session(db, good_ct)) == legacy_ct

    async def drop_bad(s):
        await s.execute(delete(TokenModel).where(TokenModel.name == "bad"))

    asyncio.run(_in_session(db, drop_bad))
    assert reencrypt_cli_main(["--check", *args]) == 1
    assert reencrypt_cli_main(["--apply", *args]) == 0
    assert reencrypt_cli_main(["--check", *args]) == 0


def test_reencrypt_cli_loads_sidecar_dotenv_and_expands_embedded_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    db = data_dir / "sidecar.db"
    cfg = cfg_dir / "atlasclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "database": {
                    "type": "sqlite",
                    "sqlite": {"path": "${TEST_SIDECAR_DATA_DIR}/sidecar.db"},
                }
            }
        ),
        encoding="utf-8-sig",
    )
    (cfg_dir / ".env").write_text(
        f"ATLASCLAW_ENCRYPTION_KEY={base64.b64encode(NEW_KEY).decode('ascii')}\n"
        f"TEST_SIDECAR_DATA_DIR={data_dir.as_posix()}\n",
        encoding="utf-8",
    )

    async def seed(s):
        s.add(TokenModel(name="t-sidecar", provider="openai", model="gpt", api_key_encrypted=LEGACY.encrypt("sk-sidecar")))

    asyncio.run(_in_session(db, seed))
    monkeypatch.delenv("ATLASCLAW_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("TEST_SIDECAR_DATA_DIR", raising=False)

    assert reencrypt_cli_main(["--check", "--config", str(cfg)]) == 1
    assert reencrypt_cli_main(["--apply", "--config", str(cfg)]) == 0
    assert reencrypt_cli_main(["--check", "--config", str(cfg)]) == 0
