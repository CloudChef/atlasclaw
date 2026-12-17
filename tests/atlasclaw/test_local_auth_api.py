# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.atlasclaw.api.deps_context import get_api_context
from app.atlasclaw.api.routes import APIContext, create_router, set_api_context
from app.atlasclaw.auth.config import AuthConfig
from app.atlasclaw.auth.jwt_token import issue_atlas_token
from app.atlasclaw.auth.middleware import AuthMiddleware
from app.atlasclaw.auth.providers.local import LocalAuthProvider
from app.atlasclaw.auth.strategy import AuthStrategy
from app.atlasclaw.db.database import DatabaseConfig, init_database
from app.atlasclaw.db.orm.user import UserService
from app.atlasclaw.db.schemas import UserCreate, UserUpdate
from app.atlasclaw.session.context import ChatType as SessionChatType
from app.atlasclaw.session.context import SessionKey, SessionScope
from app.atlasclaw.session.manager import SessionManager
from app.atlasclaw.session.queue import SessionQueue
from app.atlasclaw.skills.registry import SkillRegistry


def _build_client(tmp_path: Path) -> TestClient:
    ctx = APIContext(
        session_manager=SessionManager(agents_dir=str(tmp_path / "agents")),
        session_queue=SessionQueue(),
        skill_registry=SkillRegistry(),
    )
    set_api_context(ctx)

    app = FastAPI()
    app.include_router(create_router())
    app.state.config = SimpleNamespace(
        auth=AuthConfig(
            provider="local",
            jwt={
                "secret_key": "test-secret",
                "issuer": "atlasclaw-test",
                "header_name": "AtlasClaw-Authenticate",
                "cookie_name": "AtlasClaw-Authenticate",
                "expires_minutes": 60,
            },
        )
    )
    return TestClient(app)



def test_local_login_success(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    resp = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "adminpass1"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["user"]["username"] == "admin"
    assert body["user"]["auth_type"] == "local"
    assert body["token"]
    assert body["header_name"] == "AtlasClaw-Authenticate"
    assert "atlasclaw_session" in resp.cookies
    assert "AtlasClaw-Authenticate" in resp.cookies


    manager_cleanup(manager)


def test_local_login_failure(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    resp = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "wrong"},
    )

    assert resp.status_code == 401
    assert "failed" in resp.json()["detail"]

    manager_cleanup(manager)


def test_local_login_sets_cookie_path_for_base_path(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)
    client.app.state.config.base_path = "/atlasclaw"

    resp = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "adminpass1"},
    )

    assert resp.status_code == 200
    set_cookie_headers = resp.headers.get_list("set-cookie")
    assert any("atlasclaw_session=" in header and "Path=/atlasclaw" in header for header in set_cookie_headers)
    assert any(
        "AtlasClaw-Authenticate=" in header and "Path=/atlasclaw" in header
        for header in set_cookie_headers
    )

    manager_cleanup(manager)


def test_auth_me_requires_valid_jwt(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    login_resp = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "adminpass1"},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["token"]

    me_ok = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": token},
    )
    assert me_ok.status_code == 200
    assert me_ok.json()["user_id"] == "admin"
    assert me_ok.json()["permissions"]["roles"]["view"] is True
    assert me_ok.json()["role_identifiers"] == ["admin"]

    me_fail = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": "bad-token"},
    )
    assert me_fail.status_code == 401

    manager_cleanup(manager)


def test_successful_local_login_auth_me_and_logout_keep_route_responses(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)
    client.app.add_middleware(
        AuthMiddleware,
        strategy=AuthStrategy(
            providers=[LocalAuthProvider()],
            workspace_path=str(tmp_path),
            cache_ttl_seconds=0,
        ),
        auth_config=client.app.state.config.auth,
    )

    login_response = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "adminpass1"},
    )
    assert login_response.status_code == 200
    assert "AtlasClaw-Authenticate" not in login_response.headers
    original_token = login_response.json()["token"]

    me_response = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": original_token},
    )
    assert me_response.status_code == 200
    assert me_response.headers["AtlasClaw-Authenticate"]
    assert me_response.headers["Cache-Control"] == "no-store"

    logout_response = client.get(
        "/api/auth/logout?redirect=false",
        headers={"AtlasClaw-Authenticate": me_response.headers["AtlasClaw-Authenticate"]},
    )
    assert logout_response.status_code == 200
    assert "AtlasClaw-Authenticate" not in logout_response.headers
    assert any(
        "AtlasClaw-Authenticate=\"\"" in header or "AtlasClaw-Authenticate=" in header
        for header in logout_response.headers.get_list("set-cookie")
    )

    manager_cleanup(manager)


