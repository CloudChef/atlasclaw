# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., All rights reserved.
"""Grounded provider text calls and provider context injection into Skill tools."""

import inspect
from types import SimpleNamespace

import pytest
from pydantic_ai import exceptions as pydantic_ai_exceptions
from pydantic_ai.messages import ModelResponse, NativeToolReturnPart, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openai import OpenAIProvider

from app.atlasclaw.api import provider_runtime_context
from app.atlasclaw.api.provider_runtime_context import (
    accepts_provider_context,
    wrap_provider_context_handler,
)
from app.atlasclaw.core.provider_http_runtime import (
    ProviderHttpRuntimeError,
    ProviderVisualRuntime,
    _grounded_search_model,
    _grounded_search_options,
    _supports_native_web_search,
    _web_search_completed,
)


def _runtime(model, vendor):
    runtime = ProviderVisualRuntime(SimpleNamespace(agent=SimpleNamespace(model=model, model_settings={})))

    async def acquire(**_kwargs):
        return model, {"extra_body": {"tools": [{"type": "other"}]}}, None, SimpleNamespace(provider=vendor), None

    runtime._acquire_model = acquire
    return runtime


@pytest.mark.asyncio
async def test_grounded_search_enables_and_verifies_vendor_evidence():
    seen = {}

    def ok_deepseek(messages, info):
        seen["settings"] = info.model_settings
        return ModelResponse(
            parts=[TextPart("{}")],
            provider_details={"unmapped": {"message": {"server_tool_calls": [{"calls": [{"action": {"type": "search"}, "status": "completed"}]}]}}},
        )

    result = await _runtime(FunctionModel(ok_deepseek), "deepseek").run_grounded_text(prompt="q", system_prompt="s")
    assert result.output == "{}" and result.grounded is True
    assert seen["settings"]["extra_body"]["tools"] == [{"type": "other"}, {"type": "deepseek_web_search"}]

    def no_search(messages, info):
        seen["native_tools"] = [type(tool).__name__ for tool in info.model_request_parameters.native_tools]
        return ModelResponse(parts=[TextPart("{}")])

    with pytest.raises(ProviderHttpRuntimeError) as err:
        await _runtime(FunctionModel(no_search), "openai").run_grounded_text(prompt="q", system_prompt="s")
    assert err.value.code == "web_search_not_completed" and seen["native_tools"] == ["WebSearchTool"]


@pytest.mark.asyncio
async def test_grounded_search_optional_falls_back_without_error():
    calls = []

    def no_search(messages, info):
        calls.append([type(t).__name__ for t in info.model_request_parameters.native_tools])
        return ModelResponse(parts=[TextPart('{"ok": true}')])

    res = await _runtime(FunctionModel(no_search), "openai").run_grounded_text(
        prompt="q", system_prompt="s", require_web_search=False,
    )
    assert res.output == '{"ok": true}' and res.grounded is False and calls == [["WebSearchTool"]]

    def unsupported_native(messages, info):
        tools = [type(t).__name__ for t in info.model_request_parameters.native_tools]
        calls.append(tools)
        if tools:
            raise pydantic_ai_exceptions.UserError("WebSearchTool is not supported with OpenAIChatModel")
        return ModelResponse(parts=[TextPart('{"fallback": "user_error"}')])

    with pytest.raises(ProviderHttpRuntimeError) as strict_err:
        await _runtime(FunctionModel(unsupported_native), "openai").run_grounded_text(prompt="q", system_prompt="s")
    assert strict_err.value.code == "web_search_unsupported"

    calls.clear()
    fallback = await _runtime(FunctionModel(unsupported_native), "openai").run_grounded_text(
        prompt="q", system_prompt="s", require_web_search=False,
    )
    assert fallback.output == '{"fallback": "user_error"}' and fallback.grounded is False and calls == [["WebSearchTool"], []]

    def unsupported_http(messages, info):
        tools = (info.model_settings or {}).get("extra_body", {}).get("tools", [])
        if any(isinstance(t, dict) and t.get("type") == "deepseek_web_search" for t in tools):
            raise pydantic_ai_exceptions.ModelHTTPError(
                status_code=400, model_name="deepseek-chat", body="unknown tool type: deepseek_web_search",
            )
        return ModelResponse(parts=[TextPart('{"fallback": "http_400"}')])

    http_fallback = await _runtime(FunctionModel(unsupported_http), "deepseek").run_grounded_text(
        prompt="q", system_prompt="s", require_web_search=False,
    )
    assert http_fallback.output == '{"fallback": "http_400"}' and http_fallback.grounded is False

    chat = OpenAIChatModel("gpt-4o", provider=OpenAIProvider(api_key="k"))
    assert not _supports_native_web_search("openai", chat)
    assert _supports_native_web_search("openrouter", chat)
    with pytest.raises(ProviderHttpRuntimeError) as precheck_err:
        await _runtime(chat, "openai").run_grounded_text(prompt="q", system_prompt="s", require_web_search=True)
    assert precheck_err.value.code == "web_search_unsupported"


