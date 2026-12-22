# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Model configuration routes."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
import uuid
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic_ai import Agent, UnexpectedModelBehavior, capture_run_messages
from pydantic_ai.messages import ModelResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.atlasclaw.auth.guards import (
    AuthorizationContext,
    ensure_any_permission,
    ensure_permission,
    get_authorization_context,
)
from app.atlasclaw.bootstrap.startup_helpers import (
    _missing_token_fields,
    _provider_allows_empty_api_key,
    build_token_entries,
    create_pydantic_model,
    is_placeholder_api_key,
)
from app.atlasclaw.core.token_pool import TokenEntry
from app.atlasclaw.core.trace import TraceContext, bind_trace_context
from app.atlasclaw.db import get_db_session_dependency as get_db_session
from app.atlasclaw.db.models import ModelConfigModel
from app.atlasclaw.db.orm.audit import AuditService
from app.atlasclaw.db.orm.model_config import ModelConfigService
from app.atlasclaw.db.orm.model_token_config import mask_api_key
from app.atlasclaw.db.schemas import (
    FileModelConfigResponse,
    ModelConfigCreate,
    ModelConfigListResponse,
    ModelConfigResponse,
    ModelConfigUpdate,
    ModelConfigVerifyRequest,
    ModelConfigVerifyResponse,
)

router = APIRouter(tags=["Database API"])
logger = logging.getLogger(__name__)


async def _commit_and_refresh_runtime_tokens(session: AsyncSession) -> None:
    """Commit model config writes and immediately refresh the live runtime token pool."""
    await session.commit()
    try:
        from app.atlasclaw.api import deps_context

        api_context = getattr(deps_context, "_api_context", None)
        runner = getattr(api_context, "agent_runner", None)
        token_policy = getattr(runner, "token_policy", None)
        refresh_tokens = getattr(token_policy, "refresh_tokens", None)
        if callable(refresh_tokens):
            await refresh_tokens()
    except Exception:  # noqa: BLE001 - change is already committed and re-read on next resolve()
        logger.warning("Immediate runtime token pool refresh failed after model config update", exc_info=True)


_BLOCKED_VERIFY_HOSTS = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata.goog",
        "fd00:ec2::254",
    }
)


def _credential_status_for(provider: str, raw_api_key: Optional[str]) -> tuple[bool, Literal["configured", "unbound"]]:
    """Return (has_api_key, credential_status) without exposing secret values."""
    cleaned = str(raw_api_key or "").strip()
    has_key = bool(cleaned and not is_placeholder_api_key(cleaned))
    if has_key or _provider_allows_empty_api_key(provider):
        return has_key, "configured"
    return False, "unbound"


def _assert_safe_verify_ip(ip_obj: ipaddress._BaseAddress) -> None:
    """Reject link-local, metadata, unspecified, and multicast targets (including IPv4-mapped IPv6)."""
    effective_ip = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
    if (
        str(effective_ip).lower() in _BLOCKED_VERIFY_HOSTS
        or str(ip_obj).lower() in _BLOCKED_VERIFY_HOSTS
    ):
        raise HTTPException(status_code=422, detail="base_url points to a restricted metadata host")
    if effective_ip.is_link_local or ip_obj.is_link_local:
        raise HTTPException(status_code=422, detail="base_url points to a restricted link-local address")
    if effective_ip.is_unspecified or effective_ip.is_multicast:
        raise HTTPException(status_code=422, detail="base_url points to a restricted network address")


async def _validate_verify_base_url(base_url: str, *, api_type: str) -> None:
    """Reject non-HTTP(S) schemes, embedded URL credentials, and cloud metadata SSRF targets."""
    cleaned = str(base_url or "").strip()
    if not cleaned:
        if api_type == "google":
            return
        raise HTTPException(status_code=422, detail="base_url is required for this provider")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=422, detail="base_url must be a valid http(s) URL")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=422, detail="base_url must not contain embedded credentials")
    host = parsed.hostname.strip().lower().rstrip(".")
    if host in _BLOCKED_VERIFY_HOSTS:
        raise HTTPException(status_code=422, detail="base_url points to a restricted metadata host")
    try:
        ip_obj = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        _assert_safe_verify_ip(ip_obj)
        return
    try:
        addr_infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError:
        addr_infos = []
    for _family, _type, _proto, _canon, sockaddr in addr_infos:
        raw_addr = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_addr)
        except ValueError:
            continue
        _assert_safe_verify_ip(resolved_ip)


