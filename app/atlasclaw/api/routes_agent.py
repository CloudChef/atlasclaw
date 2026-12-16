# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

from __future__ import annotations

import re
import uuid
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, status

from ..auth.models import ANONYMOUS_USER, UserInfo
from ..auth.guards import (
    AuthorizationContext,
    get_optional_authorization_context,
    has_permission,
)
from ..agent.runner_tool.runner_execution_payload import build_no_runtime_capability_answer
from ..agent.selected_capability import SELECTED_CAPABILITY_KEY
from ..session.context import SessionKey
from ..core.embed.snapshot_store import (
    SnapshotGenerationError,
    SnapshotNotFoundError,
)
from .agent_capabilities import build_agent_capabilities, resolve_selected_capability
from .deps_context import APIContext, get_api_context
from .routes_embed import embed_session_matches_scope
from .schemas import AgentRunRequest, AgentRunResponse, AgentStatusResponse
from .services.run_service import (
    abort_run,
    build_provider_config,
    complete_run_with_static_answer,
    execute_agent_run,
    get_run_or_404,
    init_run,
    normalize_user_message,
)

_LEADING_SLASH_COMMAND_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9_.-]*(?=$|\s)")


def _leading_slash_command(message: str) -> str:
    """Return the explicit leading slash command token from a user message."""
    match = _LEADING_SLASH_COMMAND_RE.match(str(message or "").lstrip())
    return match.group(0).lower() if match else ""


async def _filter_enabled_provider_instances(
    *,
    ctx: APIContext,
    provider_instances: dict[str, Any],
) -> dict[str, Any]:
    """Remove globally disabled Providers from new task discovery and selection."""
    resolver = getattr(ctx, "model_binding_resolver", None)
    effective_instances = getattr(resolver, "effective_provider_instances", None)
    if callable(effective_instances):
        provider_instances = await effective_instances(provider_instances or {})
    is_enabled = getattr(resolver, "provider_is_enabled", None)
    if not callable(is_enabled):
        return provider_instances
    filtered: dict[str, Any] = {}
    for provider_type, instances in (provider_instances or {}).items():
        if not isinstance(instances, dict):
            continue
        active_instances: dict[str, Any] = {}
        for instance_name, config in instances.items():
            if await is_enabled(str(provider_type), str(instance_name)):
                active_instances[str(instance_name)] = config
        if active_instances:
            filtered[str(provider_type)] = active_instances
    return filtered


async def _resolve_slash_capability(
    *,
    ctx: APIContext,
    authz: AuthorizationContext | None,
    provider_instances: dict[str, Any],
    slash_command: str,
) -> dict[str, Any] | None:
    """Resolve an explicit slash command through the request-visible catalog."""
    enabled_instances = await _filter_enabled_provider_instances(
        ctx=ctx,
        provider_instances=provider_instances,
    )
    return resolve_selected_capability(
        ctx=ctx,
        selected={"command": slash_command},
        authz=authz,
        provider_instances=enabled_instances,
    )


def _build_embed_turn_context(snapshot: Any) -> dict[str, Any]:
    """Copy the validated Snapshot's optional page defaults into one ordinary turn."""
    return {
        "page_type": snapshot.page_type,
        "object": snapshot.object.model_dump(),
        "context_generation": snapshot.generation,
        "default_skill": {
            "ref": snapshot.skill_ref,
            "name": snapshot.skill_name,
            "description": snapshot.skill_description,
            "provider_type": snapshot.provider_type,
            "provider_instance": snapshot.provider_instance,
        },
    }


async def _ensure_runnable_session(ctx: APIContext, auth_user: UserInfo, session_key: str) -> None:
    parsed = SessionKey.from_string(session_key)
    if parsed.user_id != auth_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session not found: {session_key}",
        )

    manager = ctx.session_manager_router.for_user(auth_user.user_id)
    session = await manager.get_session(session_key)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session not found: {session_key}",
        )


def _get_owned_run_or_404(ctx: APIContext, run_id: str, auth_user: UserInfo) -> dict[str, Any]:
    run_info = get_run_or_404(ctx, run_id)
    parsed = SessionKey.from_string(str(run_info.get("session_key") or ""))
    if parsed.user_id != auth_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run not found: {run_id}",
        )
    return run_info


