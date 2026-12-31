# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""GHSA-gqjm-9fq9-5v6c: no built-in JWT secret, auth bootstrap fails closed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.atlasclaw.auth.config import AuthConfig
from app.atlasclaw.auth.jwt_token import issue_atlas_token
from app.atlasclaw.bootstrap.app_factory_helpers import setup_auth_middleware_from_config


def _use_auth_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    cfg = tmp_path / f"atlasclaw.{provider}.json"
    cfg.write_text(
        json.dumps(
            {
                "workspace": {"path": str(tmp_path / "ws")},
                "auth": {"provider": provider, "jwt": {"secret_key": "${ATLASCLAW_JWT_SECRET}"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ATLASCLAW_CONFIG", str(cfg))


def test_empty_jwt_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATLASCLAW_JWT_SECRET", raising=False)
    AuthConfig(provider="none").validate_provider_config()
    for provider in ("local", "host_cookie"):
        with pytest.raises(ValueError, match="secret_key"):
            AuthConfig(provider=provider).validate_provider_config()

    monkeypatch.setenv("ATLASCLAW_JWT_SECRET", "simple")
    AuthConfig(provider="local").validate_provider_config()


def test_auth_bootstrap_fails_closed_and_rejects_forged_dev_secret_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ATLASCLAW_JWT_SECRET", raising=False)
    _use_auth_config(tmp_path, monkeypatch, "local")
    with pytest.raises(ValueError, match="secret_key"):
        setup_auth_middleware_from_config(FastAPI())

    monkeypatch.setenv("ATLASCLAW_JWT_SECRET", "deployment-generated-secret")
    forged = issue_atlas_token(
        subject="admin",
        is_admin=True,
        roles=["admin"],
        auth_type="local",
        secret_key="atlasclaw-dev-secret",
        expires_minutes=60,
        issuer="atlasclaw",
    )
    for provider in ("local", "host_cookie"):
        _use_auth_config(tmp_path, monkeypatch, provider)
        app = FastAPI()
        app.add_api_route("/api/users", lambda: {"users": []}, methods=["GET"])
        setup_auth_middleware_from_config(app)
        resp = TestClient(app).get("/api/users", headers={"AtlasClaw-Authenticate": forged})
        assert resp.status_code == 401
