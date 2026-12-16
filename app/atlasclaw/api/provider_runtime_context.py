# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Build the provider runtime context shared by HTTP routes and chat Skill tools."""

from __future__ import annotations

import inspect
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from sqlalchemy import select

from app.atlasclaw.auth.guards import (
    effective_provider_operations,
    has_permission,
    has_provider_instance_access,
)
from app.atlasclaw.core.model_bindings import ModelBindingError, ProviderAdmission
from app.atlasclaw.core.provider_agent_host import ProviderAgentHost
from app.atlasclaw.core.provider_cache import build_provider_cache
from app.atlasclaw.core.provider_catalog import get_provider_catalog_instances
from app.atlasclaw.core.provider_host_services import (
    ProviderHostServices,
    ProviderUser,
    provider_data_dir,
)
from app.atlasclaw.core.provider_http_runtime import (
    ProviderHttpContext,
    ProviderHttpRuntimeError,
    ProviderVisualRuntime,
)
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase, ProviderSchemaError, ProviderStorageError,
    load_provider_schema, resolve_storage_namespace_aliases,
)
from app.atlasclaw.core.security_guard import ensure_user_work_dir
from app.atlasclaw.db import get_db_manager
from app.atlasclaw.db.models import RoleModel

PROVIDER_CONTEXT_PARAMETER = "provider_context"


def is_extension_default(schema: Any, provider_instance: str) -> bool:
    return (
        bool(getattr(schema, "extension_only", False))
        and not bool(getattr(schema, "requires_config_entry", False))
        and provider_instance == "default"
    )


def provider_allowed_operations(authz: Any, schema: Any, provider_type: str, provider_instance: str) -> tuple[str, ...]:
    declared = tuple(
        str(item.get("id") or "")
        for item in (getattr(schema, "operation_permissions", ()) or ())
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    )
    return effective_provider_operations(authz, provider_type, provider_instance, declared)


async def ensure_provider_enabled(api_context: Any, provider_type: str, provider_instance: str) -> None:
    resolver = getattr(api_context, "model_binding_resolver", None)
    ensure_enabled = getattr(resolver, "ensure_provider_enabled", None)
    if callable(ensure_enabled):
        try:
            await ensure_enabled(provider_type, provider_instance)
        except ModelBindingError as exc:
            raise ProviderHttpRuntimeError("Provider is disabled", status_code=403, code="provider_disabled") from exc


