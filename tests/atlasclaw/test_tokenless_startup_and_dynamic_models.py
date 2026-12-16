# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""End-to-end tests for tokenless startup, dynamic UI model/token configuration, and RBAC."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


def _write_tokenless_config(
    tmp_path: Path,
    *,
    tokens: list[dict] | None = None,
    heartbeat_enabled: bool = False,
) -> Path:
    workspace_path = tmp_path / "workspace"
    (workspace_path / "users" / "admin").mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "data" / "atlasclaw_tokenless.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    config_payload: dict = {
        "workspace": {"path": str(workspace_path.resolve())},
        "database": {
            "type": "sqlite",
            "sqlite": {"path": str(db_path.resolve())},
        },
        "model": {
            "tokens": tokens if tokens is not None else [],
        },
        "auth": {
            "enabled": True,
            "provider": "local",
            "local": {
                "enabled": True,
                "default_admin_username": "admin",
                "default_admin_password": "AdminPassword123!",
            },
            "jwt": {
                "secret_key": "tokenless-test-jwt-secret-key-for-unit-tests",
                "expires_minutes": 60,
            },
        },
    }
    if heartbeat_enabled:
        config_payload["heartbeat"] = {
            "enabled": True,
            "runtime": {"tick_seconds": 60, "max_concurrent_jobs": 2},
            "agent_turn": {"enabled": True, "every_seconds": 60},
            "channel_connection": {"enabled": False},
        }
    config_path = tmp_path / "atlasclaw.tokenless.json"
    config_path.write_text(
        json.dumps(config_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return config_path


def test_tokenless_startup_dynamic_model_lifecycle_and_rbac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service boots with 0 tokens, enforces RBAC, hot-activates UI model+token, and handles removal."""
    import app.atlasclaw.core.config as config_module
    import app.atlasclaw.main as main_module

    config_path = _write_tokenless_config(
        tmp_path,
        tokens=[
            {
                "id": "template-placeholder",
                "provider": "deepseek",
                "model": "deepseek-chat",
                "base_url": "https://api.deepseek.com",
                "api_key": "YOUR_API_KEY_HERE",
                "api_type": "openai",
            }
        ],
        heartbeat_enabled=True,
    )
    monkeypatch.setenv("ATLASCLAW_CONFIG", str(config_path))
    old_manager = config_module._config_manager
    config_module._config_manager = config_module.ConfigManager(config_path=str(config_path))

    try:
        importlib.reload(main_module)
        with TestClient(main_module.app) as client:
            # 1. Health check succeeds in UNCONFIGURED mode (placeholder token ignored)
            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["status"] == "healthy"
            assert health.json()["model_ready"] is False
            assert health.json()["active_model_count"] == 0

            # 2. Admin logs in via local auth
            login_resp = client.post(
                "/api/auth/local/login",
                json={"username": "admin", "password": "AdminPassword123!"},
            )
            assert login_resp.status_code == 200

            # 3. Model status tells admin that model is not ready and admin can configure models
            status_resp = client.get("/api/agent/model-status")
            assert status_resp.status_code == 200
            assert status_resp.json() == {
                "model_ready": False,
                "active_model_count": 0,
                "can_configure_models": True,
            }

            # 4. Starting a session works, but running an agent turn fails gracefully with 503 model_not_configured
            sess_resp = client.post("/api/sessions", json={"chat_type": "dm"})
            assert sess_resp.status_code == 200
            session_key = sess_resp.json()["session_key"]

            run_resp = client.post(
                "/api/agent/run",
                json={"session_key": session_key, "message": "Hello without model"},
            )
            assert run_resp.status_code == 503
            assert run_resp.json()["detail"]["code"] == "model_not_configured"

            # 5. Create a regular non-admin user and verify management-plane RBAC blocks unauthorized calls
            create_user_resp = client.post(
                "/api/users",
                json={
                    "username": "alice",
                    "password": "UserPassword123!",
                    "display_name": "Alice",
                    "is_admin": False,
                    "roles": {},
                },
            )
            assert create_user_resp.status_code in {200, 201}

            # Use a separate TestClient without re-entering lifespan so it has its own cookie jar
            user_client = TestClient(main_module.app)
            user_login = user_client.post(
                "/api/auth/local/login",
                json={"username": "alice", "password": "UserPassword123!"},
            )
            assert user_login.status_code == 200

            user_status = user_client.get("/api/agent/model-status")
            assert user_status.status_code == 200
            assert user_status.json() == {
                "model_ready": False,
                "active_model_count": 0,
                "can_configure_models": False,
            }

            assert user_client.get("/api/providers").status_code == 403
            assert (
                user_client.post(
                    "/api/providers/fetch-models",
                    json={"provider": "openai", "api_key": "sk-user-probe"},
                ).status_code
                == 403
            )
            assert (
                user_client.post(
                    "/api/model-configs/verify",
                    json={
                        "provider": "openai",
                        "model_id": "gpt-4o-mini",
                        "base_url": "https://api.openai.com/v1",
                        "api_key": "sk-user-probe",
                    },
                ).status_code
                == 403
            )

            # 6. Admin connectivity verify blocks SSRF metadata targets and verifies valid model probe
            ssrf_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "provider": "custom",
                    "model_id": "test-model",
                    "base_url": "http://169.254.169.254/latest/meta-data",
                    "api_key": "real-admin-secret-key",
                },
            )
            assert ssrf_resp.status_code == 422

            from app.atlasclaw.api import model_config_routes

            class _FakeProbeAgent:
                def __init__(self, _model):
                    pass

                async def run(self, _prompt, **_kwargs):
                    return SimpleNamespace(output="OK")

            monkeypatch.setattr(model_config_routes, "Agent", _FakeProbeAgent)
            verify_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "provider": "deepseek",
                    "model_id": "deepseek-chat",
                    "base_url": "https://api.deepseek.com",
                    "api_key": "real-admin-secret-key-9999",
                },
            )
            assert verify_resp.status_code == 200
            assert verify_resp.json()["ok"] is True
            assert verify_resp.json()["latency_ms"] >= 1

            # 7. Admin saves an inactive unbound draft model first -> model_ready stays False
            draft_resp = client.post(
                "/api/model-configs",
                json={
                    "name": "deepseek-prod",
                    "provider": "deepseek",
                    "model_id": "deepseek-chat",
                    "base_url": "https://api.deepseek.com",
                    "is_active": False,
                },
            )
            assert draft_resp.status_code == 201
            draft_body = draft_resp.json()
            model_id = draft_body["id"]
            assert draft_body["credential_status"] == "unbound"
            assert draft_body["has_api_key"] is False
            assert client.get("/api/health").json()["model_ready"] is False

            # 8. Admin binds the API token and activates the model -> immediately transitions to READY without restart
            activate_resp = client.put(
                f"/api/model-configs/{model_id}",
                json={
                    "api_key": "real-admin-secret-key-9999",
                    "is_active": True,
                },
            )
            assert activate_resp.status_code == 200
            active_body = activate_resp.json()
            assert active_body["credential_status"] == "configured"
            assert active_body["has_api_key"] is True
            assert "real-admin-secret-key-9999" not in activate_resp.text

            ready_health = client.get("/api/health").json()
            assert ready_health["model_ready"] is True
            assert ready_health["active_model_count"] == 1
            assert client.get("/api/agent/model-status").json()["model_ready"] is True

            # 8b. Stored API key exfiltration guard: reusing stored key with modified base_url or provider is rejected (400),
            # while verifying the unchanged stored config succeeds (200), and unknown model_config_id returns 404.
            exfil_url_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "model_config_id": model_id,
                    "provider": "deepseek",
                    "model_id": "deepseek-chat",
                    "base_url": "https://attacker.evil.example/v1",
                },
            )
            assert exfil_url_resp.status_code == 400

            exfil_provider_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "model_config_id": model_id,
                    "provider": "custom",
                    "model_id": "deepseek-chat",
                    "base_url": "https://api.deepseek.com",
                },
            )
            assert exfil_provider_resp.status_code == 400

            missing_id_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "model_config_id": "nonexistent-config-id",
                    "provider": "deepseek",
                    "model_id": "deepseek-chat",
                },
            )
            assert missing_id_resp.status_code == 404

            stored_verify_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "model_config_id": model_id,
                    "provider": "deepseek",
                    "model_id": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/",
                },
            )
            assert stored_verify_resp.status_code == 200
            assert stored_verify_resp.json()["ok"] is True

            # 8c. IPv6-mapped metadata SSRF and placeholder API keys are rejected with 422
            ipv6_ssrf_resp = client.post(
                "/api/model-configs/verify",
                json={
                    "provider": "custom",
                    "model_id": "test-model",
                    "base_url": "http://[::ffff:169.254.169.254]/v1",
                    "api_key": "real-admin-secret-key",
                },
            )
            assert ipv6_ssrf_resp.status_code == 422

            placeholder_create_resp = client.post(
                "/api/model-configs",
                json={
                    "name": "bad-placeholder",
                    "provider": "openai",
                    "model_id": "gpt-4o",
                    "api_key": "YOUR_API_KEY_HERE",
                },
            )
            assert placeholder_create_resp.status_code == 422

            # 9. Deleting the last active model succeeds with 204 and cleanly transitions back to UNCONFIGURED
            del_resp = client.delete(f"/api/model-configs/{model_id}")
            assert del_resp.status_code == 204
            after_delete_health = client.get("/api/health").json()
            assert after_delete_health["model_ready"] is False
            assert after_delete_health["active_model_count"] == 0
    finally:
        config_module._config_manager = old_manager


@pytest.mark.asyncio
async def test_provider_visual_runtime_dynamic_availability_and_binding_error_mapping() -> None:
    """ProviderVisualRuntime reflects live TokenPool readiness and preserves 403/404/503 error semantics."""
    from fastapi import HTTPException

    from app.atlasclaw.agent.token_policy import DynamicTokenPolicy
    from app.atlasclaw.auth.guards import AuthorizationContext
    from app.atlasclaw.auth.models import UserInfo
    from app.atlasclaw.core.model_bindings import ModelBindingError
    from app.atlasclaw.core.provider_http_runtime import (
        ProviderHttpRuntimeError,
        ProviderVisualRuntime,
    )
    from app.atlasclaw.core.token_pool import TokenEntry, TokenPool

    pool = TokenPool()
    policy = DynamicTokenPolicy(pool)
    next_exc: Exception | None = None

    class _DynamicResolver:
        token_policy = policy

        async def resolve(self, target, *, authz=None, required_capabilities=None, admission=None):
            if next_exc is not None:
                raise next_exc
            raise ModelBindingError("No available model matches the configured policy for this target")

    runner = SimpleNamespace(agent=None, token_policy=policy)
    authz = AuthorizationContext(user=UserInfo(user_id="alice"), permissions={})
    runtime = ProviderVisualRuntime(
        runner,
        binding_resolver=_DynamicResolver(),
        authz=authz,
        provider_type="markdown-vault",
        provider_instance="default",
        user_id="alice",
    )

    assert runtime.available is False
    assert runtime.model_name == ""

    pool.register_token(
        TokenEntry(
            token_id="dyn-1",
            provider="deepseek",
            model="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="real-key",
        )
    )
    policy.primary_token_id = "dyn-1"
    assert runtime.available is True
    assert runtime.model_name == "deepseek-chat"

    for exc_to_raise, expected_status, expected_code in (
        (ModelBindingError("Provider 'crm.prod' is not registered or is disabled"), 403, "provider_disabled"),
        (ModelBindingError("Provider admission does not match the execution target"), 403, "provider_model_authz_mismatch"),
        (ModelBindingError("Unknown Skill target"), 404, "provider_skill_unavailable"),
        (HTTPException(status_code=403, detail="Forbidden"), 403, "provider_skill_permission_denied"),
        (ModelBindingError("No available vision-capable model matches the configured policy"), 503, "provider_model_unavailable"),
    ):
        next_exc = exc_to_raise
        with pytest.raises(ProviderHttpRuntimeError) as exc_info:
            await runtime.check_model_binding()
        assert exc_info.value.status_code == expected_status
        assert exc_info.value.code == expected_code


def test_preconfigured_atlasclaw_json_llm_continues_to_work_out_of_the_box(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing deployments with LLM configured in atlasclaw.json remain immediately ready on startup."""
    import app.atlasclaw.core.config as config_module
    import app.atlasclaw.main as main_module

    workspace_dir = tmp_path / "workspace-preconfigured"
    db_path = tmp_path / "data-preconfigured" / "atlasclaw.db"
    config_path = tmp_path / "atlasclaw-preconfigured.json"
    config_path.write_text(
        json.dumps(
            {
                "workspace": {"path": str(workspace_dir)},
                "database": {
                    "type": "sqlite",
                    "sqlite": {"path": str(db_path)},
                },
                "providers_root": str(tmp_path / "providers"),
                "skills_root": str(tmp_path / "skills"),
                "model": {
                    "primary": "file-deepseek",
                    "tokens": [
                        {
                            "id": "file-deepseek",
                            "provider": "deepseek",
                            "model": "deepseek-chat",
                            "base_url": "https://api.deepseek.com",
                            "api_key": "existing-file-secret-key-1234",
                            "api_type": "openai",
                        },
                        {
                            "id": "incomplete-entry-without-api-key",
                            "provider": "openai",
                            "model": "gpt-4o",
                        },
                    ],
                },
                "auth": {
                    "provider": "local",
                    "local": {
                        "enabled": True,
                        "default_admin_username": "admin",
                        "default_admin_password": "AdminPassword123!",
                    },
                    "jwt": {
                        "secret_key": "test-jwt-secret-key-for-preconfigured-suite",
                        "expires_minutes": 60,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ATLASCLAW_CONFIG", str(config_path))
    old_manager = config_module._config_manager
    config_module._config_manager = config_module.ConfigManager(config_path=str(config_path))
    try:
        importlib.reload(main_module)
        with TestClient(main_module.app) as client:
            health = client.get("/api/health").json()
            assert health["status"] == "healthy"
            assert health["model_ready"] is True
            assert health["active_model_count"] == 1

            login = client.post(
                "/api/auth/local/login",
                json={"username": "admin", "password": "AdminPassword123!"},
            )
            assert login.status_code == 200

            status_body = client.get("/api/agent/model-status").json()
            assert status_body["model_ready"] is True
            assert status_body["active_model_count"] == 1

            models_list = client.get("/api/model-configs").json()
            assert len(models_list["file_models"]) == 2
            usable_file_model = next(m for m in models_list["file_models"] if m["name"] == "file-deepseek")
            unbound_file_model = next(
                m for m in models_list["file_models"] if m["name"] == "incomplete-entry-without-api-key"
            )
            assert usable_file_model["is_active"] is True
            assert usable_file_model["credential_status"] == "configured"
            assert "existing-file-secret-key-1234" not in json.dumps(models_list)
            assert unbound_file_model["is_active"] is False
            assert unbound_file_model["credential_status"] == "unbound"
    finally:
        config_module._config_manager = old_manager
