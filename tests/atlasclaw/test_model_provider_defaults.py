# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., All rights reserved.
"""Native provider defaults must work without an administrator-supplied API URL."""
from types import SimpleNamespace

import pytest

from app.atlasclaw.bootstrap.startup_helpers import _filter_usable_token_entries, create_pydantic_model
from app.atlasclaw.core.token_pool import TokenEntry


@pytest.mark.asyncio
async def test_openrouter_catalog_and_model_discovery_use_builtin_endpoint(monkeypatch):
    from app.atlasclaw.api import provider_info_routes as routes
    from app.atlasclaw.models.provider_presets import BUILTIN_PROVIDERS

    catalog = await routes.get_providers()
    assert catalog["openrouter"]["base_url"] == "https://openrouter.ai/api/v1"
    assert catalog["openrouter"]["api_type"] == "openai"
    assert BUILTIN_PROVIDERS["openrouter"].env_key == "OPENROUTER_API_KEY"
    requested = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            requested.append((url, kwargs["headers"]))
            return SimpleNamespace(status_code=200, json=lambda: {
                "data": [{"id": "vendor/model-b"}, {"id": "vendor/model-a"}],
            })

    monkeypatch.setattr(routes.httpx, "AsyncClient", Client)
    result = await routes.fetch_provider_models(routes.FetchModelsRequest(
        provider="openrouter", api_key="test-key", base_url="https://ignored.test/v1",
    ))
    assert result == {"models": ["vendor/model-a", "vendor/model-b"], "source": "api"}
    assert requested == [("https://openrouter.ai/api/v1/models", {
        "Authorization": "Bearer test-key",
    })]


@pytest.mark.asyncio
async def test_opencode_catalog_model_discovery_and_session_header(monkeypatch):
    import httpx2
    from app.atlasclaw.api import provider_info_routes as routes
    from app.atlasclaw.core.provider_http_runtime import _apply_reasoning_effort
    from app.atlasclaw.core.trace import TraceContext, bind_trace_context, create_traced_http_client
    from app.atlasclaw.models.provider_presets import BUILTIN_PROVIDERS

    catalog = await routes.get_providers()
    assert catalog["opencode"]["base_url"] == "https://opencode.ai/zen/go/v1"
    assert catalog["opencode"]["api_type"] == "openai"
    assert "deepseek-v4.1-flash" in catalog["opencode"]["models"]
    assert "kimi-k3.1-pro" in catalog["opencode"]["models"]
    assert BUILTIN_PROVIDERS["opencode"].env_key == "OPENCODE_API_KEY"

    requested = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            requested.append((url, kwargs["headers"]))
            return SimpleNamespace(status_code=200, json=lambda: {
                "data": [
                    {"id": "kimi-k3.1-pro", "type": "chat"},
                    {"id": "deepseek-v4.1-flash", "type": "chat"},
                    {"id": "text-embedding-3-small", "type": "embedding"},
                ],
            })

    monkeypatch.setattr(routes.httpx, "AsyncClient", Client)
    result = await routes.fetch_provider_models(routes.FetchModelsRequest(
        provider="opencode", api_key="test-key", base_url="https://ignored.test/v1",
    ))
    assert result == {"models": ["deepseek-v4.1-flash", "kimi-k3.1-pro"], "source": "api"}
    assert requested == [("https://opencode.ai/zen/go/v1/models", {
        "Authorization": "Bearer test-key",
    })]

    # Anonymous fetch before entering API key also works for OpenCode's public /models catalog
    requested.clear()
    anon_result = await routes.fetch_provider_models(routes.FetchModelsRequest(
        provider="opencode", api_key="",
    ))
    assert anon_result == {"models": ["deepseek-v4.1-flash", "kimi-k3.1-pro"], "source": "api"}
    assert requested == [("https://opencode.ai/zen/go/v1/models", {})]

    # Trace hook injects a stable per-session x-opencode-session for OpenCode targets only
    oc_client = create_traced_http_client("opencode")
    on_request = oc_client.event_hooks["request"][0]
    req_a1 = httpx2.Request("POST", "https://opencode.ai/zen/go/v1/chat/completions")
    req_a2 = httpx2.Request("POST", "https://opencode.ai/zen/go/v1/chat/completions")
    req_b = httpx2.Request("POST", "https://opencode.ai/zen/go/v1/chat/completions")
    with bind_trace_context(TraceContext(trace_id="t1", session_key="provider-http:run-a")):
        await on_request(req_a1)
        await on_request(req_a2)
    with bind_trace_context(TraceContext(trace_id="t2", session_key="provider-http:run-b")):
        await on_request(req_b)
    assert req_a1.headers["x-opencode-session"].startswith("ses_")
    assert req_a1.headers["x-opencode-session"] == req_a2.headers["x-opencode-session"]
    assert req_a1.headers["x-opencode-session"] != req_b.headers["x-opencode-session"]
    await oc_client.aclose()

    oa_client = create_traced_http_client("openai")
    req_oa = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
    await oa_client.event_hooks["request"][0](req_oa)
    assert "x-opencode-session" not in req_oa.headers
    await oa_client.aclose()

    assert _apply_reasoning_effort({}, vendor="opencode", reasoning_effort="low") == {
        "extra_body": {"reasoning_effort": "low"}
    }
    assert _apply_reasoning_effort({}, vendor="opencode", reasoning_effort="medium") == {
        "extra_body": {"reasoning_effort": "high"}
    }


def test_google_uses_native_sdk_endpoint_without_explicit_base_url():
    from pydantic_ai.models.google import GoogleModel

    token = TokenEntry("google", "google", "gemini-2.5-flash", "", "test-key", api_type="google")
    assert _filter_usable_token_entries([token], source="test") == [token]
    model = create_pydantic_model(token)
    assert isinstance(model, GoogleModel)
    assert model.model_name == token.model


@pytest.mark.asyncio
async def test_google_model_discovery_uses_native_endpoint_with_key_only(monkeypatch):
    from app.atlasclaw.api import provider_info_routes as routes

    requested = []
    class Client:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def get(self, url, **kwargs):
            requested.append((url, kwargs["headers"]))
            return SimpleNamespace(status_code=200, json=lambda: {"models": [{"name": "models/gemini-2.5-flash"}]})
    monkeypatch.setattr(routes.httpx, "AsyncClient", Client)
    result = await routes.fetch_provider_models(routes.FetchModelsRequest(provider="google", api_key="test-key"))
    assert result == {"models": ["gemini-2.5-flash"], "source": "api"}
    assert len(requested) == 1
    assert "test-key" not in requested[0][0]
    assert requested[0][1]["x-goog-api-key"] == "test-key"
