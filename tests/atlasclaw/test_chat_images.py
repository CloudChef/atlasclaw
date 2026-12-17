# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.
"""Critical image contracts: ownership, zero-call rejection, history and failover."""
import io
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI, File, Form, UploadFile as APIUploadFile
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError
from pydantic_ai import BinaryContent
from starlette.datastructures import UploadFile

from app.atlasclaw.agent.compaction import CompactionPipeline, CompactionConfig
from app.atlasclaw.agent.history_memory import HistoryMemoryCoordinator
from app.atlasclaw.agent.model_capabilities import image_capabilities
from app.atlasclaw.agent.runner_tool.runner_execution_payload import RunnerExecutionPayloadMixin
from app.atlasclaw.agent.runner_tool.runner_tool_gate_model import RunnerToolGateModelMixin
from app.atlasclaw.agent.stream import StreamEvent
from app.atlasclaw.agent.token_policy import DynamicTokenPolicy
from app.atlasclaw.api.routes import APIContext, install_request_validation_logging
from app.atlasclaw.api.services.run_service import execute_agent_run, init_run
from app.atlasclaw.auth.models import UserInfo
from app.atlasclaw.core.chat_attachments import ChatAttachments, ImageInputError, image_prompt
from app.atlasclaw.core.deps import SkillDeps
from app.atlasclaw.core.token_pool import TokenEntry, TokenPool
from app.atlasclaw.core.trace import sanitize_log_value
from app.atlasclaw.db.database import DatabaseConfig, init_database
from app.atlasclaw.db.orm.model_config import ModelConfigService
from app.atlasclaw.db.schemas import ModelConfigCreate, ModelConfigUpdate
from app.atlasclaw.session.context import SessionKey
from app.atlasclaw.session.manager import SessionManager
from app.atlasclaw.session.queue import SessionQueue
from app.atlasclaw.skills.registry import SkillRegistry


@pytest_asyncio.fixture
async def db(tmp_path):
    manager = await init_database(DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "images.db")))
    await manager.create_tables()
    yield manager
    await manager.close()


def png():
    file = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(file, format="PNG")
    return UploadFile(io.BytesIO(file.getvalue()), filename="image.png")


@pytest.mark.asyncio
async def test_first_capability_request_uses_newly_saved_model(db, monkeypatch):
    from fastapi import APIRouter
    from app.atlasclaw.api import routes_chat_attachments
    from app.atlasclaw.bootstrap.startup_helpers import load_runtime_token_entries

    async with db.get_session() as session:
        await ModelConfigService.create(session, ModelConfigCreate(
            name="new-model", provider="custom", model_id="vision-model",
            base_url="http://test.invalid", api_key="test-admin-key", capabilities={"vision": True},
        ))
    fallback = TokenEntry("json", "custom", "text-model", "http://test.invalid", "")
    pool = TokenPool(); pool.register_token(fallback)
    async def loader():
        return await load_runtime_token_entries([fallback])
    policy = DynamicTokenPolicy(pool, primary_token_id="json", token_loader=loader)
    async def owned_session(*args):
        pass
    monkeypatch.setattr(routes_chat_attachments, "_ensure_runnable_session", owned_session)
    router = APIRouter()
    routes_chat_attachments.register_chat_attachment_routes(router)
    endpoint = next(route.endpoint for route in router.routes if route.path.endswith("/input-capabilities"))
    ctx = SimpleNamespace(agent_runners={}, agent_runner=SimpleNamespace(token_policy=policy))
    result = await endpoint(SessionKey(user_id="alice").to_string(), user=UserInfo(user_id="alice"), ctx=ctx)
    assert result["model"] == "vision-model"
    assert result["vision"] is True


def test_image_request_validation_returns_422():
    app = FastAPI()
    install_request_validation_logging(app)

    @app.post("/images")
    async def upload(session_key: str = Form(...), files: list[APIUploadFile] = File(...)):
        return {}

    @app.post("/model")
    async def update_model(config: ModelConfigUpdate):
        return {}

    with TestClient(app) as client:
        response = client.post("/images", files={"files": ("image.png", b"image", "image/png")})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "session_key"]
        for invalid in ({"capabilities": {"vision": "false"}}, {"max_tokens": "invalid"}):
            response = client.post("/model", json=invalid)
            assert response.status_code == 422
            assert response.json()["detail"]


