# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""
AuthMiddleware - FastAPI/Starlette middleware for request authentication.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import parse_qs, quote, urlparse

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.atlasclaw.auth.config import AuthConfig
from app.atlasclaw.auth.jwt_token import issue_atlas_token, verify_atlas_token
from app.atlasclaw.auth.models import ANONYMOUS_USER, AuthenticationError, UserInfo
from app.atlasclaw.auth.strategy import AuthStrategy
from app.atlasclaw.core.base_path import (
    build_base_path_url,
    cookie_path_for_base_path,
    normalize_base_path,
)
from app.atlasclaw.db.orm.user_access_token import (
    UserAccessTokenService,
    is_user_access_token,
)

logger = logging.getLogger(__name__)

_SKIP_PATHS = frozenset({"/api/health", "/ping", "/favicon.ico", "/docs", "/openapi.json"})

_SSO_PATHS = frozenset({
    "/api/auth/login",
    "/api/auth/local/login",
    "/api/auth/callback",
    "/api/auth/logout",
})

_HOST_COOKIE_PUBLIC_PATHS = frozenset({
    "/api/auth/login",
    "/api/auth/local/login",
    "/api/auth/callback",
    "/api/auth/logout",
})

_STATIC_PREFIXES = (
    "/static/",
    "/styles/",
    "/scripts/",
    "/locales/",
    "/user-content/",
    "/config.json",
    "/index.html",
    "/login.html",
)


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        strategy: AuthStrategy,
        auth_config: Optional[AuthConfig] = None,
        anonymous_fallback: bool = False,
        oidc_redirect_uri: str = "",
    ) -> None:
        super().__init__(app)
        self._strategy = strategy
        self._auth_config = auth_config or AuthConfig(enabled=False)
        self._anonymous_fallback = anonymous_fallback
        self._oidc_redirect_uri = oidc_redirect_uri

        jwt_cfg = self._auth_config.jwt.expanded()
        oidc_cfg = self._auth_config.oidc.expanded()
        host_cookie_cfg = self._auth_config.host_cookie.expanded()
        self._atlas_header_name = (jwt_cfg.header_name or "AtlasClaw-Authenticate").strip()
        self._atlas_cookie_name = (jwt_cfg.cookie_name or "AtlasClaw-Authenticate").strip()
        self._host_cookie_header_name = (
            host_cookie_cfg.header_name or "CloudChef-Authenticate"
        ).strip()
        self._host_cookie_name = (
            host_cookie_cfg.cookie_name or "CloudChef-Authenticate"
        ).strip()
        self._atlas_issuer = jwt_cfg.issuer
        self._atlas_secret = jwt_cfg.secret_key
        self._ocbc_enabled = bool(oidc_cfg.ocbc_enabled)


    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            request.state.user_info = ANONYMOUS_USER
            return await call_next(request)

        if request.url.path == "/api/webhook/dispatch":
            # Machine-to-machine dispatch accepts only an explicit Bearer access token
            # or a route-validated webhook secret, never ambient browser cookies.
            user = ANONYMOUS_USER
            authorization = request.headers.get("Authorization")
            if authorization is not None:
                scheme, _, raw_token = authorization.partition(" ")
                token = raw_token.strip()
                if scheme.lower() != "bearer" or not is_user_access_token(token):
                    return JSONResponse({"detail": "Invalid access token"}, status_code=401)
                user = await self._authenticate_user_access_token(token)
                if user is None:
                    return JSONResponse({"detail": "Invalid access token"}, status_code=401)
            request.state.user_info = user
            return await call_next(request)

        if request.url.path in _SKIP_PATHS:
            request.state.user_info = ANONYMOUS_USER
            return await call_next(request)


        if request.url.path.startswith(_STATIC_PREFIXES):
            request.state.user_info = ANONYMOUS_USER
            return await call_next(request)

        if self._anonymous_fallback:
            request.state.user_info = ANONYMOUS_USER
            return await call_next(request)

        provider_name = self._current_provider_name()

        # Login, callback, and logout routes are public across all auth providers
        # and must never be blocked by stale or expired auth cookies/headers.
        if request.url.path in _SSO_PATHS or request.url.path in _HOST_COOKIE_PUBLIC_PATHS:
            if provider_name == "none":
                try:
                    request.state.user_info = await self._strategy.resolve_user("")
                except Exception:
                    request.state.user_info = ANONYMOUS_USER
            else:
                request.state.user_info = ANONYMOUS_USER
            return await call_next(request)

        atlas_credential, credential_source = self._extract_atlas_token_with_source(request)
        if is_user_access_token(atlas_credential):
            user_info = await self._authenticate_user_access_token(atlas_credential)
            if user_info is None:
                return self._auth_failed_response(
                    request,
                    clear_atlas_cookie=(credential_source == "cookie"),
                )
            request.state.user_info = user_info
            return await call_next(request)

        if provider_name == "none":
            try:
                request.state.user_info = await self._strategy.resolve_user("")
            except Exception:
                request.state.user_info = ANONYMOUS_USER
            return await call_next(request)

        # Host cookie mode: support both local AtlasClaw admin JWT sessions
        # and embedded host cookie auth. Embedded surfaces ignore local JWT
        # so an ambient standalone admin JWT never hijacks host iframes.
        if provider_name == "host_cookie":
            is_embedded = self._is_embedded_request(request)
            stale_atlas_cookie = False
            if atlas_credential and not is_embedded:
                try:
                    payload = verify_atlas_token(
                        token=atlas_credential,
                        secret_key=self._atlas_secret,
                        issuer=self._atlas_issuer,
                    )
                except AuthenticationError as exc:
                    logger.debug("Atlas token verification failed in host_cookie mode: %s", exc)
                    if credential_source != "cookie":
                        return self._auth_failed_response(request)
                    stale_atlas_cookie = True
                else:
                    request.state.user_info = self._build_user_info_from_payload(
                        payload,
                        atlas_credential,
                    )
                    response = await call_next(request)
                    return self._renew_local_jwt_response(request, response, payload)

            from app.atlasclaw.auth.providers.host_cookie import HostCookieAuthProvider
            cookies = dict(request.cookies)
            host_provider = self._strategy.primary_provider
            if not isinstance(host_provider, HostCookieAuthProvider):
                return JSONResponse(status_code=500, content={"detail": "Host cookie provider misconfigured"})
            try:
                auth_result = await host_provider.authenticate_from_cookies(cookies)
                provider_cookie_context = {
                    "provider_cookie_available": True,
                    "provider_cookie_token": auth_result.raw_token,
                }
                request.state.user_info = await self._strategy.resolve_user_from_auth_result(
                    provider=provider_name,
                    result=auth_result,
                    raw_token=auth_result.raw_token,
                    extra={**auth_result.extra, **provider_cookie_context},
                    auth_type="cookie",
                )
                response = await call_next(request)
                if stale_atlas_cookie:
                    self._clear_atlas_auth_cookies(request, response)
                return response
            except AuthenticationError as exc:
                logger.warning("Host cookie auth failed: %s", exc)
                return self._auth_failed_response(
                    request,
                    clear_atlas_cookie=stale_atlas_cookie,
                )
            except Exception as exc:
                logger.warning("Host cookie auth failed unexpectedly: %s %s", type(exc).__name__, exc)
                return self._auth_failed_response(
                    request,
                    clear_atlas_cookie=stale_atlas_cookie,
                )

        if provider_name != "none":
            if not atlas_credential:
                return self._auth_failed_response(request)

            try:
                payload = verify_atlas_token(
                    token=atlas_credential,
                    secret_key=self._atlas_secret,
                    issuer=self._atlas_issuer,
                )

            except AuthenticationError as exc:
                logger.debug("Atlas token verification failed: %s", exc)
                return self._auth_failed_response(
                    request,
                    clear_atlas_cookie=(credential_source == "cookie"),
                )

            provider_sso_token = ""
            if provider_name not in {"local", "none", "host_cookie", ""}:
                provider_sso_token = self._extract_host_cookie_token(request)

            jwt_user_info = self._build_user_info_from_payload(
                payload,
                atlas_credential,
                provider_sso_token=provider_sso_token,
            )
            if provider_name != "local":
                self._strategy.ensure_user_workspace(jwt_user_info.user_id)

            if provider_name == "oidc" and self._ocbc_enabled:
                oidc_token = self._extract_host_cookie_token(request)
                if not oidc_token:
                    return self._auth_failed_response(request)

                try:
                    oidc_user = await self._strategy.resolve_user(oidc_token)
                except AuthenticationError as exc:
                    logger.debug("OIDC token verification failed (OCBC): %s", exc)
                    return self._auth_failed_response(request)

                provider_subject = oidc_user.provider_subject or ""
                oidc_subject = provider_subject.split(":", 1)[1] if ":" in provider_subject else ""
                if oidc_user.user_id != jwt_user_info.user_id and (
                    not oidc_subject or oidc_subject != jwt_user_info.user_id
                ):
                    logger.debug(
                        "OIDC identity mismatch (OCBC): oidc_user_id=%s oidc_subject=%s jwt_sub=%s",
                        oidc_user.user_id,
                        oidc_subject,
                        jwt_user_info.user_id,
                    )
                    return self._auth_failed_response(request)

            request.state.user_info = jwt_user_info
            response = await call_next(request)
            return self._renew_local_jwt_response(request, response, payload)

        credential = self._extract_provider_credential(request)
        if not credential:
            return self._auth_failed_response(request)

        try:
            request.state.user_info = await self._strategy.resolve_user(credential)
            return await call_next(request)
        except AuthenticationError as exc:
            logger.debug("Auth failed for %s: %s", request.url.path, exc)
            return self._auth_failed_response(request)

    def _build_user_info_from_payload(
        self,
        payload: dict,
        raw_token: str,
        *,
        provider_sso_token: str = "",
    ) -> UserInfo:
        roles = payload.get("roles", [])
        if not isinstance(roles, list):
            roles = []

        user_id = str(payload.get("sub", "")).strip() or "default"
        auth_type = str(payload.get("auth_type", "local")).strip() or "local"
        external_subject = str(payload.get("external_subject", "")).strip()
        provider_subject = str(payload.get("provider_subject", "")).strip()

        # Include is_admin in extra for guards to check
        extra = {
            "login_time": payload.get("login_time", ""),
            "is_admin": payload.get("is_admin", False),
            "provider_sso_available": bool(str(provider_sso_token or "").strip()),
            "provider_sso_token": str(provider_sso_token or "").strip(),
        }
        if external_subject:
            extra["external_subject"] = external_subject

        return UserInfo(
            user_id=user_id,
            display_name=str(payload.get("display_name", "")).strip() or user_id,
            tenant_id="default",
            roles=roles,
            raw_token=raw_token,
            provider_subject=provider_subject or (f"{auth_type}:{external_subject}" if external_subject else f"{auth_type}:{user_id}"),
            extra=extra,
            auth_type=auth_type,
        )

    def _renew_local_jwt_response(
        self,
        request: Request,
        response: Response,
        payload: dict,
    ) -> Response:
        """Refresh an authenticated local AtlasClaw JWT after successful activity."""
        if request.url.path in _HOST_COOKIE_PUBLIC_PATHS:
            return response
        if response.status_code < 200 or response.status_code >= 300:
            return response
        if str(payload.get("auth_type", "local")).strip() != "local":
            return response
        # Keep authorized static modules cacheable without storing a renewed session.
        if getattr(request.state, "versioned_ui_asset", False) and "set-cookie" not in response.headers:
            return response

        jwt_cfg = self._auth_config.jwt.expanded()
        roles = payload.get("roles", [])
        if not isinstance(roles, list):
            roles = []
        reserved_claims = {
            "sub",
            "iss",
            "iat",
            "exp",
            "login_time",
            "is_admin",
            "admin",
            "roles",
            "auth_type",
        }
        renewed_token = issue_atlas_token(
            subject=str(payload["sub"]),
            is_admin=bool(payload.get("is_admin", payload.get("admin", False))),
            roles=roles,
            auth_type="local",
            secret_key=self._atlas_secret,
            expires_minutes=jwt_cfg.expires_minutes,
            issuer=self._atlas_issuer,
            login_time=str(payload["login_time"]),
            additional_claims={
                key: value for key, value in payload.items() if key not in reserved_claims
            },
        )

        response.headers["AtlasClaw-Authenticate"] = renewed_token
        if self._atlas_header_name.lower() != "atlasclaw-authenticate":
            response.headers[self._atlas_header_name] = renewed_token
        response.headers["Cache-Control"] = "no-store"
        config = getattr(request.app.state, "config", None)
        base_path = normalize_base_path(getattr(config, "base_path", ""))
        secure_cookie = request.url.scheme == "https"
        response.set_cookie(
            key=self._atlas_cookie_name,
            value=renewed_token,
            path=cookie_path_for_base_path(base_path),
            httponly=True,
            secure=secure_cookie,
            samesite="lax",
        )
        return response

    def _current_provider_name(self) -> str:
        provider = self._strategy.primary_provider
        return provider.provider_name() if provider is not None else "none"

    async def _authenticate_user_access_token(self, credential: str) -> Optional[UserInfo]:
        """Authenticate an opaque API token without treating it as a login JWT."""
        from app.atlasclaw.db.database import get_db_manager

        manager = get_db_manager()
        if not manager.is_initialized:
            logger.warning("Access token authentication attempted before database initialization")
            return None
        try:
            async with manager.get_session() as session:
                return await UserAccessTokenService.authenticate(session, credential)
        except Exception as exc:
            logger.warning("Access token authentication failed: %s", type(exc).__name__)
            return None

    def _clear_atlas_auth_cookies(self, request: Request, response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        config = getattr(request.app.state, "config", None)
        base_path = normalize_base_path(getattr(config, "base_path", ""))
        cookie_path = cookie_path_for_base_path(base_path)
        cookie_names: list[str] = []
        for name in (self._atlas_cookie_name, "AtlasClaw-Authenticate"):
            if name and name not in cookie_names:
                cookie_names.append(name)
        for cookie_name in cookie_names:
            if cookie_name in request.cookies:
                response.delete_cookie(cookie_name, path=cookie_path)
                if cookie_path != "/":
                    response.delete_cookie(cookie_name, path="/")

    def _auth_failed_response(self, request: Request, *, clear_atlas_cookie: bool = False):
        config = getattr(request.app.state, "config", None)
        base_path = normalize_base_path(getattr(config, "base_path", ""))
        response: Response
        if self._is_embedded_request(request):
            # Never 302-redirect embedded surfaces to /login.html to avoid host iframe login loops.
            if request.url.path == "/" or self._is_browser_request(request):
                response = HTMLResponse(
                    content=(
                        '<!DOCTYPE html><html><head><meta charset="UTF-8">'
                        '<style>'
                        '.embed-access-denied{max-width:520px;margin:48px auto;padding:24px;'
                        'border-radius:10px;border:1px solid #ffccc7;background:#fff2f0;'
                        'color:#a8071a;text-align:center;font-family:system-ui,-apple-system,sans-serif;}'
                        '.embed-access-denied h2{margin:0 0 8px;font-size:18px;}'
                        '.embed-access-denied p{margin:0;font-size:14px;}'
                        '</style></head><body>'
                        '<div class="embed-access-denied" role="alert">'
                        '<h2>Access Denied</h2>'
                        '<p>Authentication required or access denied.</p>'
                        '</div></body></html>'
                    ),
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )
            else:
                response = JSONResponse(status_code=401, content={"detail": "Not authenticated"})
        elif request.url.path == "/" or self._is_browser_request(request):
            provider_name = self._current_provider_name()

            # SSO providers (oidc, dingtalk, etc.) redirect to /api/auth/login
            # Use reverse exclusion pattern: all providers except local/none/empty are SSO
            # This way, new SSO providers (feishu, wecom, etc.) work without code changes
            if provider_name not in ("local", "none", "host_cookie", ""):
                response = RedirectResponse(
                    url=build_base_path_url(base_path, "/api/auth/login"),
                    status_code=302,
                )
            else:
                original = build_base_path_url(base_path, request.url.path)
                if request.url.query:
                    original = f"{original}?{request.url.query}"
                login_path = build_base_path_url(base_path, "/login.html")
                redirect_url = f"{login_path}?redirect={quote(original, safe='')}"
                response = RedirectResponse(url=redirect_url, status_code=302)
        else:
            response = JSONResponse(status_code=401, content={"detail": "Not authenticated"})

        if clear_atlas_cookie:
            self._clear_atlas_auth_cookies(request, response)
        return response

    def _extract_atlas_token_with_source(self, request: Request) -> tuple[str, str]:
        for header_name in (self._atlas_header_name, "AtlasClaw-Authenticate"):
            token = request.headers.get(header_name, "").strip()
            if token:
                return token, "header"

        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            if token:
                return token, "header"

        for cookie_name in (self._atlas_cookie_name, "AtlasClaw-Authenticate"):
            token = request.cookies.get(cookie_name, "").strip()
            if token:
                return token, "cookie"

        return "", ""

    def _extract_atlas_token(self, request: Request) -> str:
        token, _ = self._extract_atlas_token_with_source(request)
        return token

    def _extract_host_cookie_token(self, request: Request) -> str:
        token = request.headers.get(self._host_cookie_header_name, "").strip()
        if token:
            return token
        token = request.cookies.get(self._host_cookie_name, "").strip()
        if token:
            return token
        return ""

    def _extract_provider_credential(self, request: Request) -> str:
        token = request.headers.get(self._auth_config.header_name, "").strip()
        if token:
            return token

        token = request.headers.get(self._host_cookie_header_name, "").strip()
        if token:
            return token

        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()

        token = request.cookies.get(self._auth_config.header_name, "").strip()
        if token:
            return token

        token = request.cookies.get(self._host_cookie_name, "").strip()
        if token:
            return token

        return ""

    _TRUTHY_EMBED_VALUES = frozenset({"1", "true", "yes"})
    _FALSY_EMBED_VALUES = frozenset({"0", "false", "no"})
    _VALID_EMBED_SURFACES = frozenset({"floating", "menu", "config"})

    @classmethod
    def _parse_embedded_query_flag(cls, getter) -> Optional[bool]:
        """Return True/False for explicit embedded/embed/iframe query params, or None if unset."""
        for key in ("embedded", "embed", "iframe"):
            val = str(getter(key) or "").strip().lower()
            if val in cls._TRUTHY_EMBED_VALUES:
                return True
            if val in cls._FALSY_EMBED_VALUES:
                return False
        return None

    @classmethod
    def _is_embedded_request(cls, request: Request) -> bool:
        """Detect requests originating from an embedded host iframe surface."""
        if request.url.path.startswith("/api/embed/") or request.headers.get("x-atlasclaw-embed-surface", "").strip():
            return True

        explicit = cls._parse_embedded_query_flag(request.query_params.get)
        if explicit is not None:
            return explicit
        surface = str(request.query_params.get("surface") or "").strip().lower()
        if surface in cls._VALID_EMBED_SURFACES:
            return True

        referer = request.headers.get("referer", "").strip()
        if referer:
            try:
                parsed_ref = urlparse(referer)
                ref_netloc = parsed_ref.netloc.strip().lower()
                allowed_hosts = {
                    h.split(",")[0].strip().lower()
                    for h in (
                        request.url.netloc,
                        request.headers.get("host", ""),
                        request.headers.get("x-forwarded-host", ""),
                    )
                    if h and h.strip()
                }
                if ref_netloc and ref_netloc in allowed_hosts:
                    ref_params = parse_qs(parsed_ref.query)
                    ref_explicit = cls._parse_embedded_query_flag(
                        lambda k: (ref_params.get(k) or [""])[0]
                    )
                    if ref_explicit is not None:
                        return ref_explicit
                    ref_surface = str((ref_params.get("surface") or [""])[0]).strip().lower()
                    if ref_surface in cls._VALID_EMBED_SURFACES:
                        return True
            except Exception:
                pass
        return False

    @staticmethod
    def _is_browser_request(request: Request) -> bool:
        accept = request.headers.get("accept", "")
        xhr = request.headers.get("x-requested-with", "")
        return "text/html" in accept and xhr.lower() != "xmlhttprequest"


def setup_auth_middleware(
    app,
    auth_config: Optional[object],
    workspace_path: str = ".",
) -> None:
    from app.atlasclaw.auth.config import AuthConfig
    from app.atlasclaw.auth.strategy import create_auth_strategy

    if auth_config is None:
        from app.atlasclaw.auth.providers.none import NoneProvider

        _provider = NoneProvider(default_user_id="anonymous")
        strategy = AuthStrategy(
            providers=[_provider],
            workspace_path=workspace_path,
            cache_ttl_seconds=0,
        )

        app.add_middleware(AuthMiddleware, strategy=strategy, auth_config=None, anonymous_fallback=True)
        logger.info("AuthMiddleware: anonymous fallback mode (no auth config)")
        return

    if isinstance(auth_config, dict):
        auth_config = AuthConfig(**auth_config)

    strategy = create_auth_strategy(auth_config, workspace_path=workspace_path)
    if strategy is None:
        logger.warning("AuthMiddleware: create_auth_strategy returned None, using anonymous")
        app.add_middleware(
            AuthMiddleware,
            strategy=AuthStrategy(
                providers=[
                    __import__(
                        "app.atlasclaw.auth.providers.none", fromlist=["NoneProvider"]
                    ).NoneProvider()
                ],
                workspace_path=workspace_path,
            ),

            auth_config=None,
            anonymous_fallback=True,
        )
        return

    oidc_redirect_uri = ""
    if auth_config.provider.lower() == "oidc":
        oidc_redirect_uri = auth_config.oidc.expanded().redirect_uri

    app.add_middleware(
        AuthMiddleware,
        strategy=strategy,
        auth_config=auth_config,
        anonymous_fallback=False,
        oidc_redirect_uri=oidc_redirect_uri,
    )
    logger.info(
        "AuthMiddleware: registered with provider=%r, standalone_sso=%s, ocbc=%s",
        auth_config.provider,
        bool(oidc_redirect_uri),
        bool(auth_config.oidc.ocbc_enabled),
    )