def test_auth_me_includes_avatar_from_profile(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    async def _update_profile():
        async with manager.get_session() as session:
            user = await UserService.get_by_username(session, "admin")
            await UserService.update(
                session,
                user.id,
                UserUpdate(
                    display_name="Atlas Admin",
                    avatar_url="/user-content/avatars/admin-profile.png",
                ),
            )

    import asyncio

    asyncio.run(_update_profile())

    login_resp = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "adminpass1"},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["token"]

    me_resp = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": token},
    )
    assert me_resp.status_code == 200
    body = me_resp.json()
    assert body["display_name"] == "Atlas Admin"
    assert body["avatar_url"] == "/user-content/avatars/admin-profile.png"
    assert body["username"] == "admin"

    manager_cleanup(manager)


def test_password_enabled_external_user_cannot_use_local_login(tmp_path):
    import asyncio

    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    async def _create_password_enabled_external_user() -> None:
        async with manager.get_session() as session:
            await UserService.create(
                session,
                UserCreate(
                    username="cmp_user",
                    password="password",
                    display_name="CMP User",
                    roles={"user": True},
                    auth_type="cookie",
                    is_active=True,
                ),
            )

    asyncio.run(_create_password_enabled_external_user())

    login_resp = client.post(
        "/api/auth/local/login",
        json={"username": "cmp_user", "password": "password"},
    )
    assert login_resp.status_code == 401

    manager_cleanup(manager)


def test_auth_me_rejects_inactive_db_user_token(tmp_path):
    import asyncio

    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    async def _prepare_inactive_federated_session() -> tuple[str, str]:
        async with manager.get_session() as session:
            user = await UserService.create(
                session,
                UserCreate(
                    username="disabled-sso@example.com",
                    password=None,
                    display_name="Disabled SSO User",
                    roles={"user": True},
                    auth_type="oidc:test",
                    is_active=False,
                ),
            )

        ctx = get_api_context()
        key = SessionKey(
            agent_id="main",
            channel="web",
            chat_type=SessionChatType.DM,
            user_id=user.id,
        )
        session_key = key.to_string(scope=SessionScope.MAIN)
        session = await ctx.session_manager.get_or_create(session_key)
        session.display_name = "Disabled SSO User"
        return user.id, session_key

    user_id, session_key = asyncio.run(_prepare_inactive_federated_session())

    token = issue_atlas_token(
        subject=user_id,
        is_admin=False,
        roles=["user"],
        auth_type="oidc:test",
        secret_key="test-secret",
        expires_minutes=60,
        issuer="atlasclaw-test",
        additional_claims={"external_subject": "disabled-sso@example.com"},
    )
    client.cookies.set("atlasclaw_session", session_key)

    me_resp = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": token},
    )

    assert me_resp.status_code == 403
    assert "inactive" in me_resp.json()["detail"]

    manager_cleanup(manager)