@pytest.mark.asyncio
async def test_attachment_validation_ownership_and_lifecycle(db, tmp_path):
    store = ChatAttachments(tmp_path, "alice")
    refs = await store.upload("session-a", [png()])
    identifier = refs[0]["id"]
    with pytest.raises(ImageInputError, match="attachment_not_found"):
        await ChatAttachments(tmp_path, "bob").content(identifier)
    with pytest.raises(ImageInputError, match="attachment_not_found"):
        await store.resolve("session-b", [identifier])
    with pytest.raises(ImageInputError, match="invalid_image"):
        await store.upload("session-a", [UploadFile(io.BytesIO(b"not a png"), filename="fake.png")])
    with pytest.raises(ImageInputError, match="too_many_files"):
        await store.upload("session-a", [png() for _ in range(5)])
    await store.resolve("session-a", [identifier], bind=True)
    await store.delete(identifier=identifier)  # Bound history cannot be deleted as a draft.
    assert (await store.content(identifier))[1] == "image/png"
    await store.delete(session_key="session-a")
    with pytest.raises(ImageInputError, match="attachment_not_found"):
        await store.content(identifier)


@pytest.mark.asyncio
async def test_runtime_declared_capability_rejects_without_model_call_and_refreshes(db, tmp_path):
    async with db.get_session() as session:
        row = await ModelConfigService.create(session, ModelConfigCreate(
            name="vision", provider="custom", model_id="model", base_url="http://test.invalid", capabilities={"vision": False},
        ))
        row_id = row.id
    token = TokenEntry("vision", "custom", "model", "http://test.invalid", "", source_model_config_id=row_id)
    pool = TokenPool(); pool.register_token(token)

    class Runner:
        token_policy = DynamicTokenPolicy(pool, primary_token_id="vision")
        calls = 0
        async def run(self, **kwargs):
            self.calls += 1
            assert isinstance(next(iter(kwargs["deps"].extra["_chat_image_inputs"].values())), BinaryContent)
            yield StreamEvent.assistant_delta("image seen")
            yield StreamEvent.runtime_update("answered", "Final answer ready.")
            yield StreamEvent.lifecycle_end()

    runner = Runner()
    ctx = APIContext(session_manager=SessionManager(workspace_path=str(tmp_path)),
                     session_queue=SessionQueue(), skill_registry=SkillRegistry(), agent_runner=runner)
    key = SessionKey(user_id="alice").to_string()
    manager = ctx.session_manager_router.for_user("alice")
    await manager.get_or_create(key)
    refs = await ChatAttachments(tmp_path, "alice").upload(key, [png()])
    for enabled in (False, True, False):
        async with db.get_session() as session:
            await ModelConfigService.update(session, row_id, ModelConfigUpdate(capabilities={"vision": enabled}))
        assert (await image_capabilities(runner))["vision"] is enabled
        run_id = f"{enabled}-{runner.calls}"
        init_run(ctx, run_id, key, "", 30)
        ctx.active_runs[run_id]["attachments"] = refs
        before = runner.calls
        await execute_agent_run(ctx, run_id, key, "", 30, user_info=UserInfo(user_id="alice"))
        assert runner.calls == before + int(enabled)
        assert ctx.active_runs[run_id]["status"] == "completed"
    with pytest.raises(ValidationError):
        ModelConfigUpdate(capabilities={"vision": "false"})


def test_native_image_history_roundtrip_and_trace_redaction():
    ref = {"id": "image-1", "name": "sample.png", "size": 10}
    image = BinaryContent(data=b"private-image-bytes", media_type="image/png", identifier=ref["id"],
                          vendor_metadata={"chat_attachment": ref})
    history = HistoryMemoryCoordinator(None, CompactionPipeline(CompactionConfig()))
    messages = [{"role": "user", "content": "", "metadata": {"attachments": [ref]}}]
    native = history.to_model_message_history(messages, image_inputs={ref["id"]: image})
    restored = history.normalize_messages(native)
    assert restored == messages
    extra = {"_chat_attachments": [ref], "_chat_image_inputs": {ref["id"]: image}}
    assert image_prompt("", extra)[1] is image
    assert image_prompt("follow up", extra, native) == "follow up"
    assert "private-image-bytes" not in str(restored)
    assert "secret-base64" not in str(sanitize_log_value({"url": "data:image/png;base64,secret-base64"}))
    assert "private-image-bytes" not in str(sanitize_log_value(image))