async def _resolve_runner_model_readiness(
    ctx: APIContext,
    *,
    agent_id: str = "main",
    refresh: bool = True,
) -> tuple[bool, int]:
    """Return (model_ready, active_model_count) for the target runtime agent runner."""
    runner = None
    if ctx.agent_runners:
        runner = ctx.agent_runners.get(agent_id) or ctx.agent_runners.get("main")
    if runner is None:
        runner = ctx.agent_runner
    if runner is None:
        return False, 0

    token_policy = getattr(runner, "token_policy", None)
    if token_policy is not None:
        if refresh and callable(getattr(token_policy, "refresh_tokens", None)):
            try:
                await token_policy.refresh_tokens()
            except Exception:  # noqa: BLE001
                pass
        pool_tokens = getattr(getattr(token_policy, "token_pool", None), "tokens", None) or {}
        count = len(pool_tokens)
        return count > 0, count
    if getattr(runner, "agent", None) is not None:
        return True, 1
    return False, 0


def register_agent_routes(router: APIRouter) -> None:
    """Register chat-agent run and run-status routes on the shared API router."""

    @router.get("/agent/model-status")
    async def get_agent_model_status(
        request_obj: Request,
        ctx: APIContext = Depends(get_api_context),
    ) -> dict[str, Any]:
        user_info: UserInfo = getattr(request_obj.state, "user_info", ANONYMOUS_USER)
        auth_cfg = getattr(getattr(request_obj.app.state, "config", None), "auth", None)
        auth_enabled = bool(auth_cfg and getattr(auth_cfg, "enabled", True))
        can_configure_models = False
        if user_info.user_id != "anonymous":
            try:
                authz = await get_optional_authorization_context(request_obj)
            except Exception:  # noqa: BLE001
                authz = None
            if authz is not None:
                can_configure_models = bool(
                    authz.is_admin
                    or has_permission(authz, "model_configs.create")
                    or has_permission(authz, "model_configs.edit")
                )
            elif not auth_enabled:
                can_configure_models = True
        elif not auth_enabled:
            can_configure_models = True

        model_ready, active_model_count = await _resolve_runner_model_readiness(
            ctx,
            refresh=True,
        )
        return {
            "model_ready": model_ready,
            "active_model_count": active_model_count,
            "can_configure_models": can_configure_models,
        }

    @router.get("/agent/capabilities")
    async def list_agent_capabilities(
        request_obj: Request,
        ctx: APIContext = Depends(get_api_context),
    ) -> dict[str, Any]:
        user_info: UserInfo = getattr(request_obj.state, "user_info", ANONYMOUS_USER)
        if user_info.user_id == "anonymous":
            return {"count": 0, "capabilities": []}
        try:
            authz = await get_optional_authorization_context(request_obj)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to resolve permissions for agent capabilities.",
            ) from exc
        provider_config = build_provider_config(ctx) or (ctx.provider_instances or {})
        provider_config = await _filter_enabled_provider_instances(
            ctx=ctx,
            provider_instances=provider_config,
        )
        return build_agent_capabilities(
            ctx=ctx,
            authz=authz,
            provider_instances=provider_config,
        )

    @router.post("/agent/run", response_model=AgentRunResponse)
    async def start_agent_run(
        request_obj: Request,
        request: AgentRunRequest,
        background_tasks: BackgroundTasks,
        ctx: APIContext = Depends(get_api_context),
    ) -> AgentRunResponse:
        run_id = str(uuid.uuid4())
        user_info: UserInfo = getattr(request_obj.state, "user_info", ANONYMOUS_USER)
        await _ensure_runnable_session(ctx, user_info, request.session_key)
        request_cookies = dict(request_obj.cookies)
        provider_config = build_provider_config(ctx)
        provider_instances_for_request = provider_config or (ctx.provider_instances or {})
        safe_message = normalize_user_message(request.message)
        if request.attachment_ids and len(set(request.attachment_ids)) != len(request.attachment_ids):
            raise HTTPException(422, detail="Duplicate attachments are not allowed.")
        if not safe_message.strip() and not request.attachment_ids:
            raise HTTPException(422, detail="Enter a message or attach a file.")

        # Resolve user skill permissions for agent context filtering.
        # This is fail-closed: if permission resolution fails, the run is
        # rejected rather than falling through without permissions.
        #
        # Sentinel semantics:
        #   user_skill_permissions = None  -> no RBAC (anonymous / no-DB mode)
        #   user_skill_permissions = []    -> RBAC resolved, no grants (deny-all)
        #   user_skill_permissions = [...]  -> RBAC resolved, per-skill grants
        user_skill_permissions: list[dict] | None = None
        user_provider_permissions: list[dict] | None = None
        resolved_authz: AuthorizationContext | None = None
        try:
            from app.atlasclaw.db.database import get_db_manager
            db_mgr = get_db_manager()
            if db_mgr is None or db_mgr._session_factory is None:
                # No database configured (anonymous / file-only mode) -- skip RBAC.
                print("[SkillFilter] No DB available, skipping permission resolution")
            else:
                db_session = db_mgr._session_factory()
                try:
                    from ..auth.guards import resolve_authorization_context
                    authz = await resolve_authorization_context(db_session, user_info)
                    resolved_authz = authz
                    skills_section = authz.permissions.get("skills", {})
                    user_skill_permissions = None if skills_section.get("allow_all") is True else skills_section.get("skill_permissions", [])
                    providers_section = authz.permissions.get("providers", {})
                    user_provider_permissions = None if providers_section.get("allow_all") is True else providers_section.get("provider_permissions", [])
                    disabled_skills = [
                        s.get("skill_id") for s in user_skill_permissions
                        if not s.get("enabled")
                    ] if isinstance(user_skill_permissions, list) else []
                    print(
                        f"[SkillFilter] user={user_info.user_id} total_perms={len(user_skill_permissions) if isinstance(user_skill_permissions, list) else 'all'} disabled={disabled_skills}"
                    )
                    await db_session.commit()
                except Exception as exc:
                    await db_session.rollback()
                    print(f"[SkillFilter] Permission resolution failed (fail-closed): {exc}")
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail="Failed to resolve skill permissions for this run.",
                    ) from exc
                finally:
                    await db_session.close()
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[SkillFilter] DB access failed (fail-closed): {exc}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to resolve skill permissions for this run.",
            ) from exc

        request_context = dict(request.context or {})
        reserved_context_prefixes = (
            "_trusted_provider_",
            "_provider_admission",
            "_provider_permissions",
            "_user_skill_permissions",
            "_authorization_context",
            "_selected_capability",
            "_skill_stage_",
            "_binding_",
            "_current_binding_",
        )
        for key in tuple(request_context):
            if str(key).strip().lower().startswith(reserved_context_prefixes):
                request_context.pop(key, None)
        if "embed_tool_name" in request_context or "allowed_page_tool_names" in request_context:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Embed runs do not accept client-selected Tools",
            )
        retired_page_controls = {
            key
            for key in ("allowed_page_skill_refs", "embed_scope")
            if key in request_context
        }
        if retired_page_controls:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Page-scoped capability controls are not accepted.",
            )
        request_context.pop("turn_context", None)
        request_context.pop("surface_id", None)
        embed_context_id = request_context.pop("embed_context_id", None)
        embed_generation = request_context.pop("context_generation", None)
        embed_fields = (embed_context_id, embed_generation)
        if any(value is not None for value in embed_fields):
            if not all(value is not None for value in embed_fields):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Embed context id and generation must be supplied together.",
                )
            integration = (
                ctx.embed_integration_registry.get()
                if ctx.embed_integration_registry is not None
                else None
            )
            if integration is None:
                raise HTTPException(status_code=404, detail="Embed integration not found")
            parsed_session = SessionKey.from_string(request.session_key)
            if not embed_session_matches_scope(
                parsed_session,
                user=user_info,
                agent_id=integration.agent_id,
                session_scope=integration.session_scope,
            ):
                raise HTTPException(status_code=404, detail="Chat session not found")
            try:
                snapshot = ctx.embed_context_store.get(
                    str(embed_context_id),
                    owner_user_id=user_info.user_id,
                    generation=int(embed_generation),
                )
            except SnapshotGenerationError as exc:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
            except (SnapshotNotFoundError, TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Embed context not found",
                ) from exc
            if not ctx.embed_context_store.is_latest(
                snapshot.context_id,
                owner_user_id=user_info.user_id,
                surface_id=snapshot.surface_id,
                generation=snapshot.generation,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Embed context no longer targets the current page",
                )
            request_context["turn_context"] = _build_embed_turn_context(snapshot)
        request_context.pop(SELECTED_CAPABILITY_KEY, None)
        selected_capability = request_context.pop("selected_capability", None)
        canonical_capability: dict[str, Any] | None = None
        if selected_capability is not None:
            provider_instances_for_request = await _filter_enabled_provider_instances(
                ctx=ctx,
                provider_instances=provider_instances_for_request,
            )
            canonical_capability = resolve_selected_capability(
                ctx=ctx,
                selected=selected_capability,
                authz=resolved_authz,
                provider_instances=provider_instances_for_request,
            )
            if canonical_capability is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Selected skill or provider capability is not available.",
            )
            request_context[SELECTED_CAPABILITY_KEY] = canonical_capability

        slash_command = _leading_slash_command(safe_message)
        if slash_command:
            slash_capability = await _resolve_slash_capability(
                ctx=ctx,
                authz=resolved_authz,
                provider_instances=provider_instances_for_request,
                slash_command=slash_command,
            )
            selected_command = str(
                (canonical_capability or {}).get("command") or ""
            ).strip().lower()
            selected_command_mismatch = (
                canonical_capability is not None
                and selected_command != slash_command
            )
            if slash_capability is None or selected_command_mismatch:
                init_run(ctx, run_id, request.session_key, safe_message, request.timeout_seconds)
                await complete_run_with_static_answer(
                    ctx,
                    run_id=run_id,
                    session_key=request.session_key,
                    user_message=safe_message,
                    answer=build_no_runtime_capability_answer(),
                    reason="unavailable_slash_capability",
                )
                return AgentRunResponse(
                    run_id=run_id,
                    status="completed",
                    session_key=request.session_key,
                )
            canonical_capability = slash_capability
            request_context[SELECTED_CAPABILITY_KEY] = canonical_capability

        # Always pass RBAC result to runtime when DB is available (including
        # empty list which means deny-all).  Only skip when RBAC is not
        # enabled at all (None sentinel).
        if user_skill_permissions is not None:
            request_context = {
                **(request_context or {}),
                "_user_skill_permissions": user_skill_permissions,
            }
        if user_provider_permissions is not None:
            request_context = {
                **(request_context or {}),
                "_provider_permissions": user_provider_permissions,
            }
        if request.model and str(request.model).strip():
            request_context = {
                **(request_context or {}),
                "model": str(request.model).strip(),
            }

        target_agent_id = SessionKey.from_string(request.session_key).agent_id or "main"
        model_ready, _ = await _resolve_runner_model_readiness(
            ctx,
            agent_id=target_agent_id,
            refresh=True,
        )
        if not model_ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "model_not_configured",
                    "message": "No active model is configured. Please configure a model and API token first.",
                },
            )

        init_run(ctx, run_id, request.session_key, safe_message, request.timeout_seconds)

        # Keep validated attachment data outside client-supplied context.
        if request.attachment_ids:
            from .routes_chat_attachments import attachment_store, image_http_error
            from ..core.chat_attachments import ImageInputError
            try:
                ctx.active_runs[run_id]["attachments"] = await attachment_store(ctx, user_info).resolve(
                    request.session_key, request.attachment_ids, bind=True,
                )
            except ImageInputError as exc:
                ctx.active_runs.pop(run_id, None)
                ctx.sse_manager.close_stream(run_id)
                raise image_http_error(exc) from exc

        background_tasks.add_task(
            execute_agent_run,
            ctx,
            run_id,
            request.session_key,
            safe_message,
            request.timeout_seconds,
            user_info,
            request_cookies,
            provider_config,
            request_context,
            authorization_context=resolved_authz,
        )

        return AgentRunResponse(
            run_id=run_id,
            status="running",
            session_key=request.session_key,
        )

    @router.get("/agent/runs/{run_id}/stream")
    async def stream_agent_run(
        request_obj: Request,
        run_id: str,
        last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
        ctx: APIContext = Depends(get_api_context),
    ):
        user_info: UserInfo = getattr(request_obj.state, "user_info", ANONYMOUS_USER)
        _get_owned_run_or_404(ctx, run_id, user_info)
        return await ctx.sse_manager.create_response(run_id, last_event_id=last_event_id)

    @router.get("/agent/runs/{run_id}", response_model=AgentStatusResponse)
    async def get_agent_status(
        request_obj: Request,
        run_id: str,
        ctx: APIContext = Depends(get_api_context),
    ) -> AgentStatusResponse:
        user_info: UserInfo = getattr(request_obj.state, "user_info", ANONYMOUS_USER)
        run_info = _get_owned_run_or_404(ctx, run_id, user_info)

        return AgentStatusResponse(
            run_id=run_id,
            status=run_info.get("status", "unknown"),
            started_at=run_info.get("started_at"),
            completed_at=run_info.get("completed_at"),
            tokens_used=run_info.get("tokens_used", 0),
            error=run_info.get("error"),
        )

    @router.post("/agent/runs/{run_id}/abort")
    async def abort_agent_run(
        request_obj: Request,
        run_id: str,
        ctx: APIContext = Depends(get_api_context),
    ) -> dict[str, Any]:
        user_info: UserInfo = getattr(request_obj.state, "user_info", ANONYMOUS_USER)
        _get_owned_run_or_404(ctx, run_id, user_info)
        actual_status = abort_run(ctx, run_id)
        return {"status": actual_status, "run_id": run_id}
