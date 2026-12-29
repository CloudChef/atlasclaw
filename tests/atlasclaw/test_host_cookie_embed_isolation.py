# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Minimal tests for multi-tenant host_cookie username isolation and embedded JWT isolation."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.atlasclaw.auth.config import AuthConfig, HostCookieAuthConfig, JWTAuthConfig
from app.atlasclaw.auth.jwt_token import issue_atlas_token
from app.atlasclaw.auth.middleware import AuthMiddleware
from app.atlasclaw.auth.models import UserInfo
from app.atlasclaw.auth.providers.host_cookie import HostCookieAuthProvider
from app.atlasclaw.auth.strategy import AuthStrategy
from app.atlasclaw.auth.user_store import _db_username_for_result


def test_cookie_username_scopes_non_default_tenant_without_affecting_local_or_default():
    assert _db_username_for_result("admin", "cookie", "default") == "admin"
    assert _db_username_for_result("admin", "cookie", "tenant-a") == "tenant-a:admin"
    assert _db_username_for_result("team:alice", "cookie", "default") == "default:team:alice"
    assert _db_username_for_result("alice", "cookie", "team") == "team:alice"
    assert _db_username_for_result("alice", "oidc", "tenant-a") == "alice"


def test_host_cookie_middleware_ignores_local_jwt_on_embedded_requests_only():
    secret = "test-secret-key-for-isolation-0123456789"
    auth_config = AuthConfig(
        enabled=True,
        provider="host_cookie",
        jwt=JWTAuthConfig(secret_key=secret, issuer="atlasclaw", expires_minutes=60),
        host_cookie=HostCookieAuthConfig(
            cookie_name="Host-Authenticate",
            subject_cookie_name="hostUser",
            tenant_id_cookie_name="hostTenantId",
        ),
    )
    host_provider = HostCookieAuthProvider(
        provider_name="host_cookie",
        token_cookie_name="Host-Authenticate",
        subject_cookie_name="hostUser",
        tenant_id_cookie_name="hostTenantId",
    )

    class _StubStrategy(AuthStrategy):
        async def resolve_user_from_auth_result(self, *, provider, result, raw_token="", extra=None, auth_type=""):
            return UserInfo(
                user_id=f"{result.tenant_id}:{result.subject}",
                display_name=result.display_name or result.subject,
                tenant_id=result.tenant_id or "default",
                roles=["user"],
                auth_type="cookie",
            )

    app = FastAPI()
    app.add_middleware(AuthMiddleware, strategy=_StubStrategy(providers=[host_provider]), auth_config=auth_config)

    @app.get("/api/whoami")
    async def whoami(request: Request):
        user = request.state.user_info
        return {"user_id": user.user_id, "auth_type": user.auth_type}

    local_jwt = issue_atlas_token(
        subject="local-admin",
        is_admin=True,
        roles=["admin"],
        auth_type="local",
        secret_key=secret,
        expires_minutes=60,
        issuer="atlasclaw",
        login_time="2026-01-01T00:00:00Z",
    )
    client = TestClient(app)
    cookies = {
        "AtlasClaw-Authenticate": local_jwt,
        "Host-Authenticate": "host-session-token",
        "hostUser": "tenant_user",
        "hostTenantId": "tenant-a",
    }

    # Standalone honors local JWT; embedded ignores local JWT and uses host_cookie.
    standalone_resp = client.get("/api/whoami", cookies=cookies)
    assert standalone_resp.status_code == 200
    assert standalone_resp.json() == {"user_id": "local-admin", "auth_type": "local"}

    # Explicit embedded=0 overrides surface query param and stays standalone.
    explicit_false_resp = client.get("/api/whoami?embedded=0&surface=config", cookies=cookies)
    assert explicit_false_resp.status_code == 200
    assert explicit_false_resp.json() == {"user_id": "local-admin", "auth_type": "local"}

    # Cross-origin Referer carrying ?surface= or ?embedded=1 must never hijack standalone sessions.
    cross_origin_ref_resp = client.get(
        "/api/whoami",
        cookies=cookies,
        headers={"Referer": "https://external.example/page?embedded=1&surface=config"},
    )
    assert cross_origin_ref_resp.status_code == 200
    assert cross_origin_ref_resp.json() == {"user_id": "local-admin", "auth_type": "local"}

    # Same-origin Referer with embedded query flags and ?embedded=true are both treated as embedded.
    same_origin_ref_resp = client.get(
        "/api/whoami",
        cookies=cookies,
        headers={"Referer": "http://testserver/admin/roles?embedded=true&surface=config"},
    )
    assert same_origin_ref_resp.status_code == 200
    assert same_origin_ref_resp.json() == {"user_id": "tenant-a:tenant_user", "auth_type": "cookie"}

    embedded_resp = client.get(
        "/api/whoami?embedded=true&surface=config",
        cookies=cookies,
        headers={"X-AtlasClaw-Embed-Surface": "config"},
    )
    assert embedded_resp.status_code == 200
    assert embedded_resp.json() == {"user_id": "tenant-a:tenant_user", "auth_type": "cookie"}

    # Embedded browser document auth failure returns styled 403 inline HTML with no-store
    # (never 302 to /login.html); standalone browser document keeps redirecting to /login.html.
    embedded_denied = client.get(
        "/?embedded=1&surface=menu",
        cookies={"AtlasClaw-Authenticate": local_jwt},
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert embedded_denied.status_code == 403
    assert embedded_denied.headers.get("cache-control") == "no-store"
    assert '<meta charset="UTF-8">' in embedded_denied.text
    assert "<style>" in embedded_denied.text
    assert "embed-access-denied" in embedded_denied.text

    standalone_redirect = TestClient(app).get(
        "/",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert standalone_redirect.status_code == 302
    assert "/login.html?redirect=" in standalone_redirect.headers.get("location", "")