def _sanitize_model_audit_payload(response: ModelConfigResponse) -> dict[str, Any]:
    """Build secret-free snapshot for audit logging."""
    return {
        "id": response.id,
        "name": response.name,
        "display_name": response.display_name,
        "provider": response.provider,
        "model_id": response.model_id,
        "base_url": response.base_url,
        "api_type": response.api_type,
        "has_api_key": response.has_api_key,
        "credential_status": response.credential_status,
        "is_active": response.is_active,
        "priority": response.priority,
        "weight": response.weight,
    }


def _scrub_secret(text: str, secret: str) -> str:
    cleaned = str(text or "").strip()
    if secret and len(secret) >= 4:
        cleaned = cleaned.replace(secret, "***")
    return cleaned[:400]


def _file_model_configs(request: Request) -> list[FileModelConfigResponse]:
    """Expose only display fields from the loaded configuration, never raw credentials."""
    config = getattr(request.app.state, "config", None)
    if config is None or getattr(config, "model", None) is None:
        return []
    if (
        not config.model.tokens
        and not getattr(config.model, "providers", None)
        and "primary" not in config.model.model_fields_set
    ):
        return []
    active, _ = build_token_entries(config)
    configured, _ = build_token_entries(config, include_unusable=True)
    available = {(entry.token_id, entry.credential_fingerprint) for entry in active}
    items: list[FileModelConfigResponse] = []
    for index, entry in enumerate(configured):
        has_key, cred_status = _credential_status_for(entry.provider, entry.api_key)
        items.append(
            FileModelConfigResponse(
                id=f"file:{index}",
                name=entry.token_id,
                provider=entry.provider,
                model_id=entry.model,
                base_url=entry.base_url,
                api_key_masked=mask_api_key(entry.api_key) if has_key else None,
                has_api_key=has_key,
                credential_status=cred_status,
                api_type=entry.api_type,
                context_window=entry.context_window,
                max_tokens=config.model.max_tokens,
                temperature=config.model.temperature,
                capabilities=entry.capabilities,
                priority=entry.priority,
                weight=entry.weight,
                is_active=(entry.token_id, entry.credential_fingerprint) in available,
            )
        )
    return items