def test_auth_me_uses_external_subject_for_federated_rbac(tmp_path):
    import asyncio

    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)
    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir(parents=True, exist_ok=True)
    client.app.state.config.workspace = SimpleNamespace(path=str(workspace_path))

    async def _prepare_federated_session() -> str:
        async with manager.get_session() as session:
            await UserService.create(
                session,
                UserCreate(
                    username="sso-user@example.com",
                    password=None,
                    display_name="Workspace SSO User",
                    email="sso-user@example.com",
                    roles={"viewer": True},
                    auth_type="oidc:test",
                    is_active=True,
                ),
            )

        ctx = get_api_context()
        key = SessionKey(
            agent_id="main",
            channel="web",
            chat_type=SessionChatType.DM,
            user_id="shadow-user-1",
        )
        session_key = key.to_string(scope=SessionScope.MAIN)
        session = await ctx.session_manager.get_or_create(session_key)
        session.display_name = "SSO User"
        return session_key

    session_key = asyncio.run(_prepare_federated_session())

    token = issue_atlas_token(
        subject="shadow-user-1",
        is_admin=False,
        roles=[],
        auth_type="oidc:test",
        secret_key="test-secret",
        expires_minutes=60,
        issuer="atlasclaw-test",
        additional_claims={"external_subject": "sso-user@example.com"},
    )
    client.cookies.set("atlasclaw_session", session_key)

    me_resp = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": token},
    )

    assert me_resp.status_code == 200
    body = me_resp.json()
    assert body["user_id"] == "shadow-user-1"
    assert body["username"] == "sso-user@example.com"
    assert body["display_name"] == "Workspace SSO User"
    assert body["role_identifiers"] == ["viewer"]
    assert body["permissions"]["roles"]["view"] is True

    manager_cleanup(manager)


def test_auth_me_does_not_trust_unprovisioned_federated_token_roles(tmp_path):
    import asyncio

    manager = init_database_sync(tmp_path)
    client = _build_client(tmp_path)

    async def _prepare_federated_session() -> str:
        ctx = get_api_context()
        key = SessionKey(
            agent_id="main",
            channel="web",
            chat_type=SessionChatType.DM,
            user_id="shadow-user-1",
        )
        session_key = key.to_string(scope=SessionScope.MAIN)
        session = await ctx.session_manager.get_or_create(session_key)
        session.display_name = "Unprovisioned SSO User"
        return session_key

    session_key = asyncio.run(_prepare_federated_session())
    token = issue_atlas_token(
        subject="shadow-user-1",
        is_admin=True,
        roles=["admin"],
        auth_type="oidc:test",
        secret_key="test-secret",
        expires_minutes=60,
        issuer="atlasclaw-test",
        additional_claims={"external_subject": "unknown-user@example.com"},
    )
    client.cookies.set("atlasclaw_session", session_key)

    me_resp = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": token},
    )

    assert me_resp.status_code == 200
    body = me_resp.json()
    assert body["user_id"] == "shadow-user-1"
    assert body["role_identifiers"] == []
    assert body["roles"] == []
    assert body["is_admin"] is False
    assert body["permissions"]["roles"]["view"] is False
    assert body["permissions"]["users"]["view"] is False

    manager_cleanup(manager)


def _build_host_cookie_client(tmp_path: Path, *, base_path: str = "/atlasclaw") -> TestClient:
    from app.atlasclaw.auth.providers.host_cookie import HostCookieAuthProvider

    ctx = APIContext(
        session_manager=SessionManager(agents_dir=str(tmp_path / "agents")),
        session_queue=SessionQueue(),
        skill_registry=SkillRegistry(),
    )
    set_api_context(ctx)

    auth_config = AuthConfig(
        provider="host_cookie",
        local={"enabled": True},
        jwt={
            "secret_key": "test-secret",
            "issuer": "atlasclaw-test",
            "header_name": "AtlasClaw-Authenticate",
            "cookie_name": "AtlasClaw-Authenticate",
            "expires_minutes": 60,
        },
    )

    app = FastAPI()
    app.include_router(create_router())
    app.state.config = SimpleNamespace(
        base_path=base_path,
        workspace=SimpleNamespace(path=str(tmp_path / "workspace")),
        auth=auth_config,
    )
    host_provider = HostCookieAuthProvider(
        provider_name="host_cookie",
        token_cookie_name="CloudChef-Authenticate",
        subject_cookie_name="cmp_username",
        display_name_cookie_name="cmp_display_name",
    )
    app.add_middleware(
        AuthMiddleware,
        strategy=AuthStrategy(
            providers=[host_provider],
            workspace_path=str(tmp_path / "workspace"),
            cache_ttl_seconds=0,
        ),
        auth_config=auth_config,
    )
    return TestClient(app)


def _issue_genuinely_expired_token() -> str:
    import time
    from unittest.mock import patch

    past_ts = int(time.time()) - 7200
    with patch("app.atlasclaw.auth.jwt_token.time.time", return_value=past_ts):
        return issue_atlas_token(
            subject="admin",
            is_admin=True,
            roles=["admin"],
            auth_type="local",
            secret_key="test-secret",
            expires_minutes=60,
            issuer="atlasclaw-test",
        )


