# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Regression tests for OAuth token log redaction and browser SSRF guards."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.atlasclaw.auth.models import AuthenticationError
from app.atlasclaw.auth.providers.dingtalk_sso import DingTalkSSOProvider
from app.atlasclaw.auth.providers.oidc_login import OIDCLoginProvider
from app.atlasclaw.auth.providers.oidc_sso import OIDCSSOProvider
from app.atlasclaw.tools.ui import browser_tool


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_cls", [OIDCLoginProvider, OIDCSSOProvider, DingTalkSSOProvider])
async def test_token_exchange_failure_logs_status_only(provider_cls, caplog):
    provider = provider_cls(issuer="https://idp.example.com", client_id="cid")
    response = httpx.Response(
        400,
        request=httpx.Request("POST", "https://idp.example.com/token"),
        json={"error": "invalid_grant", "access_token": "LEAKED-TOKEN"},
    )
    with patch("httpx.AsyncClient") as client_cls, caplog.at_level(logging.DEBUG):
        client_cls.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
        with pytest.raises(AuthenticationError):
            await provider.exchange_code("code")

    assert "status=400" in caplog.text
    assert "LEAKED-TOKEN" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/",
        "http://metadata.goog/",
    ],
)
async def test_browser_navigate_blocks_unsafe_targets(url):
    page = SimpleNamespace(goto=AsyncMock())
    result = await browser_tool._dispatch_action(
        page, "navigate", url=url, selector=None, text=None, script=None, timeout_ms=1000,
    )
    assert result.is_error
    page.goto.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "blocked"),
    [("http://169.254.169.254/", True), ("https://93.184.216.34/", False)],
)
async def test_browser_route_guard_blocks_redirects_to_internal_targets(url, blocked):
    route = SimpleNamespace(request=SimpleNamespace(url=url), abort=AsyncMock(), continue_=AsyncMock())
    await browser_tool._browser_route_guard(route)
    assert route.abort.await_count == int(blocked)
    assert route.continue_.await_count == int(not blocked)