@pytest.mark.asyncio
@pytest.mark.parametrize("with_image", [False, True])
async def test_planning_and_recovery_forward_native_user_content(with_image):
    """Keep text and BinaryContent intact across both model-call boundaries."""
    image = BinaryContent(data=b"image", media_type="image/png", identifier="image-1")
    extra = {
        "_chat_attachments": [{"id": image.identifier}],
        "_chat_image_inputs": {image.identifier: image},
    } if with_image else {}
    deps = SkillDeps(session_key="image-boundary", channel="api", extra=extra)
    calls = []

    class Agent:
        async def run(self, prompt, **kwargs):
            calls.append(prompt)
            return SimpleNamespace(output="ok")

    agent = Agent()
    assert await RunnerToolGateModelMixin()._run_single_with_optional_override(
        agent=agent, user_message=image_prompt("describe", extra), deps=deps,
    ) == "ok"
    assert await RunnerExecutionPayloadMixin().run_single("describe", deps, agent=agent) == "ok"
    assert len(calls) == 2
    assert all(prompt == (["describe", image] if with_image else "describe") for prompt in calls)


def test_failover_never_selects_text_only_candidate():
    pool = TokenPool()
    for name, priority in [("primary", 10), ("text-only", 100), ("image-fallback", 1)]:
        pool.register_token(TokenEntry(name, "custom", name, "", "", priority=priority))
    policy = DynamicTokenPolicy(pool, primary_token_id="primary")
    assert policy.get_or_select_session_token("session").token_id == "primary"
    assert policy.mark_session_token_unhealthy(
        "session", eligible_token_ids={"image-fallback"},
    ).token_id == "image-fallback"
    assert policy.mark_session_token_unhealthy("session", eligible_token_ids=set()) is None


def test_planner_attachment_instructions_route_direct_image_qa_to_ordinary_respond():
    from app.atlasclaw.agent.prompt_sections import build_planner_attachment_instructions

    instructions = build_planner_attachment_instructions()
    assert "ordinary" in instructions
    assert "respond" in instructions
    assert "no targets" in instructions
    assert "If visual inspection is required, select an authorized vision-capable Skill" not in instructions

    prompt = RunnerToolGateModelMixin()._build_conversation_turn_planner_prompt(
        capability_index=[],
        attachment_planning=True,
    )
    assert instructions in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_all_skills", [False, True])