async def build_provider_runtime_context(
    api_context: Any,
    authz: Any,
    *,
    provider_type: str,
    provider_instance: str,
    schema: Any,
    allowed_operations: tuple[str, ...],
    request_cookies: Optional[dict[str, str]] = None,
    path_params: Optional[dict[str, str]] = None,
    role_directory_route: tuple[str, str] = ("", ""),
) -> ProviderHttpContext:
    """Create host services, shared cache and model bridge for one authorized actor."""
    binding_resolver = getattr(api_context, "model_binding_resolver", None)
    catalog = await get_provider_catalog_instances()
    effective_instances = getattr(binding_resolver, "effective_provider_instances", None)
    if callable(effective_instances):
        catalog = await effective_instances(catalog)
    provider_config = catalog.get(provider_type, {}).get(provider_instance)
    if provider_config is None and is_extension_default(schema, provider_instance):
        provider_config = {}
    if not isinstance(provider_config, dict):
        raise ProviderHttpRuntimeError(
            "Provider instance not found", status_code=404, code="provider_instance_not_found"
        )

    runtime_config = {**provider_config, "instance_name": provider_instance}
    user = authz.user
    user_extra = user.extra if isinstance(user.extra, dict) else {}
    user_id = str(user.user_id or "")
    workspace_path = api_context.session_manager_router.for_user(user_id).workspace_path
    provider_user = ProviderUser(
        user_id=user_id or "anonymous",
        storage_user_id=str(getattr(getattr(authz, "db_user", None), "id", "") or ""),
        display_name=str(getattr(user, "display_name", "") or ""),
        tenant_id=str(getattr(user, "tenant_id", "") or "default"),
        is_admin=bool(authz.is_admin),
        roles=tuple(str(role) for role in (getattr(user, "roles", None) or [])),
        effective_role_ids=tuple(authz.effective_role_ids),
        allowed_operations=allowed_operations,
        locale=str(user_extra.get("ui_locale") or user_extra.get("locale") or ""),
    )
    data_dir = provider_data_dir(workspace_path, provider_type, provider_user)
    agent_host = ProviderAgentHost(
        api_context,
        authz=authz,
        provider_type=provider_type,
        user=provider_user,
        data_dir=data_dir,
        provider_config=runtime_config,
        request_cookies=dict(request_cookies or {}),
    )
    route_operation, route_path = role_directory_route
    manager_op = str((getattr(schema, "role_resource_scope", {}) or {}).get("manager_operation") or "").strip()
    role_directory_allowed = bool(
        authz.is_admin
        or has_permission(authz, "roles.view")
        or (manager_op and manager_op in allowed_operations)
        or (route_operation and "/roles" in route_path and route_operation in allowed_operations)
    )

    async def list_active_roles() -> list[dict[str, str]]:
        db_mgr = get_db_manager()
        if db_mgr is None or not db_mgr.is_initialized:
            return []
        async with db_mgr.get_session() as session:
            rows = (await session.execute(
                select(RoleModel).where(RoleModel.is_active.is_(True)).order_by(RoleModel.name)
            )).scalars().all()
            return [{"id": str(r.id), "name": str(r.name), "scope": "workspace"} for r in rows]

    host_services = ProviderHostServices(
        workspace_path=Path(workspace_path).resolve(),
        data_dir=data_dir,
        user=provider_user,
        agent=agent_host,
        config=runtime_config,
        provider_type=provider_type,
        work_dir=Path(ensure_user_work_dir(workspace_path, provider_user.user_id)).resolve(),
        allowed_operations=allowed_operations,
        role_directory_loader=list_active_roles if role_directory_allowed else None,
        cache=build_provider_cache(schema),
    )
    provider_db = None
    registry = getattr(api_context, "service_provider_registry", None)
    provider_templates = getattr(registry, "_templates", {})
    provider_template = provider_templates.get(provider_type)
    if provider_template is not None and (provider_template.path / "dbschema.json").is_file():
        try:
            if not provider_user.storage_user_id:
                raise ProviderHttpRuntimeError("Core database identity is required for provider storage", status_code=403, code="provider_storage_identity_required")
            storage_schema = load_provider_schema(provider_template.path)
            provider_db = ProviderDatabase(
                get_db_manager(), storage_schema, provider_type, provider_instance,
                provider_user.storage_user_id, provider_user.tenant_id,
                provider_user.effective_role_ids, allowed_operations,
                is_admin=provider_user.is_admin,
                namespace_aliases=resolve_storage_namespace_aliases(
                    storage_schema, runtime_config, workspace=workspace_path, provider_type=provider_type,
                ),
            )
            await provider_db.initialize()
        except (ProviderSchemaError, ProviderStorageError) as exc:
            raise ProviderHttpRuntimeError("Provider database schema unavailable", status_code=503, code="provider_storage_unavailable") from exc
    host_services.db = provider_db
    token_policy = getattr(binding_resolver, "token_policy", None) or getattr(
        api_context.agent_runner, "token_policy", None
    )
    pool_tokens = getattr(getattr(token_policy, "token_pool", None), "tokens", None)
    if isinstance(pool_tokens, dict) and not pool_tokens and callable(getattr(token_policy, "refresh_tokens", None)):
        try:
            await token_policy.refresh_tokens()
        except Exception:  # noqa: BLE001 - resolved again on demand during model calls
            pass
    admission = ProviderAdmission(
        provider_type=provider_type,
        instance_name=provider_instance,
        user_id=user_id,
        run_id=uuid.uuid4().hex,
    )
    return ProviderHttpContext(
        provider_type=provider_type,
        provider_instance=provider_instance,
        provider_config=runtime_config,
        path_params=dict(path_params or {}),
        user_id=user_id,
        tenant_id=str(user.tenant_id or ""),
        is_admin=authz.is_admin,
        effective_role_ids=tuple(authz.effective_role_ids),
        allowed_operations=allowed_operations,
        token_id=str(user_extra.get("api_token_id") or ""),
        visual_runtime=ProviderVisualRuntime(
            api_context.agent_runner,
            binding_resolver=binding_resolver,
            authz=authz,
            provider_type=provider_type,
            provider_instance=provider_instance,
            user_id=user_id,
            skill_registry=api_context.skill_registry,
            admission=admission,
        ),
        host=host_services,
    )