def test_host_cookie_mode_allows_local_login_and_logout_with_expired_jwt_cookie(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_host_cookie_client(tmp_path, base_path="/atlasclaw")

    expired_token = _issue_genuinely_expired_token()

    # 1. Expired HttpOnly cookie on /api/auth/me returns 401 and actively clears stale cookie
    client.cookies.set("AtlasClaw-Authenticate", expired_token)
    me_expired = client.get("/api/auth/me")
    assert me_expired.status_code == 401
    expired_set_cookies = me_expired.headers.get_list("set-cookie")
    assert any(
        "AtlasClaw-Authenticate=" in header and ("Max-Age=0" in header or '=""' in header)
        for header in expired_set_cookies
    )

    # 2. Even if browser still sends expired AtlasClaw-Authenticate cookie on POST /api/auth/local/login,
    # login succeeds and issues a fresh JWT cookie instead of deadlocking with 401.
    client.cookies.set("AtlasClaw-Authenticate", expired_token)
    login_resp = client.post(
        "/api/auth/local/login",
        json={"username": "admin", "password": "adminpass1"},
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["success"] is True
    fresh_token = login_resp.json()["token"]
    assert fresh_token and fresh_token != expired_token

    # 3. Even with an expired JWT cookie or revoked uat_ cookie, /api/auth/logout succeeds (200).
    client.cookies.set("AtlasClaw-Authenticate", expired_token)
    logout_resp = client.get("/api/auth/logout?redirect=false")
    assert logout_resp.status_code == 200
    assert logout_resp.json()["status"] == "logged_out"

    client.cookies.set("AtlasClaw-Authenticate", "uat_revoked_or_invalid_token_123456")
    logout_uat_resp = client.get("/api/auth/logout?redirect=false")
    assert logout_uat_resp.status_code == 200
    assert logout_uat_resp.json()["status"] == "logged_out"

    manager_cleanup(manager)


def test_host_cookie_mode_falls_back_to_valid_host_cookie_when_local_jwt_cookie_expired(tmp_path):
    manager = init_database_sync(tmp_path)
    client = _build_host_cookie_client(tmp_path, base_path="/atlasclaw")

    expired_token = _issue_genuinely_expired_token()

    client.cookies.set("AtlasClaw-Authenticate", expired_token)
    client.cookies.set("CloudChef-Authenticate", "valid-cmp-host-token")
    client.cookies.set("cmp_username", "cmp_alice")
    client.cookies.set("cmp_display_name", "Alice%20CMP")

    # Ambient expired local JWT cookie falls back to valid host cookie and purges stale local cookie
    me_resp = client.get("/api/auth/me")
    assert me_resp.status_code == 200
    body = me_resp.json()
    assert body["provider"] == "host_cookie"
    assert body["display_name"] == "Alice CMP"
    set_cookies = me_resp.headers.get_list("set-cookie")
    assert any(
        "AtlasClaw-Authenticate=" in header and ("Max-Age=0" in header or '=""' in header)
        for header in set_cookies
    )

    # Explicit invalid header token must still fail 401 without silently switching to host cookie user
    explicit_bad_header_resp = client.get(
        "/api/auth/me",
        headers={"AtlasClaw-Authenticate": expired_token},
    )
    assert explicit_bad_header_resp.status_code == 401

    manager_cleanup(manager)



def init_database_sync(tmp_path: Path):
    import asyncio

    async def _init():
        db_path = tmp_path / "local_auth_api_test.db"
        manager = await init_database(DatabaseConfig(db_type="sqlite", sqlite_path=str(db_path)))
        await manager.create_tables()
        async with manager.get_session() as session:
            await UserService.create(
                session,
                UserCreate(
                    username="admin",
                    password="adminpass1",
                    display_name="Administrator",
                    roles={"admin": True},
                    auth_type="local",
                    is_active=True,
                ),
            )
        return manager

    return asyncio.run(_init())


def manager_cleanup(manager):
    import asyncio

    asyncio.run(manager.close())