async def test_two_turn_image_analysis_and_followup_succeed_without_selecting_read_skill(
    db, tmp_path, allow_all_skills
):
    """Regression for CC-164317: Turn 1 OCR + Turn 2 historical image follow-up for CMP & admin."""
    from pydantic_ai import Agent as PydanticAgent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from app.atlasclaw.agent.prompt_builder import PromptBuilder, PromptBuilderConfig
    from app.atlasclaw.agent.runner import AgentRunner
    from app.atlasclaw.auth.guards import AuthorizationContext
    from app.atlasclaw.tools.registration import register_builtin_tools

    async with db.get_session() as session:
        row = await ModelConfigService.create(session, ModelConfigCreate(
            name=f"vision-main-{allow_all_skills}",
            provider="custom",
            model_id="vision-main",
            base_url="http://test.invalid",
            capabilities={"vision": True},
        ))
        row_id = row.id

    token = TokenEntry(
        "vision-main",
        "custom",
        "vision-main",
        "http://test.invalid",
        "key",
        source_model_config_id=row_id,
    )
    pool = TokenPool()
    pool.register_token(token)
    policy = DynamicTokenPolicy(pool, primary_token_id="vision-main")

    planner_prompts: list[str] = []
    execution_seen_binary_counts: list[int] = []

    def respond(messages, _info):
        system_texts = []
        user_parts = []
        binary_count = 0
        for msg in messages:
            msg_instructions = getattr(msg, "instructions", None)
            if msg_instructions:
                system_texts.append(str(msg_instructions))
            for part in getattr(msg, "parts", []):
                pkind = getattr(part, "part_kind", "")
                pcontent = getattr(part, "content", None)
                if pkind == "system-prompt":
                    system_texts.append(str(pcontent or ""))
                elif pkind == "user-prompt":
                    user_parts.append(pcontent)
                    if isinstance(pcontent, list):
                        binary_count += sum(isinstance(item, BinaryContent) for item in pcontent)
        joined_sys = "\n".join(system_texts)
        output_tools = getattr(_info, "output_tools", None) or []
        if "You are AtlasClaw's main conversation planner." in joined_sys or output_tools:
            planner_prompts.append(joined_sys)
            assert '"id": "skill:read"' not in joined_sys
            assert "skill:read" not in joined_sys
            plan_payload = {
                "route": "ordinary",
                "action": "respond",
                "target_capability_ids": [],
                "reason": "direct_image_qa",
            }
            if output_tools:
                return ModelResponse(
                    parts=[ToolCallPart(output_tools[0].name, plan_payload, tool_call_id="plan-call")]
                )
            return ModelResponse(
                parts=[TextPart('{"route":"ordinary","action":"respond","target_capability_ids":[],"reason":"direct_image_qa"}')]
            )
        execution_seen_binary_counts.append(binary_count)
        latest_user = user_parts[-1] if user_parts else ""
        latest_text = (
            "\n".join(item for item in latest_user if isinstance(item, str))
            if isinstance(latest_user, list)
            else str(latest_user)
        )
        if "英文单词" in latest_text:
            return ModelResponse(parts=[TextPart("VIOLET")])
        return ModelResponse(parts=[TextPart("6389")])

    registry = SkillRegistry()
    register_builtin_tools(registry)
    agent = PydanticAgent(FunctionModel(respond, model_name="vision-main"), deps_type=SkillDeps)
    registry.register_to_agent(agent)

    session_manager = SessionManager(workspace_path=str(tmp_path))
    runner = AgentRunner(
        agent=agent,
        session_manager=session_manager,
        prompt_builder=PromptBuilder(PromptBuilderConfig(workspace_path=str(tmp_path))),
        token_policy=policy,
    )
    ctx = APIContext(
        session_manager=session_manager,
        session_queue=SessionQueue(),
        skill_registry=registry,
        agent_runner=runner,
    )

    user = UserInfo(user_id="cmp-user", auth_type="cookie")
    authz = AuthorizationContext(
        user=user,
        permissions={
            "skills": {"allow_all": allow_all_skills, "skill_permissions": []},
            "providers": {"allow_all": allow_all_skills, "provider_permissions": []},
        },
        is_admin=allow_all_skills,
    )
    key = SessionKey(user_id="cmp-user", thread_id=f"topic-cc164317-{allow_all_skills}").to_string()
    scoped_mgr = ctx.session_manager_router.for_user("cmp-user")
    await scoped_mgr.get_or_create(key)

    refs = await ChatAttachments(tmp_path, "cmp-user").upload(key, [png()])

    # Turn 1: attach image and ask for English word only
    init_run(ctx, "run-turn-1", key, "只回复图片里的英文单词，不要输出任何数字。", 30)
    ctx.active_runs["run-turn-1"]["attachments"] = refs
    await execute_agent_run(
        ctx,
        "run-turn-1",
        key,
        "只回复图片里的英文单词，不要输出任何数字。",
        30,
        user_info=user,
        authorization_context=authz,
    )
    assert ctx.active_runs["run-turn-1"]["status"] == "completed"

    # Turn 2: no new attachments, follow-up on historical image
    init_run(ctx, "run-turn-2", key, "图片中的数字是多少？只回复四位数字，无法识别则明确说明。", 30)
    await execute_agent_run(
        ctx,
        "run-turn-2",
        key,
        "图片中的数字是多少？只回复四位数字，无法识别则明确说明。",
        30,
        user_info=user,
        authorization_context=authz,
    )
    assert ctx.active_runs["run-turn-2"]["status"] == "completed"

    transcript = await scoped_mgr.load_transcript(key)
    assert [(entry.role, entry.content) for entry in transcript] == [
        ("user", "只回复图片里的英文单词，不要输出任何数字。"),
        ("assistant", "VIOLET"),
        ("user", "图片中的数字是多少？只回复四位数字，无法识别则明确说明。"),
        ("assistant", "6389"),
    ]
    assert transcript[0].metadata.get("attachments", [{}])[0].get("id") == refs[0]["id"]
    # Both Turn 1 (current prompt) and Turn 2 (historical ModelRequest) saw native BinaryContent
    assert execution_seen_binary_counts == [1, 1]
    assert len(planner_prompts) >= 2