def accepts_provider_context(handler: Callable) -> bool:
    """Return whether a provider Skill callable declares ``provider_context``."""
    try:
        param = inspect.signature(handler).parameters.get(PROVIDER_CONTEXT_PARAMETER)
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )


async def build_tool_provider_context(ctx: Any, provider_type: str) -> ProviderHttpContext:
    """Build the provider runtime context for a provider Skill tool call."""
    from app.atlasclaw.api.deps_context import get_api_context
    from app.atlasclaw.api.service_provider_schemas import get_provider_schema_definition

    normalized = str(provider_type or "").strip().lower()
    extra = getattr(getattr(ctx, "deps", None), "extra", None) or {}
    authz = extra.get("_authorization_context")
    if authz is None or getattr(authz, "user", None) is None:
        raise ProviderHttpRuntimeError(
            "An authenticated user is required for this provider tool",
            status_code=401,
            code="provider_authz_required",
        )
    schema = get_provider_schema_definition(normalized)
    if schema is None:
        raise ProviderHttpRuntimeError("Provider is not installed", status_code=404, code="provider_not_found")
    api_context = get_api_context()
    selected = str(extra.get("provider_instance_name") or "").strip()
    if str(extra.get("provider_type") or "").strip().lower() == normalized and selected:
        instance = selected
    elif (
        getattr(schema, "extension_only", False)
        and "default" in api_context.service_provider_registry.list_instances(normalized)
    ):
        instance = "default"
    else:
        raise ProviderHttpRuntimeError(
            "Select a provider instance before running this tool",
            status_code=409,
            code="provider_instance_required",
        )
    await ensure_provider_enabled(api_context, normalized, instance)
    if not is_extension_default(schema, instance) and not has_provider_instance_access(authz, normalized, instance):
        raise ProviderHttpRuntimeError(
            "Provider instance access denied", status_code=403, code="provider_instance_forbidden"
        )
    return await build_provider_runtime_context(
        api_context,
        authz,
        provider_type=normalized,
        provider_instance=instance,
        schema=schema,
        allowed_operations=provider_allowed_operations(authz, schema, normalized, instance),
    )


def wrap_provider_context_handler(handler: Callable, provider_type: str) -> Callable:
    """Inject ``provider_context`` while stripping it from the model-facing signature."""
    signature = inspect.signature(handler)

    async def provider_context_handler(*args: Any, **kwargs: Any) -> Any:
        kwargs.pop(PROVIDER_CONTEXT_PARAMETER, None)
        ctx = args[0] if args else kwargs.get("ctx")
        try:
            context = await build_tool_provider_context(ctx, provider_type)
        except ProviderHttpRuntimeError as exc:
            return {"success": False, "error": {"code": exc.code, "message": exc.detail}}
        result = handler(*args, **kwargs, **{PROVIDER_CONTEXT_PARAMETER: context})
        return await result if inspect.isawaitable(result) else result

    provider_context_handler.__name__ = getattr(handler, "__name__", "provider_tool")
    provider_context_handler.__qualname__ = getattr(handler, "__qualname__", provider_context_handler.__name__)
    provider_context_handler.__doc__ = getattr(handler, "__doc__", None)
    provider_context_handler.__module__ = getattr(handler, "__module__", __name__)
    provider_context_handler.__signature__ = signature.replace(
        parameters=[p for name, p in signature.parameters.items() if name != PROVIDER_CONTEXT_PARAMETER]
    )
    provider_context_handler.__annotations__ = {
        name: value for name, value in getattr(handler, "__annotations__", {}).items()
        if name != PROVIDER_CONTEXT_PARAMETER
    }
    return provider_context_handler
