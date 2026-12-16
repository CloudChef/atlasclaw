# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Provider information and model-discovery routes."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel as PydanticBaseModel

from app.atlasclaw.auth.guards import (
    AuthorizationContext,
    ensure_any_permission,
    filter_provider_instances_for_authz,
    get_authorization_context,
    get_optional_authorization_context,
    has_permission,
)
from app.atlasclaw.api.service_provider_schemas import (
    get_provider_schema_catalog,
    get_provider_schema_definition,
    is_authless_extension_provider,
    _is_blank,
    normalize_provider_auth_type_chain,
    serialize_provider_auth_type,
)
from app.atlasclaw.core.provider_catalog import get_provider_catalog_instances

router = APIRouter(tags=["Provider API"])
logger = logging.getLogger(__name__)

_SENSITIVE_CONFIG_KEY_FRAGMENTS = frozenset(
    (
        "cookie",
        "token",
        "password",
        "secret",
        "apikey",
        "credential",
    )
)


@router.get("/providers")
async def get_providers(
    authz: AuthorizationContext = Depends(get_authorization_context),
):
    """Return available providers and builtin model presets."""
    if isinstance(authz, AuthorizationContext):
        ensure_any_permission(
            authz,
            (
                "model_configs.view",
                "model_configs.create",
                "model_configs.edit",
                "tokens.view",
                "tokens.create",
                "tokens.edit",
            ),
            detail="Missing permission: model_configs.view",
        )
    from app.atlasclaw.models.providers import BUILTIN_PROVIDERS, PROVIDER_MODELS

    result = {}
    for name, preset in BUILTIN_PROVIDERS.items():
        result[name] = {
            "base_url": preset.base_url,
            "api_type": preset.api_type,
            "models": PROVIDER_MODELS.get(name, []),
        }
    return result


_PUBLIC_MODEL_CATALOG_PROVIDERS = frozenset({"opencode", "openrouter"})


class FetchModelsRequest(PydanticBaseModel):
    """Request body for fetching models from a provider."""

    provider: str
    base_url: str = ""
    api_key: str = ""


@router.post("/providers/fetch-models")
async def fetch_provider_models(
    body: FetchModelsRequest,
    authz: AuthorizationContext = Depends(get_authorization_context),
):
    """Fetch provider models from upstream API, fallback to builtin presets on failures."""
    if isinstance(authz, AuthorizationContext):
        ensure_any_permission(
            authz,
            (
                "model_configs.create",
                "model_configs.edit",
                "tokens.create",
                "tokens.edit",
            ),
            detail="Missing permission: model_configs.create or model_configs.edit",
        )
    from app.atlasclaw.models.providers import BUILTIN_PROVIDERS, PROVIDER_MODELS

    preset = BUILTIN_PROVIDERS.get(body.provider)
    if not preset:
        return {"models": PROVIDER_MODELS.get(body.provider, []), "source": "preset"}

    base_url = preset.base_url
    api_key = (body.api_key or "").strip()
    api_type = preset.api_type
    allows_anonymous_catalog = body.provider in _PUBLIC_MODEL_CATALOG_PROVIDERS

    if (not api_key and not allows_anonymous_catalog) or (not base_url and api_type != "google"):
        return {"models": PROVIDER_MODELS.get(body.provider, []), "source": "preset"}

    try:
        headers = {}
        url = ""

        if api_type == "anthropic":
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
            url = f"{base_url.rstrip('/')}/v1/models"
        elif api_type == "google":
            headers = {"x-goog-api-key": api_key}
            url = "https://generativelanguage.googleapis.com/v1beta/models"
        else:
            if api_key:
                headers = {"Authorization": f"Bearer {api_key}"}
            clean_url = base_url.rstrip("/")
            if clean_url.endswith("/v1"):
                url = f"{clean_url}/models"
            else:
                url = f"{clean_url}/v1/models"

        async with httpx.AsyncClient(timeout=15.0, trust_env=True) as client:
            resp = await client.get(url, headers=headers)

        if resp.status_code != 200:
            return {
                "models": PROVIDER_MODELS.get(body.provider, []),
                "source": "preset",
                "error": f"HTTP {resp.status_code}",
            }

        data = resp.json()
        model_ids = []

        if api_type == "google":
            for model in data.get("models", []):
                name = model.get("name", "")
                if name.startswith("models/"):
                    name = name[7:]
                if name:
                    model_ids.append(name)
        else:
            for model in data.get("data", []):
                if str(model.get("type") or "").strip().lower() == "embedding":
                    continue
                model_id = model.get("id", "")
                if model_id:
                    model_ids.append(model_id)

        model_ids.sort()
        return {"models": model_ids, "source": "api"}
    except Exception:
        return {
            "models": PROVIDER_MODELS.get(body.provider, []),
            "source": "preset",
            "error": "upstream_error",
        }


