# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.
"""Provider visual bridge tests for multi-image order and response completeness."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import pydantic_ai.exceptions as pydantic_ai_exceptions

import app.atlasclaw.core.provider_http_runtime as visual_runtime_module
from app.atlasclaw.core.provider_http_runtime import (
    ProviderHttpContext,
    ProviderHttpRuntimeError,
    ProviderVisualRuntime,
)
from app.atlasclaw.auth.guards import AuthorizationContext
from app.atlasclaw.auth.models import UserInfo
from app.atlasclaw.core.token_pool import TokenEntry


class _AgentRunResult:
    def __init__(self, output: str, finish_reason: str) -> None:
        self.output = output
        self._messages = [SimpleNamespace(kind="response", finish_reason=finish_reason)]

    def new_messages(self):
        return self._messages


class _VisualAgent:
    def __init__(self, result: _AgentRunResult) -> None:
        self.result = result
        self.received = None

    async def run(self, parts, deps=None):
        self.received = parts
        return self.result


def _runtime(monkeypatch: pytest.MonkeyPatch, result: _AgentRunResult):
    captured = {}
    visual_agent = _VisualAgent(result)

    def build_agent(model, **kwargs):
        captured["model"] = model
        captured.update(kwargs)
        return visual_agent

    monkeypatch.setattr(visual_runtime_module, "Agent", build_agent)
    model = object()
    main_agent = SimpleNamespace(
        model=model,
        model_settings={"max_tokens": 49152, "extra_body": {"reasoning": {"effort": "low"}}},
    )
    return ProviderVisualRuntime(SimpleNamespace(agent=main_agent)), visual_agent, captured


@pytest.mark.asyncio
async def test_visual_runtime_sends_multiple_images_in_order_and_inherits_model_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, visual_agent, captured = _runtime(monkeypatch, _AgentRunResult("complete", "stop"))
    images = [
        {"data": b"one", "media_type": "image/png", "identifier": "page-1"},
        {"data": b"two", "media_type": "image/png", "identifier": "page-2"},
    ]

    result = await runtime.run_visual(
        images=images, prompt="Review", system_prompt="visual system", timeout_seconds=10,
    )

    assert result == "complete"
    assert visual_agent.received[0] == "Review"
    assert visual_agent.received[1] == "图像标识：page-1"
    assert visual_agent.received[2].identifier == "page-1"
    assert visual_agent.received[2].data == b"one"
    assert visual_agent.received[3] == "图像标识：page-2"
    assert visual_agent.received[4].identifier == "page-2"
    assert visual_agent.received[4].data == b"two"
    assert captured["model_settings"] == {
        "max_tokens": 49152, "extra_body": {"reasoning": {"effort": "low"}}, "timeout": None,
    }


@pytest.mark.asyncio
async def test_visual_runtime_preserves_legacy_single_image_call(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("ok", "stop"))

    result = await runtime.run_visual(
        data=b"legacy", media_type="image/png", prompt="Review", system_prompt="visual system",
        identifier="page-7", timeout_seconds=10,
    )

    assert result == "ok"
    assert len(visual_agent.received) == 2
    assert visual_agent.received[1].identifier == "page-7"
    assert visual_agent.received[1].data == b"legacy"


@pytest.mark.asyncio
async def test_visual_runtime_with_no_timeout_awaits_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, visual_agent, captured = _runtime(monkeypatch, _AgentRunResult("ok", "stop"))

    async def reject_wait_for(*_args, **_kwargs):
        pytest.fail("no-timeout visual calls must not use asyncio.wait_for")

    monkeypatch.setattr(visual_runtime_module.asyncio, "wait_for", reject_wait_for)
    result = await runtime.run_visual(
        images=[{"data": b"page", "media_type": "image/png", "identifier": "page-1"}],
        prompt="Review", system_prompt="visual system",
    )

    assert result == "ok"
    assert len(visual_agent.received) == 3
    assert captured["model_settings"]["timeout"] is None


@pytest.mark.asyncio
async def test_visual_runtime_explicit_timeout_still_maps_to_504(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("ok", "stop"))

    async def wait_forever(_parts):
        await asyncio.sleep(5)

    visual_agent.run = wait_forever
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"page", media_type="image/png", prompt="Review", system_prompt="visual system",
            timeout_seconds=0.01,
        )

    assert exc.value.status_code == 504
    assert exc.value.code == "visual_model_timeout"


@pytest.mark.asyncio
async def test_http_context_forwards_multiple_images_to_visual_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("ok", "stop"))
    context = ProviderHttpContext(
        provider_type="audit-report", provider_instance="default", provider_config={},
        path_params={}, user_id="user", tenant_id="tenant", is_admin=False,
        visual_runtime=runtime,
    )

    result = await context.run_visual(
        images=[{"data": b"page", "media_type": "image/png", "identifier": "page-4"}],
        prompt="Review", system_prompt="visual system", timeout_seconds=10,
    )

    assert result == "ok"
    assert visual_agent.received[1] == "图像标识：page-4"
    assert visual_agent.received[2].identifier == "page-4"


@pytest.mark.asyncio
async def test_http_context_forwards_no_visual_timeout() -> None:
    class Runtime:
        def __init__(self):
            self.timeout_seconds = "unset"

        @property
        def available(self):
            return True

        async def run_visual(self, **kwargs):
            self.timeout_seconds = kwargs["timeout_seconds"]
            return "ok"

    runtime = Runtime()
    context = ProviderHttpContext(
        provider_type="audit-report", provider_instance="default", provider_config={},
        path_params={}, user_id="user", tenant_id="tenant", is_admin=False,
        visual_runtime=runtime,
    )

    result = await context.run_visual(
        images=[{"data": b"page", "media_type": "image/png", "identifier": "page-1"}],
        prompt="Review", system_prompt="visual system", timeout_seconds=None,
    )

    assert result == "ok"
    assert runtime.timeout_seconds is None


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "content_filter", "error"])
async def test_visual_runtime_rejects_incomplete_response_even_with_text(
    monkeypatch: pytest.MonkeyPatch, finish_reason: str,
) -> None:
    runtime, _visual_agent, _captured = _runtime(
        monkeypatch, _AgentRunResult("partial private text", finish_reason)
    )

    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"image", media_type="image/png", prompt="Review", system_prompt="visual system",
            identifier="page-7", timeout_seconds=10,
        )

    assert exc.value.code == "visual_model_incomplete"
    assert exc.value.diagnostics["cause_category"] == "incomplete"
    assert exc.value.diagnostics["finish_reason"] == finish_reason
    assert "partial private text" not in str(exc.value)


@pytest.mark.asyncio
async def test_visual_runtime_maps_output_token_limit_without_leaking_exception_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_limit_type = type(
        "OutputTokenLimitExceeded", (RuntimeError,), {"__module__": "pydantic_ai.exceptions"}
    )
    monkeypatch.setattr(pydantic_ai_exceptions, "OutputTokenLimitExceeded", token_limit_type, raising=False)
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("unused", "stop"))
    source_error = token_limit_type("private prompt and response details")

    async def raise_limit(_parts):
        raise source_error

    visual_agent.run = raise_limit
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"image", media_type="image/png", prompt="private prompt",
            system_prompt="private system prompt",
        )

    assert exc.value.code == "visual_model_incomplete"
    assert exc.value.status_code == 502
    assert exc.value.diagnostics["cause_category"] == "incomplete"
    assert exc.value.diagnostics["finish_reason"] == "length"
    assert exc.value.diagnostics["exception_chain"] == ["OutputTokenLimitExceeded"]
    assert "private" not in str(exc.value)
    assert "private" not in repr(exc.value.diagnostics)


@pytest.mark.asyncio
async def test_visual_runtime_http_diagnostics_are_structured_and_exclude_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("unused", "stop"))
    source_error = RuntimeError("wrapper exception includes private content")
    sdk_error = type("APIStatusError", (RuntimeError,), {})("SDK body includes api-key-secret")
    sdk_error.response = SimpleNamespace(
        status_code=429,
        headers={"x-request-id": "req-safe-123", "retry-after": "2", "x-leak": "ignored"},
        text="private response body",
    )
    source_error.__cause__ = sdk_error

    async def fail(_parts):
        raise source_error

    visual_agent.run = fail
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"image", media_type="image/png", prompt="private prompt",
            system_prompt="private system prompt",
        )

    diagnostics = exc.value.diagnostics
    assert diagnostics["cause_category"] == "http"
    assert diagnostics["response_metadata"] == {
        "x-request-id": "req-safe-123", "retry-after": "2", "upstream_status": 429,
        "response_summaries": [],
    }
    assert diagnostics["exception_chain"] == ["RuntimeError", "APIStatusError"]
    assert "api-key-secret" not in repr(diagnostics)
    assert "private" not in repr(diagnostics)
    assert "api-key-secret" not in str(exc.value)


@pytest.mark.asyncio
async def test_visual_runtime_identifies_agent_validation_failures_without_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("unused", "stop"))
    validation_type = type("UnexpectedModelBehavior", (RuntimeError,), {})
    source_error = validation_type("private validated output")

    async def fail(_parts):
        raise source_error

    visual_agent.run = fail
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"image", media_type="image/png", prompt="prompt", system_prompt="system",
        )

    assert exc.value.diagnostics["cause_category"] == "agent_validation"
    assert exc.value.diagnostics["exception_chain"] == ["UnexpectedModelBehavior"]
    assert "private validated output" not in repr(exc.value.diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("part_type_name", "state", "expected_category"),
    [
        ("ThinkingPart", "interrupted", "empty_text"),
        ("TextPart", "complete", "empty_text"),
        ("TextPart", "interrupted", "incomplete"),
        ("TextPart", "complete", "retry_exhausted"),
    ],
)
async def test_visual_runtime_summarizes_failed_agent_responses_without_content(
    monkeypatch: pytest.MonkeyPatch,
    part_type_name: str,
    state: str,
    expected_category: str,
) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("unused", "stop"))
    secret_thought = "private thought or response text"
    part_type = type(part_type_name, (), {})
    part = part_type()
    part.text = "" if expected_category == "empty_text" and part_type_name == "TextPart" else secret_thought
    response = SimpleNamespace(
        kind="response", state=state, finish_reason="length", model_name="safe-model",
        provider_name="safe-provider", provider_response_id="response-id-1", parts=[part],
    )
    if expected_category == "retry_exhausted":
        response.failed_attempts = [object()]
    captured = [response]

    @contextmanager
    def capture_messages():
        yield captured

    monkeypatch.setattr(visual_runtime_module, "capture_run_messages", capture_messages)

    async def fail(_parts):
        raise RuntimeError("SDK exception contains unrelated private text")

    visual_agent.run = fail
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"image", media_type="image/png", prompt="private prompt", system_prompt="system",
        )

    metadata = exc.value.diagnostics["response_metadata"]
    assert exc.value.diagnostics["cause_category"] == expected_category
    assert exc.value.diagnostics["finish_reason"] == "length"
    expected_summary = {
        "state": state,
        "finish_reason": "length",
        "part_types": [part_type_name],
        "text_lengths": ([len(part.text)] if part_type_name == "TextPart" else []),
        "model_name": "safe-model",
        "provider_name": "safe-provider",
        "provider_response_id": "response-id-1",
    }
    if expected_category == "retry_exhausted":
        expected_summary.update(failed_attempt_count=1)
    assert metadata["response_summaries"] == [expected_summary]
    assert secret_thought not in repr(metadata)
    assert "private prompt" not in repr(metadata)
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
async def test_visual_runtime_preserves_finish_reason_on_agent_raised_incomplete_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, visual_agent, _captured = _runtime(monkeypatch, _AgentRunResult("unused", "stop"))

    async def raise_incomplete(_parts):
        raise ProviderHttpRuntimeError(
            "Visual response incomplete", status_code=502,
            code="visual_model_incomplete", finish_reason="content_filter",
        )

    visual_agent.run = raise_incomplete
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_visual(
            data=b"image", media_type="image/png", prompt="prompt", system_prompt="system",
        )

    assert exc.value.diagnostics["cause_category"] == "incomplete"
    assert exc.value.diagnostics["finish_reason"] == "content_filter"

class _TextAgent:
    def __init__(self, output: str = "text result", finish_reason: str = "stop") -> None:
        self.output = output
        self.finish_reason = finish_reason
        self.calls = []

    async def run(self, prompt, deps=None):
        self.calls.append(prompt)
        return _AgentRunResult(self.output, self.finish_reason)


def _text_runtime(monkeypatch: pytest.MonkeyPatch, *, output="text result", finish_reason="stop"):
    captured = {}
    text_agent = _TextAgent(output, finish_reason)

    def build_agent(model, **kwargs):
        captured["model"] = model
        captured.update(kwargs)
        return text_agent

    monkeypatch.setattr(visual_runtime_module, "Agent", build_agent)
    model = object()
    model_settings = {"max_tokens": 65536, "temperature": 0.1}
    main_agent = SimpleNamespace(model=model, model_settings=model_settings)
    return ProviderVisualRuntime(SimpleNamespace(agent=main_agent)), text_agent, captured, model_settings


@pytest.mark.asyncio
async def test_context_run_text_uses_one_core_model_call_and_inherits_settings_without_host_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, text_agent, captured, model_settings = _text_runtime(monkeypatch)

    class HostAgentMustNotRun:
        async def start_run(self, **kwargs):
            raise AssertionError("run_text must not enter ProviderAgentHost chat routing")

    context = ProviderHttpContext(
        provider_type="audit-report", provider_instance="default", provider_config={},
        path_params={}, user_id="user", tenant_id="tenant", is_admin=False,
        visual_runtime=runtime, host=SimpleNamespace(agent=HostAgentMustNotRun()),
    )
    result = await context.run_text(
        prompt="Return one synthetic report stage.", system_prompt="single stage only", timeout_seconds=10,
    )

    assert result == "text result"
    assert text_agent.calls == ["Return one synthetic report stage."]
    assert captured["model_settings"] == {**model_settings, "timeout": None}
    assert "retries" not in captured


@pytest.mark.asyncio
async def test_provider_bridge_resolves_bound_skill_and_uses_fresh_selected_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, text_agent, captured, _settings = _text_runtime(monkeypatch)
    credential = TokenEntry(
        token_id="bound-token", provider="openai", model="bound-model",
        base_url="https://example.invalid/v1", api_key="fresh-secret",
    )
    selected_model = object()
    authz = AuthorizationContext(
        user=UserInfo(user_id="alice"),
        permissions={
            "skills": {"allow_all": False, "skill_permissions": []},
            "providers": {
                "allow_all": False,
                "provider_permissions": [{
                    "provider_type": "audit-report", "instance_name": "default", "allowed": True,
                }],
            },
        },
    )
    targets = []

    class Resolver:
        async def resolve(self, target, *, authz=None, required_capabilities=None, admission=None):
            targets.append((target, authz, required_capabilities))
            return SimpleNamespace(token=credential)

    class Pool:
        async def get_or_create(self, agent_id, token, factory):
            return SimpleNamespace(
                agent=SimpleNamespace(model=selected_model, model_settings={"temperature": 0.2}),
                concurrency_sem=asyncio.Semaphore(1),
            )

    runner = SimpleNamespace(
        agent=SimpleNamespace(model=object(), model_settings={"temperature": 0.1}),
        agent_id="main", agent_pool=Pool(), agent_factory=lambda *_args: None,
    )
    registry = SimpleNamespace(md_snapshot=lambda: [{
        "name": "audit-report", "qualified_name": "audit-report:audit-report",
        "provider": "audit-report", "metadata": {"provider_type": "audit-report"},
    }])
    runtime = ProviderVisualRuntime(
        runner,
        binding_resolver=Resolver(),
        authz=authz,
        provider_type="audit-report",
        provider_instance="default",
        user_id="alice",
        skill_registry=registry,
    )
    result = await runtime.run_text(
        prompt="review", system_prompt="system", skill_id="audit-report:audit-report",
    )

    assert result == "text result"
    assert captured["model"] is selected_model
    assert targets[0][0].kind == "provider_skill"
    assert targets[0][0].provider_type == "audit-report"
    assert targets[0][0].instance_name == "default"
    assert targets[0][0].skill_id == "audit-report:audit-report"
    assert targets[0][1] is authz
    assert targets[0][2] == {}
    assert text_agent.calls == ["review"]


@pytest.mark.asyncio
async def test_provider_visual_binding_requests_vision_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, visual_agent, captured = _runtime(monkeypatch, _AgentRunResult("complete", "stop"))
    token = TokenEntry(
        token_id="vision-token", provider="openai", model="vision-model",
        base_url="https://example.invalid/v1", api_key="fresh-secret",
    )
    selected_model = object()
    targets = []
    selected_settings = {"temperature": 0.1}
    slots = []
    authz = AuthorizationContext(
        user=UserInfo(user_id="alice"),
        permissions={
            "skills": {"allow_all": False, "skill_permissions": []},
            "providers": {
                "allow_all": False,
                "provider_permissions": [{
                    "provider_type": "audit-report", "instance_name": "default", "allowed": True,
                }],
            },
        },
    )

    class Resolver:
        async def resolve(self, target, *, authz=None, required_capabilities=None, admission=None):
            targets.append(required_capabilities)
            return SimpleNamespace(token=token)

    class Pool:
        async def get_or_create(self, agent_id, token, factory):
            slot = asyncio.Semaphore(1)
            slots.append(slot)
            return SimpleNamespace(
                agent=SimpleNamespace(model=selected_model, model_settings=selected_settings),
                concurrency_sem=slot,
            )

    runtime = ProviderVisualRuntime(
        SimpleNamespace(
            agent=SimpleNamespace(model=object(), model_settings={}),
            agent_id="main", agent_pool=Pool(), agent_factory=lambda *_args: None,
        ),
        binding_resolver=Resolver(),
        authz=authz,
        provider_type="audit-report",
        provider_instance="default",
        user_id="alice",
        skill_registry=SimpleNamespace(md_snapshot=lambda: [{
            "name": "audit-report", "qualified_name": "audit-report:audit-report",
            "provider": "audit-report", "metadata": {"provider_type": "audit-report"},
        }]),
    )
    result = await runtime.run_visual(
        prompt="review", system_prompt="system", timeout_seconds=5,
        data=b"page", media_type="image/png", skill_id="audit-report:audit-report",
    )

    assert targets == [{"vision": True}]
    assert captured["model"] is selected_model
    assert isinstance(result, str)
    assert result.cache_identity
    assert "fresh-secret" not in result.cache_identity
    identity = await runtime.visual_cache_identity(skill_id="audit-report:audit-report")
    assert identity == result.cache_identity
    token.api_key = "rotated-secret"
    rotated_identity = await runtime.visual_cache_identity(skill_id="audit-report:audit-report")
    assert rotated_identity != identity
    rotated_result = await runtime.run_visual(
        prompt="review", system_prompt="system", timeout_seconds=5,
        data=b"page", media_type="image/png", skill_id="audit-report:audit-report",
    )
    assert rotated_result.cache_identity == rotated_identity
    selected_settings["temperature"] = 0.4
    settings_identity = await runtime.visual_cache_identity(skill_id="audit-report:audit-report")
    assert settings_identity != rotated_identity
    async def fail_visual(*_args, **_kwargs):
        raise RuntimeError("private model response")

    visual_agent.run = fail_visual
    with pytest.raises(ProviderHttpRuntimeError):
        await runtime.run_visual(
            prompt="review", system_prompt="system", timeout_seconds=5,
            data=b"page", media_type="image/png", skill_id="audit-report:audit-report",
        )

    run_started = asyncio.Event()

    async def wait_for_cancellation(_parts, deps=None):
        run_started.set()
        await asyncio.Event().wait()

    visual_agent.run = wait_for_cancellation
    cancelled_call = asyncio.create_task(runtime.run_visual(
        prompt="review", system_prompt="system", timeout_seconds=None,
        data=b"page", media_type="image/png", skill_id="audit-report:audit-report",
    ))
    await run_started.wait()
    cancelled_call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_call

    assert len(slots) == 7
    assert all(slot._value == 1 for slot in slots)
    authz.permissions["providers"]["provider_permissions"][0]["allowed"] = False
    existing_slot_count = len(slots)
    with pytest.raises(ProviderHttpRuntimeError) as revoked:
        await runtime.visual_cache_identity(skill_id="audit-report:audit-report")
    assert revoked.value.status_code == 403
    assert len(slots) == existing_slot_count


@pytest.mark.asyncio
async def test_run_text_with_no_timeout_awaits_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, agent, captured, _settings = _text_runtime(monkeypatch)
    result = await runtime.run_text(prompt="stage", system_prompt="system", timeout_seconds=None)

    assert result == "text result"
    assert agent.calls == ["stage"]
    assert captured["model_settings"]["timeout"] is None
    assert "retries" not in captured


@pytest.mark.asyncio
async def test_real_openai_sdk_request_has_no_added_caps_and_all_transport_timeouts_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import httpx2
    from app.atlasclaw.bootstrap import startup_helpers
    from app.atlasclaw.core.config_schema import ModelConfig
    from app.atlasclaw.core.token_pool import TokenEntry
    from app.atlasclaw.main import _agent_model_settings

    captured: list[dict] = []
    timeout_extensions: list[dict] = []

    async def respond(request):
        captured.append(json.loads(request.content))
        timeout_extensions.append(request.extensions.get("timeout", {}))
        return httpx2.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 0,
            "model": "deepseek/deepseek-v4.1-flash-1017",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                         "finish_reason": "stop"}],
        })

    monkeypatch.setattr(
        startup_helpers, "create_traced_http_client",
        lambda _provider: httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    model = startup_helpers.create_pydantic_model(TokenEntry(
        token_id="test-dummy", provider="openrouter", model="deepseek/deepseek-v4.1-flash-1017",
        base_url="https://openrouter.ai/api/v1", api_key="dummy-not-a-credential", api_type="openai",
    ))
    configured_settings = _agent_model_settings(ModelConfig())
    runtime = ProviderVisualRuntime(SimpleNamespace(
        agent=SimpleNamespace(model=model, model_settings=configured_settings)
    ))

    try:
        result = await runtime.run_text(prompt="Return OK.", system_prompt="Diagnostic.", timeout_seconds=None)
    finally:
        await model.client.close()

    assert result == "OK"
    assert len(captured) == 1
    assert "max_tokens" not in captured[0]
    assert "max_completion_tokens" not in captured[0]
    assert "reasoning" not in captured[0]
    assert "thinking" not in captured[0]
    assert timeout_extensions == [{"connect": None, "read": None, "write": None, "pool": None}]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "content_filter", "error"])
async def test_run_text_rejects_incomplete_response(
    monkeypatch: pytest.MonkeyPatch, finish_reason: str,
) -> None:
    runtime, _agent, _captured, _settings = _text_runtime(
        monkeypatch, output="partial synthetic response", finish_reason=finish_reason,
    )

    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_text(prompt="stage", system_prompt="single stage", timeout_seconds=10)

    assert exc.value.code == "text_model_incomplete"
    assert "partial synthetic response" not in str(exc.value)


@pytest.mark.asyncio
async def test_run_text_maps_output_token_limit_to_incomplete_without_leaking_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_limit_type = type(
        "OutputTokenLimitExceeded", (RuntimeError,), {"__module__": "pydantic_ai.exceptions"}
    )
    monkeypatch.setattr(pydantic_ai_exceptions, "OutputTokenLimitExceeded", token_limit_type, raising=False)
    runtime, agent, _captured, _settings = _text_runtime(monkeypatch)
    source_error = token_limit_type("synthetic private request detail")

    async def raise_limit(prompt):
        agent.calls.append(prompt)
        raise source_error

    agent.run = raise_limit
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_text(prompt="stage", system_prompt="single stage", timeout_seconds=10)

    assert exc.value.code == "text_model_incomplete"
    assert exc.value.status_code == 502
    assert exc.value.__cause__ is source_error
    assert "synthetic private request detail" not in str(exc.value)


@pytest.mark.asyncio
async def test_run_text_keeps_unrelated_model_errors_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_limit_type = type(
        "OutputTokenLimitExceeded", (RuntimeError,), {"__module__": "pydantic_ai.exceptions"}
    )
    monkeypatch.setattr(pydantic_ai_exceptions, "OutputTokenLimitExceeded", token_limit_type, raising=False)
    runtime, agent, _captured, _settings = _text_runtime(monkeypatch)

    async def raise_unrelated(prompt):
        agent.calls.append(prompt)
        raise RuntimeError("synthetic unrelated failure")

    agent.run = raise_unrelated
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_text(prompt="stage", system_prompt="single stage", timeout_seconds=10)

    assert exc.value.code == "text_model_failed"
    assert exc.value.status_code == 502
    assert isinstance(exc.value.__cause__, RuntimeError)


@pytest.mark.asyncio
async def test_run_text_rejects_empty_prompt_without_creating_or_running_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, agent, captured, _settings = _text_runtime(monkeypatch)

    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_text(prompt="  ", system_prompt="single stage", timeout_seconds=10)

    assert exc.value.status_code == 422
    assert exc.value.code == "text_input_invalid"
    assert agent.calls == []
    assert captured == {}


@pytest.mark.asyncio
async def test_run_text_rejects_missing_model_and_empty_output(monkeypatch: pytest.MonkeyPatch) -> None:
    no_model = ProviderVisualRuntime(SimpleNamespace(agent=SimpleNamespace(model=None)))
    with pytest.raises(ProviderHttpRuntimeError) as missing:
        await no_model.run_text(prompt="stage", system_prompt="single stage", timeout_seconds=10)
    assert missing.value.code == "text_model_unavailable"

    runtime, _agent, _captured, _settings = _text_runtime(monkeypatch, output="")
    with pytest.raises(ProviderHttpRuntimeError) as empty:
        await runtime.run_text(prompt="stage", system_prompt="single stage", timeout_seconds=10)
    assert empty.value.code == "text_model_empty"


@pytest.mark.asyncio
async def test_run_text_enforces_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, agent, captured, _settings = _text_runtime(monkeypatch)
    original_wait_for = asyncio.wait_for
    supplied_timeouts = []

    async def capture_wait_for(awaitable, *, timeout):
        supplied_timeouts.append(timeout)
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(visual_runtime_module.asyncio, "wait_for", capture_wait_for)

    async def wait_forever(prompt):
        agent.calls.append(prompt)
        await asyncio.sleep(5)

    agent.run = wait_forever
    with pytest.raises(ProviderHttpRuntimeError) as exc:
        await runtime.run_text(prompt="stage", system_prompt="single stage", timeout_seconds=0.01)

    assert exc.value.status_code == 504
    assert exc.value.code == "text_model_timeout"
    assert len(agent.calls) == 1
    assert "retries" not in captured
    assert supplied_timeouts == [0.01]


def test_apply_reasoning_effort_respects_defaults_and_maps_openrouter_and_deepseek() -> None:
    apply_effort = visual_runtime_module._apply_reasoning_effort
    base = {"max_tokens": 16384}

    assert apply_effort(base, vendor="openrouter", reasoning_effort=None) == base
    assert apply_effort(base, vendor="openrouter", reasoning_effort="low") == {
        "max_tokens": 16384,
        "extra_body": {"reasoning": {"effort": "low"}},
    }
    assert apply_effort(
        base,
        vendor="openai",
        base_url="https://openrouter.ai/api/v1",
        reasoning_effort="minimal",
    ) == {
        "max_tokens": 16384,
        "extra_body": {"reasoning": {"effort": "minimal"}},
    }
    assert apply_effort(base, vendor="deepseek", reasoning_effort="minimal") == {
        "max_tokens": 16384,
        "extra_body": {"thinking": {"type": "disabled"}},
    }
    assert apply_effort(base, vendor="deepseek", reasoning_effort="medium") == base


@pytest.mark.asyncio
async def test_run_text_stream_mode_uses_run_stream_for_real_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    class _FakeRealAgent:
        stream_calls = []

        def __init__(self, *_args, **_kwargs):
            pass

        @asynccontextmanager
        async def run_stream(self, user_prompt, **_kwargs):
            self.stream_calls.append(user_prompt)

            class _Stream:
                response = SimpleNamespace()

                async def get_output(self):
                    return "streamed-ok"

                def new_messages(self):
                    return [SimpleNamespace(kind="response", finish_reason="stop")]

            yield _Stream()

        async def run(self, *_args, **_kwargs):
            pytest.fail("stream=True must use run_stream on real Agent instances")

    monkeypatch.setattr(visual_runtime_module, "Agent", _FakeRealAgent)
    runtime = ProviderVisualRuntime(SimpleNamespace(agent=SimpleNamespace(model=object(), model_settings={})))

    result = await runtime.run_text(prompt="hello", system_prompt="sys", stream=True)
    assert result == "streamed-ok"
    assert _FakeRealAgent.stream_calls == ["hello"]


@pytest.mark.asyncio
async def test_visual_cache_identity_coalesces_inflight_and_skips_slot_acquisition() -> None:
    from types import SimpleNamespace
    from app.atlasclaw.auth.models import UserInfo
    from app.atlasclaw.core.token_pool import TokenEntry

    token = TokenEntry(
        token_id="db-model:vis-1",
        provider="opencode",
        model="kimi-k3.1-pro",
        api_key="secret-a",
        base_url="https://opencode.ai/zen/go/v1",
        api_type="openai",
        capabilities={"vision": True},
    )
    resolve_calls = 0
    release_gate = asyncio.Event()
    entered = asyncio.Event()

    class _TrackingSemaphore:
        def __init__(self) -> None:
            self.acquire_count = 0

        async def acquire(self) -> bool:
            self.acquire_count += 1
            return True

        def release(self) -> None:
            pass

    slot = _TrackingSemaphore()

    class _Resolver:
        async def resolve(self, target, *, authz=None, required_capabilities=None, admission=None):
            nonlocal resolve_calls
            resolve_calls += 1
            entered.set()
            await release_gate.wait()
            return SimpleNamespace(token=token)

    class _Pool:
        async def get_or_create(self, agent_id, tok, factory):
            return SimpleNamespace(
                agent=SimpleNamespace(model=object(), model_settings={"temperature": 0.7}),
                concurrency_sem=slot,
            )

    runtime = ProviderVisualRuntime(
        SimpleNamespace(
            agent=SimpleNamespace(model=object(), model_settings={}),
            agent_id="main",
            agent_pool=_Pool(),
            agent_factory=lambda *_args: None,
        ),
        binding_resolver=_Resolver(),
        authz=AuthorizationContext(
            user=UserInfo(user_id="alice"),
            permissions={
                "skills": {"allow_all": False, "skill_permissions": []},
                "providers": {
                    "allow_all": False,
                    "provider_permissions": [{
                        "provider_type": "audit-report", "instance_name": "default", "allowed": True,
                    }],
                },
            },
        ),
        provider_type="audit-report",
        provider_instance="default",
        user_id="alice",
        skill_registry=SimpleNamespace(md_snapshot=lambda: [{
            "name": "audit-report", "qualified_name": "audit-report:audit-report",
            "provider": "audit-report", "metadata": {"provider_type": "audit-report"},
        }]),
    )

    t1 = asyncio.create_task(runtime.visual_cache_identity(skill_id="audit-report:audit-report", reasoning_effort="low"))
    t2 = asyncio.create_task(runtime.visual_cache_identity(skill_id="audit-report:audit-report", reasoning_effort="low"))
    t3 = asyncio.create_task(runtime.visual_cache_identity(skill_id="audit-report:audit-report", reasoning_effort="low"))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    release_gate.set()
    id2, id3 = await asyncio.gather(t2, t3)

    assert id2 and id2 == id3
    assert resolve_calls == 1
    assert slot.acquire_count == 0

    token.api_key = "secret-b"
    id4 = await runtime.visual_cache_identity(skill_id="audit-report:audit-report", reasoning_effort="low")
    assert id4 and id4 != id2
    assert resolve_calls == 2
    assert slot.acquire_count == 0