def test_native_and_openrouter_search_evidence_and_options():
    ok_native = SimpleNamespace(parts=[NativeToolReturnPart(tool_name="web_search", content={}, tool_call_id="1")])
    assert _web_search_completed("openai", ok_native)
    assert not _web_search_completed("openai", SimpleNamespace(parts=[TextPart("x")]))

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
async def test_provider_context_injection_hides_param_and_requires_authz(monkeypatch):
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

    monkeypatch.undo()
    denied = await wrapped(SimpleNamespace(deps=SimpleNamespace(extra={})), items=[1])
    assert denied["success"] is False and denied["error"]["code"] == "provider_authz_required"


@pytest.mark.asyncio
async def test_shared_runtime_context_keeps_cache_and_core_scoped_database(tmp_path, monkeypatch):
    """The shared HTTP/tool builder must preserve both host contracts after rebasing."""
    import json
    from app.atlasclaw.core.provider_storage import ProviderDatabase, load_provider_schema
    from app.atlasclaw.db.database import DatabaseManager, DatabaseConfig

    package = tmp_path / "sample"
    package.mkdir()
    (package / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String\n"
        "TABLES={'items':Table('items',MetaData(),Column('id',String(64),primary_key=True))}\n",
        encoding="utf-8",
    )
    (package / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "sample", "models": "models.py",
        "resources": [{"name": "items", "table": "items", "scope": "shared",
                       "operations": {"read": "@provider_user", "create": "@provider_user"}}],
    }), encoding="utf-8")
    manager = DatabaseManager()
    await manager.initialize(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    try:
        await ProviderDatabase(manager, load_provider_schema(package), "sample", "default", "setup").initialize()

        async def catalog():
            return {"sample": {"default": {}}}

        monkeypatch.setattr(provider_runtime_context, "get_provider_catalog_instances", catalog)
        monkeypatch.setattr(provider_runtime_context, "get_db_manager", lambda: manager)
        api = SimpleNamespace(
            model_binding_resolver=None, agent_runner=None, skill_registry=None,
            session_manager_router=SimpleNamespace(for_user=lambda _: SimpleNamespace(workspace_path=tmp_path)),
            service_provider_registry=SimpleNamespace(_templates={"sample": SimpleNamespace(path=package)}),
        )
        authz = SimpleNamespace(
            user=SimpleNamespace(user_id="login", extra={}, tenant_id="tenant", roles=["admin"]),
            db_user=SimpleNamespace(id="core-user-id"), is_admin=True, effective_role_ids=("role-id",),
        )
        schema = SimpleNamespace(provider_type="sample", cache_namespaces={"items": {"ttl_seconds": 60}})
        context = await provider_runtime_context.build_provider_runtime_context(
            api, authz, provider_type="sample", provider_instance="default", schema=schema, allowed_operations=(),
        )
        assert context.host.cache is not None
        assert context.host.db.user_id == "core-user-id"
        assert context.host.db.role_ids == ("role-id",)
        await context.host.db.create("items", {"id": "one"})
        assert (await context.host.db.get("items", "one"))["id"] == "one"

        authz.db_user = None
        with pytest.raises(ProviderHttpRuntimeError) as error:
            await provider_runtime_context.build_provider_runtime_context(
                api, authz, provider_type="sample", provider_instance="default", schema=schema, allowed_operations=(),
            )
        assert error.value.status_code == 403
    finally:
        await manager.close()