def _model_config_to_response(model: ModelConfigModel) -> ModelConfigResponse:
    """Convert ORM model to API response."""
    decrypted_key = ModelConfigService.get_decrypted_api_key(model)
    has_key, cred_status = _credential_status_for(model.provider, decrypted_key)
    return ModelConfigResponse(
        id=model.id,
        name=model.name,
        display_name=model.display_name,
        provider=model.provider,
        model_id=model.model_id,
        base_url=model.base_url,
        api_key_masked=ModelConfigService.get_masked_api_key(model) if has_key else None,
        has_api_key=has_key,
        credential_status=cred_status,
        api_type=model.api_type,
        context_window=model.context_window,
        max_tokens=model.max_tokens,
        temperature=model.temperature,
        description=model.description,
        capabilities=ModelConfigService.get_capabilities(model),
        priority=model.priority,
        weight=model.weight,
        is_active=model.is_active,
        config=ModelConfigService.get_config(model),
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


@router.post("/model-configs", response_model=ModelConfigResponse, status_code=201)
async def create_model_config(
    model_data: ModelConfigCreate,
    session: AsyncSession = Depends(get_db_session),
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> ModelConfigResponse:
    """Create a new Model configuration."""
    ensure_permission(authz, "model_configs.create", detail="Missing permission: model_configs.create")
    if model_data.api_key and is_placeholder_api_key(model_data.api_key):
        raise HTTPException(status_code=422, detail="API key cannot be a placeholder value")
    existing = await ModelConfigService.get_by_name(session, model_data.name)
    if existing:
        raise HTTPException(status_code=409, detail=f"Model config '{model_data.name}' already exists")

    model = await ModelConfigService.create(session, model_data)
    response = _model_config_to_response(model)
    await AuditService.log_audit(
        session=session,
        entity_type="model_config",
        entity_id=model.id,
        action="CREATE",
        user_id=authz.user.user_id,
        new_value=_sanitize_model_audit_payload(response),
    )
    await _commit_and_refresh_runtime_tokens(session)
    return response


@router.post("/model-configs/verify", response_model=ModelConfigVerifyResponse)
async def verify_model_config(
    body: ModelConfigVerifyRequest,
    session: AsyncSession = Depends(get_db_session),
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> ModelConfigVerifyResponse:
    """Verify connectivity of a model and API token configuration before or after saving."""
    ensure_any_permission(
        authz,
        ("model_configs.create", "model_configs.edit", "tokens.create", "tokens.edit"),
        detail="Missing permission: model_configs.create or model_configs.edit",
    )
    from app.atlasclaw.models.providers import BUILTIN_PROVIDERS

    provider = body.provider.strip().lower()
    model_id = body.model_id.strip()
    preset = BUILTIN_PROVIDERS.get(provider)
    supplied_api_key = (body.api_key or "").strip()
    requested_config_id = (body.model_config_id or "").strip()
    existing_model: Optional[ModelConfigModel] = None
    if requested_config_id.startswith("file:"):
        if not supplied_api_key and not _provider_allows_empty_api_key(provider):
            raise HTTPException(
                status_code=400,
                detail="Please enter an API key to test a configuration-file model",
            )
    elif requested_config_id:
        existing_model = await ModelConfigService.get_by_id(session, requested_config_id)
        if existing_model is None:
            raise HTTPException(status_code=404, detail="Model config not found")

    api_type = (
        (body.api_type or "").strip().lower()
        or (existing_model.api_type if existing_model else "")
        or (preset.api_type if preset else "openai")
    )
    base_url = (
        (body.base_url or "").strip()
        or (existing_model.base_url or "" if existing_model else "")
        or (preset.base_url if preset else "")
    ).strip()
    api_key = supplied_api_key
    if not api_key and existing_model is not None:
        existing_provider = str(existing_model.provider or "").strip().lower()
        existing_preset = BUILTIN_PROVIDERS.get(existing_provider)
        existing_api_type = (
            str(existing_model.api_type or "").strip().lower()
            or (existing_preset.api_type if existing_preset else "openai")
        )
        existing_base_url = (
            str(existing_model.base_url or "").strip()
            or (existing_preset.base_url if existing_preset else "")
        ).strip()
        if (
            provider != existing_provider
            or api_type != existing_api_type
            or base_url.rstrip("/") != existing_base_url.rstrip("/")
        ):
            raise HTTPException(
                status_code=400,
                detail="Please re-enter the API key when testing a modified provider or endpoint URL",
            )
        api_key = (ModelConfigService.get_decrypted_api_key(existing_model) or "").strip()

    await _validate_verify_base_url(base_url, api_type=api_type)

    candidate = TokenEntry(
        token_id=f"verify-{provider}",
        provider=provider,
        model=model_id,
        base_url=base_url,
        api_key=api_key,
        api_type=api_type,
    )
    missing = _missing_token_fields(candidate)
    if missing:
        return ModelConfigVerifyResponse(
            ok=False,
            latency_ms=0,
            resolved_model=model_id,
            error_code="missing_credentials",
            detail=f"Missing or placeholder fields: {', '.join(missing)}",
        )

    started = time.monotonic()
    probe_id = uuid.uuid4().hex
    try:
        with bind_trace_context(
            TraceContext(
                trace_id=f"verify-{probe_id}",
                session_key=f"model-verify:{probe_id}",
            )
        ):
            model_instance = create_pydantic_model(candidate)
            probe_agent = Agent(model_instance)
            with capture_run_messages() as messages:
                try:
                    await asyncio.wait_for(
                        probe_agent.run("Reply with OK.", model_settings={"max_tokens": 32}),
                        timeout=30.0,
                    )
                except UnexpectedModelBehavior:
                    reply = messages[-1] if messages else None
                    if not isinstance(reply, ModelResponse) or reply.finish_reason != "length":
                        raise
                    # Some providers report reasoning tokens without exposing the reasoning text.
                    usage = reply.usage
                    details = getattr(usage, "details", None) or {}
                    if not (
                        reply.thinking
                        or (getattr(usage, "output_reasoning_tokens", None) or 0) > 0
                        or (details.get("reasoning_tokens") or 0) > 0
                        or (details.get("thoughts_tokens") or 0) > 0
                    ):
                        raise
        elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
        return ModelConfigVerifyResponse(
            ok=True,
            latency_ms=elapsed_ms,
            resolved_model=model_id,
            detail="Connection verified",
        )
    except asyncio.TimeoutError:
        elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
        return ModelConfigVerifyResponse(
            ok=False,
            latency_ms=elapsed_ms,
            resolved_model=model_id,
            error_code="timeout",
            detail="Model connection timed out after 30s",
        )
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
        return ModelConfigVerifyResponse(
            ok=False,
            latency_ms=elapsed_ms,
            resolved_model=model_id,
            error_code="verification_failed",
            detail=_scrub_secret(str(exc), api_key) or "Model verification failed",
        )


@router.get("/model-configs", response_model=ModelConfigListResponse)
async def list_model_configs(
    request: Request,
    provider: Optional[str] = Query(None, description="Filter by provider"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    session: AsyncSession = Depends(get_db_session),
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> ModelConfigListResponse:
    """List all Model configurations with optional filtering."""
    ensure_permission(authz, "model_configs.view", detail="Missing permission: model_configs.view")
    models, total = await ModelConfigService.list_all(
        session,
        provider=provider,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )
    return ModelConfigListResponse(
        model_configs=[_model_config_to_response(model) for model in models],
        total=total,
        file_models=[model for model in _file_model_configs(request)
                     if (provider is None or model.provider == provider)
                     and (is_active is None or model.is_active == is_active)],
    )


@router.get("/model-configs/{config_id}", response_model=ModelConfigResponse)
async def get_model_config(
    config_id: str,
    session: AsyncSession = Depends(get_db_session),
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> ModelConfigResponse:
    """Get Model configuration by ID."""
    ensure_permission(authz, "model_configs.view", detail="Missing permission: model_configs.view")
    model = await ModelConfigService.get_by_id(session, config_id)
    if model is None:
        raise HTTPException(status_code=404, detail="Model config not found")
    return _model_config_to_response(model)


@router.put("/model-configs/{config_id}", response_model=ModelConfigResponse)
async def update_model_config(
    config_id: str,
    model_data: ModelConfigUpdate,
    session: AsyncSession = Depends(get_db_session),
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> ModelConfigResponse:
    """Update a Model configuration."""
    ensure_permission(authz, "model_configs.edit", detail="Missing permission: model_configs.edit")
    if config_id.startswith("file:"):
        raise HTTPException(status_code=403, detail="Configuration-file models are read-only")
    if model_data.api_key and is_placeholder_api_key(model_data.api_key):
        raise HTTPException(status_code=422, detail="API key cannot be a placeholder value")
    existing = await ModelConfigService.get_by_id(session, config_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Model config not found")
    old_snapshot = _sanitize_model_audit_payload(_model_config_to_response(existing))
    model = await ModelConfigService.update(session, config_id, model_data)
    if model is None:
        raise HTTPException(status_code=404, detail="Model config not found")
    response = _model_config_to_response(model)
    await AuditService.log_audit(
        session=session,
        entity_type="model_config",
        entity_id=config_id,
        action="UPDATE",
        user_id=authz.user.user_id,
        old_value=old_snapshot,
        new_value=_sanitize_model_audit_payload(response),
    )
    await _commit_and_refresh_runtime_tokens(session)
    return response


@router.delete("/model-configs/{config_id}", status_code=204)
async def delete_model_config(
    config_id: str,
    session: AsyncSession = Depends(get_db_session),
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> None:
    """Delete a Model configuration."""
    ensure_permission(authz, "model_configs.delete", detail="Missing permission: model_configs.delete")
    if config_id.startswith("file:"):
        raise HTTPException(status_code=403, detail="Configuration-file models are read-only")
    existing = await ModelConfigService.get_by_id(session, config_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Model config not found")
    old_snapshot = _sanitize_model_audit_payload(_model_config_to_response(existing))
    deleted = await ModelConfigService.delete(session, config_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Model config not found")
    await AuditService.log_audit(
        session=session,
        entity_type="model_config",
        entity_id=config_id,
        action="DELETE",
        user_id=authz.user.user_id,
        old_value=old_snapshot,
    )
    await _commit_and_refresh_runtime_tokens(session)