def _visible_config_keys(instance_config: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    for key in instance_config.keys():
        normalized = str(key or "").strip()
        if not normalized:
            continue
        if _is_sensitive_config_key(normalized):
            continue
        if normalized in {"base_url", "auth_type", "usage_hint"}:
            continue
        keys.append(normalized)
    return sorted(keys)


def _get_usage_hint(instance_config: dict[str, Any]) -> str:
    """Return the public usage hint configured for one provider instance."""
    return str(instance_config.get("usage_hint", "") or "").strip()


def _is_sensitive_config_key(key: str) -> bool:
    normalized = str(key or "").strip().lower()
    compact = "".join(char for char in normalized if char.isalnum())
    # Match fragments instead of exact names so variants like accessToken,
    # provider_token, and api-key are redacted consistently.
    return any(
        fragment in normalized or fragment in compact
        for fragment in _SENSITIVE_CONFIG_KEY_FRAGMENTS
    )


def _collect_provider_field_defaults(
    service_providers: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    defaults: dict[str, dict[str, Any]] = {}

    for provider_type, instances in service_providers.items():
        if not isinstance(instances, dict):
            continue

        for instance_config in instances.values():
            if not isinstance(instance_config, dict):
                continue

            base_url = str(instance_config.get("base_url", "") or "").strip()
            if base_url and "base_url" not in defaults.setdefault(provider_type, {}):
                defaults[provider_type]["base_url"] = base_url
            raw_auth_type = instance_config.get("auth_type")
            if raw_auth_type and "auth_type" not in defaults.setdefault(provider_type, {}):
                try:
                    defaults[provider_type]["auth_type"] = serialize_provider_auth_type(
                        normalize_provider_auth_type_chain(
                            raw_auth_type,
                            fallback=_get_schema_default(provider_type, "auth_type"),
                        )
                    )
                except ValueError as exc:
                    logger.error(
                        "Skipping provider definition defaults for %s: %s",
                        provider_type,
                        exc,
                    )

            if (
                "base_url" in defaults.setdefault(provider_type, {})
                and "auth_type" in defaults.setdefault(provider_type, {})
            ):
                break

    return defaults


def _get_schema_default(provider_type: str, field_name: str) -> Any:
    """Return a provider schema default when the configured instance leaves a field blank."""
    definition = get_provider_schema_definition(provider_type)
    if definition is None:
        return ""

    for field in definition.resolve_fields(filter_by_auth_type=False):
        if field.name == field_name and field.default is not None:
            return field.default
    return ""


def _normalize_instance_auth_type(
    provider_type: str,
    instance_name: str,
    instance_config: dict[str, Any],
) -> str | list[str] | None:
    """Return the public auth_type payload or None when the instance is invalid."""
    definition = get_provider_schema_definition(provider_type)
    if is_authless_extension_provider(definition) and _is_blank(instance_config.get("auth_type")):
        return ""
    try:
        # The available-instances API is the first frontend-facing validation
        # boundary; bad auth_type values are logged and excluded from the UI.
        return serialize_provider_auth_type(
            normalize_provider_auth_type_chain(
                instance_config.get("auth_type"),
                fallback=_get_schema_default(provider_type, "auth_type"),
            )
        )
    except ValueError as exc:
        logger.error(
            "Skipping provider instance %s.%s: %s",
            provider_type,
            instance_name,
            exc,
        )
        return None


def _include_registered_extension_runtime_defaults(
    service_providers: dict[str, Any],
) -> None:
    """Add implicit defaults only for extension-only providers with registered HTTP routes."""
    try:
        from app.atlasclaw.api.deps_context import get_api_context

        registry = getattr(get_api_context(), "service_provider_registry", None)
    except Exception:
        return
    definitions_getter = getattr(registry, "get_all_provider_schema_definitions", None)
    routes_getter = getattr(registry, "get_provider_http_routes", None)
    if not callable(definitions_getter) or not callable(routes_getter):
        return
    definitions = definitions_getter()
    if not isinstance(definitions, dict):
        return
    for provider_type, definition in definitions.items():
        if not bool(getattr(definition, "extension_only", False)) or bool(getattr(definition, "requires_config_entry", False)):
            continue
        try:
            routes = routes_getter(provider_type)
        except Exception:
            continue
        if not routes:
            continue
        provider_instances = service_providers.setdefault(str(provider_type), {})
        if isinstance(provider_instances, dict):
            provider_instances.setdefault("default", {})


def _has_provider_catalog_governance(authz: AuthorizationContext) -> bool:
    """Return whether the caller may see denied instances for governance UI."""
    return (
        has_permission(authz, "roles.manage_permissions")
        or has_permission(authz, "providers.manage_permissions")
    )


def _get_provider_display_name(provider_type: str) -> str:
    """Prefer runtime provider metadata, then schema metadata, then raw type."""
    normalized_provider_type = str(provider_type or "").strip()
    if not normalized_provider_type:
        return ""

    try:
        from app.atlasclaw.api.deps_context import get_api_context

        registry = getattr(get_api_context(), "service_provider_registry", None)
        context_getter = getattr(registry, "get_provider_context", None)
        if callable(context_getter):
            provider_context = context_getter(normalized_provider_type)
            display_name = str(getattr(provider_context, "display_name", "") or "").strip()
            if display_name:
                return display_name
    except Exception:
        pass

    definition = get_provider_schema_definition(normalized_provider_type)
    schema_display_name = str(getattr(definition, "display_name", "") or "").strip()
    if schema_display_name:
        return schema_display_name

    return normalized_provider_type


def _get_registered_runtime_capabilities(provider_type: str) -> set[str]:
    """Return callable HTTP capabilities, failing closed without a runtime registry."""
    try:
        from app.atlasclaw.api.deps_context import get_api_context

        registry = getattr(get_api_context(), "service_provider_registry", None)
    except Exception:
        return set()
    getter = getattr(registry, "get_provider_http_capabilities", None)
    if not callable(getter):
        return set()
    try:
        return {str(item).strip().lower() for item in getter(provider_type)}
    except Exception:
        logger.exception(
            "Failed to inspect registered provider HTTP capabilities: provider=%s",
            provider_type,
        )
        return set()


@router.get("/service-providers/available-instances")
async def get_available_instances(
    request: Request,
    include_all: bool = Query(False, description="Return the full catalog for permission governance"),
    provider_type: str | None = Query(None, description="Filter by provider type"),
    capability: str | None = Query(None, description="Filter by runtime capability"),
    tenant_id: str | None = Query(None, description="Tenant context for administrator discovery"),
) -> dict[str, Any]:
    """Return configured service provider instances.

    The response is intentionally safe for frontend display: it exposes provider
    identity, instance names, base URL, configured auth type when present, and
    non-sensitive config keys only.
    """
    service_providers = await get_provider_catalog_instances()
    _include_registered_extension_runtime_defaults(service_providers)
    authz = await get_optional_authorization_context(request)
    # Role Management needs the full catalog to edit rules for denied
    # instances; ordinary callers receive the role-filtered catalog.
    if include_all:
        if authz is None or not _has_provider_catalog_governance(authz):
            raise HTTPException(
                status_code=403,
                detail="Missing permission to access full provider catalog",
            )
    elif authz is not None:
        requested_tenant_id = str(tenant_id or "").strip()
        if (
            requested_tenant_id
            and requested_tenant_id != str(authz.user.tenant_id or "").strip()
            and not authz.is_admin
        ):
            raise HTTPException(status_code=403, detail="Tenant discovery access denied")
        service_providers = filter_provider_instances_for_authz(
            authz,
            service_providers,
            tenant_id=requested_tenant_id or None,
        )

    requested_provider_type = str(provider_type or "").strip().lower()
    requested_capability = str(capability or "").strip().lower()
    providers: list[dict[str, Any]] = []

    for catalog_provider_type, instances in service_providers.items():
        if not isinstance(instances, dict):
            continue
        normalized_provider_type = str(catalog_provider_type or "").strip().lower()
        if requested_provider_type and normalized_provider_type != requested_provider_type:
            continue
        definition = get_provider_schema_definition(normalized_provider_type)
        runtime_capabilities = set(getattr(definition, "runtime_capabilities", ()) or ())
        if requested_capability and requested_capability not in runtime_capabilities:
            continue
        registered_capabilities = _get_registered_runtime_capabilities(
            normalized_provider_type
        )
        if (
            requested_capability
            and requested_capability not in registered_capabilities
        ):
            continue

        for instance_name, instance_config in instances.items():
            if not isinstance(instance_config, dict):
                continue
            auth_type = _normalize_instance_auth_type(
                str(catalog_provider_type),
                str(instance_name),
                instance_config,
            )
            if auth_type is None:
                continue

            providers.append(
                {
                    "provider_type": catalog_provider_type,
                    "display_name": _get_provider_display_name(str(catalog_provider_type)),
                    "instance_name": instance_name,
                    "base_url": str(instance_config.get("base_url", "") or "").strip()
                    or _get_schema_default(catalog_provider_type, "base_url"),
                    "auth_type": auth_type,
                    "usage_hint": _get_usage_hint(instance_config),
                    "config_keys": _visible_config_keys(instance_config),
                    **(
                        {
                            "operation_permissions": [
                                dict(item)
                                for item in (getattr(definition, "operation_permissions", ()) or ())
                            ]
                        }
                        if getattr(definition, "operation_permissions", ())
                        else {}
                    ),
                    **(
                        {"role_resource_scope": dict(definition.role_resource_scope)}
                        if getattr(definition, "role_resource_scope", {})
                        else {}
                    ),
                }
            )

    providers.sort(
        key=lambda item: (
            str(item.get("provider_type") or ""),
            str(item.get("instance_name") or ""),
        )
    )
    return {
        "count": len(providers),
        "providers": providers,
    }


@router.get("/service-providers/definitions")
async def get_service_provider_definitions() -> dict[str, Any]:
    """Return backend-managed provider definitions and form schemas."""
    service_providers = await get_provider_catalog_instances()
    providers = get_provider_schema_catalog(
        field_defaults=_collect_provider_field_defaults(service_providers)
    )
    return {
        "count": len(providers),
        "providers": providers,
    }
