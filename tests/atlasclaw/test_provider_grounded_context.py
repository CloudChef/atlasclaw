# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., All rights reserved.
"""Grounded provider text calls and provider context injection into Skill tools."""

import inspect
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from app.atlasclaw.api import provider_runtime_context
from app.atlasclaw.api.provider_runtime_context import (
    accepts_provider_context,
    wrap_provider_context_handler,
)
from app.atlasclaw.core.provider_http_runtime import (
    ProviderHttpRuntimeError,
    ProviderVisualRuntime,
    _web_search_completed,
)


def _runtime(model, vendor):
    runtime = ProviderVisualRuntime(SimpleNamespace(agent=SimpleNamespace(model=model, model_settings={})))

    async def acquire(**_kwargs):
        return model, {"extra_body": {"tools": [{"type": "other"}]}}, None, SimpleNamespace(provider=vendor), None

    runtime._acquire_model = acquire
    return runtime


def _deepseek_response(status="completed"):
    step = {"calls": [{"action": {"type": "search"}, "status": status}]}
    return {"unmapped": {"message": {"server_tool_calls": [step]}}}


@pytest.mark.asyncio
async def test_deepseek_grounded_call_enables_and_verifies_search():
    seen = {}

    def respond(messages, info):
        seen["settings"] = info.model_settings
        return ModelResponse(parts=[TextPart("{}")], provider_details=_deepseek_response())

    result = await _runtime(FunctionModel(respond), "deepseek").run_grounded_text(prompt="q", system_prompt="s")
    assert result.output == "{}"
    assert seen["settings"]["extra_body"]["tools"] == [{"type": "other"}, {"type": "deepseek_web_search"}]


@pytest.mark.asyncio
async def test_missing_search_evidence_is_rejected():
    def respond(messages, info):
        return ModelResponse(parts=[TextPart("{}")], provider_details=_deepseek_response("failed"))

    with pytest.raises(ProviderHttpRuntimeError) as error:
        await _runtime(FunctionModel(respond), "deepseek").run_grounded_text(prompt="q", system_prompt="s")
    assert error.value.code == "web_search_not_completed"


@pytest.mark.asyncio
async def test_native_search_answer_without_search_part_is_rejected():
    seen = {}

    def respond(messages, info):
        seen["native_tools"] = [type(tool).__name__ for tool in info.model_request_parameters.native_tools]
        return ModelResponse(parts=[TextPart("{}")])

    with pytest.raises(ProviderHttpRuntimeError) as error:
        await _runtime(FunctionModel(respond), "openai").run_grounded_text(prompt="q", system_prompt="s")
    assert error.value.code == "web_search_not_completed"
    assert seen["native_tools"] == ["WebSearchTool"]


def test_native_search_evidence_requires_successful_return_part():
    from pydantic_ai.messages import NativeToolReturnPart

    ok = SimpleNamespace(parts=[NativeToolReturnPart(tool_name="web_search", content={}, tool_call_id="1")])
    assert _web_search_completed("openai", ok)
    assert not _web_search_completed("openai", SimpleNamespace(parts=[TextPart("x")]))


def test_openrouter_uses_server_web_search_and_citation_evidence():
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.models.openrouter import OpenRouterModel
    from pydantic_ai.providers.openai import OpenAIProvider

    from app.atlasclaw.core.provider_http_runtime import _grounded_search_model, _grounded_search_options

    chat = OpenAIChatModel("vendor/model", provider=OpenAIProvider(api_key="k", base_url="https://openrouter.ai/api/v1"))
    grounded = _grounded_search_model("openrouter", chat)
    assert isinstance(grounded, OpenRouterModel) and grounded.client is chat.client
    assert _grounded_search_model("openai", chat) is chat
    settings, capabilities = _grounded_search_options("openrouter", {}, timeout_seconds=120.0)
    assert capabilities == [] and settings["timeout"] == 120.0
    assert settings["extra_body"]["plugins"] == [{"id": "web", "engine": "exa", "max_results": 5}]
    cited = SimpleNamespace(provider_details={"annotations": [{"type": "url_citation", "url": "https://a.example"}]})
    assert _web_search_completed("openrouter", cited)
    assert not _web_search_completed("openrouter", SimpleNamespace(provider_details={}))


@pytest.mark.asyncio
async def test_provider_context_is_injected_and_hidden_from_tool_schema(monkeypatch):
    calls = []

    async def handler(ctx, *, items: list, provider_context=None):
        calls.append((items, provider_context))
        return {"ok": True}

    async def build(ctx, provider_type):
        return SimpleNamespace(provider_type=provider_type)

    monkeypatch.setattr(provider_runtime_context, "build_tool_provider_context", build)
    assert accepts_provider_context(handler)
    wrapped = wrap_provider_context_handler(handler, "sample")
    assert "provider_context" not in inspect.signature(wrapped).parameters
    assert "provider_context" not in wrapped.__annotations__ and "items" in wrapped.__annotations__
    assert await wrapped(SimpleNamespace(deps=None), items=[1], provider_context="forged") == {"ok": True}
    assert calls[0][1].provider_type == "sample"


@pytest.mark.asyncio
async def test_provider_context_requires_authenticated_user():
    async def handler(ctx, provider_context=None):
        return provider_context

    wrapped = wrap_provider_context_handler(handler, "sample")
    result = await wrapped(SimpleNamespace(deps=SimpleNamespace(extra={})))
    assert result["success"] is False and result["error"]["code"] == "provider_authz_required"
