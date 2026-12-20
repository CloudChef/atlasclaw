# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Generic authenticated dispatcher for provider-declared HTTP APIs."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
import logging
import tempfile
from typing import Any

import anyio
import asyncio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse

from app.atlasclaw.api.deps_context import get_api_context
from app.atlasclaw.api.provider_runtime_context import (
    build_provider_runtime_context,
    ensure_provider_enabled,
    is_extension_default,
    provider_allowed_operations,
)
from app.atlasclaw.auth.guards import (
    AuthorizationContext,
    effective_provider_operations,
    ensure_provider_instance_access,
    get_authorization_context,
)
from app.atlasclaw.core.provider_http_runtime import (
    ProviderHttpRuntimeError,
    invoke_provider_http_handler,
)

from app.atlasclaw.core.provider_catalog import get_provider_catalog_instances
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase, ProviderSchemaError, ProviderStorageError,
    load_provider_schema, resolve_storage_namespace_aliases, verify_http_capability,
)
from app.atlasclaw.db import get_db_manager

router = APIRouter(tags=["Provider Runtime API"])
logger = logging.getLogger(__name__)
_MAX_PROVIDER_HTTP_BODY_BYTES = 256 * 1024 * 1024
_BODY_MEMORY_SPOOL_BYTES = 1024 * 1024
_BODY_REPLAY_CHUNK_BYTES = 1024 * 1024


def _ensure_provider_operation_access(required_operation: str, allowed_operations: tuple[str, ...]) -> None:
    """Enforce a route's optional provider operation after instance authorization."""
    if required_operation and required_operation not in allowed_operations:
        raise HTTPException(status_code=403, detail="Provider operation is not authorized")


def _validate_content_length(request: Request, *, max_body_bytes: int) -> None:
    """Reject an invalid or over-limit declared request length before dispatch."""
    raw_length = request.headers.get("content-length")
    if not raw_length:
        return
    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid Content-Length header") from exc
    if content_length < 0:
        raise HTTPException(status_code=422, detail="Invalid Content-Length header")
    if content_length > max_body_bytes:
        raise HTTPException(status_code=413, detail="Provider request body exceeds Core limit")


@asynccontextmanager
async def _body_limited_request(
    request: Request,
    *,
    max_body_bytes: int = _MAX_PROVIDER_HTTP_BODY_BYTES,
) -> AsyncIterator[Request]:
    """Buffer the complete bounded body before a provider handler can run.

    ``Content-Length`` is only an early rejection hint. Reading the complete ASGI
    stream into a disk-backed spool prevents handlers that ignore or partially read
    their request body from bypassing the ceiling before producing side effects.
    """
    _validate_content_length(request, max_body_bytes=max_body_bytes)
    upstream_receive = request.receive
    spool = tempfile.SpooledTemporaryFile(
        max_size=min(max_body_bytes, _BODY_MEMORY_SPOOL_BYTES),
        mode="w+b",
    )
    body_bytes = 0
    try:
        async for chunk in request.stream():
            body_bytes += len(chunk)
            if body_bytes > max_body_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="Provider request body exceeds Core limit",
                )
            spool.write(chunk)
        spool.seek(0)
        replay_complete = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal replay_complete
            if replay_complete:
                return await upstream_receive()
            # Starlette probes disconnect state inside an already-cancelled AnyIO
            # scope. Yield before reading so that probe cannot consume replay data.
            await anyio.lowlevel.checkpoint()
            chunk = spool.read(_BODY_REPLAY_CHUNK_BYTES)
            more_body = spool.tell() < body_bytes
            replay_complete = not more_body
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": more_body,
            }

        yield Request(request.scope, receive=replay_receive)
    finally:
        spool.close()


def _runtime_error_response(exc: Exception, *, provider_ref: str, route_path: str) -> HTTPException:
    """Map a provider's structured failure to the stable Core HTTP error envelope."""
    status_code = int(getattr(exc, "status_code", 500))
    code = str(getattr(exc, "code", "provider_http_runtime_failed"))
    detail = str(getattr(exc, "detail", "Provider HTTP operation failed"))
    if status_code >= 500:
        logger.exception(
            "Provider HTTP operation failed: provider=%s route=%s code=%s",
            provider_ref,
            route_path,
            code,
        )
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": detail},
    )


def _build_provider_http_response(
    result: Any,
    *,
    status_code: int,
    response_mode: str = "json",
) -> Response:
    """Materialize a provider handler result as JSON or a binary response."""
    if isinstance(result, (StreamingResponse, Iterator, AsyncIterator)):
        raise ProviderHttpRuntimeError(
            "Provider streaming responses are not supported",
            code="provider_http_response_type_invalid",
        )
    if isinstance(result, Response):
        if response_mode != "binary":
            raise ProviderHttpRuntimeError(
                "Provider JSON routes must return a JSON-serializable value",
                code="provider_http_response_type_invalid",
            )
        result.headers.setdefault("X-Content-Type-Options", "nosniff")
        media_type = str(getattr(result, "media_type", "") or "").lower()
        if media_type.startswith("text/html"):
            result.headers.setdefault(
                "Content-Security-Policy",
                "sandbox; default-src 'none'; img-src data: blob:; "
                "style-src 'unsafe-inline'; font-src data:",
            )
        return result
    if response_mode == "binary":
        raise ProviderHttpRuntimeError(
            "Provider binary routes must return a Response",
            code="provider_http_response_type_invalid",
        )
    try:
        content = jsonable_encoder(result)
        return JSONResponse(status_code=status_code, content=content)
    except Exception as exc:
        raise ProviderHttpRuntimeError(
            "Provider HTTP handler returned a non-JSON value",
            code="provider_http_response_type_invalid",
        ) from exc


@router.api_route(
    "/providers/{provider_type}/{provider_instance}/{runtime_path:path}",
    methods=["DELETE", "GET", "PATCH", "POST", "PUT"],
)
async def dispatch_provider_http_request(
    provider_type: str,
    provider_instance: str,
    runtime_path: str,
    request: Request,
    authz: AuthorizationContext = Depends(get_authorization_context),
) -> Response:
    """Dispatch one authorized request to a route declared by the provider package."""
    normalized_type = str(provider_type or "").strip().lower()
    normalized_instance = str(provider_instance or "").strip()
    normalized_path = str(runtime_path or "").strip("/")
    if not normalized_type or not normalized_instance or not normalized_path:
        raise HTTPException(status_code=404, detail="Provider API route not found")

    api_context = get_api_context()
    try:
        await ensure_provider_enabled(api_context, normalized_type, normalized_instance)
    except ProviderHttpRuntimeError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    if normalized_path.startswith("storage/"):
        binding_resolver = getattr(api_context, "model_binding_resolver", None)
        ensure_provider_instance_access(authz, normalized_type, normalized_instance)
        catalog = await get_provider_catalog_instances()
        effective_instances = getattr(binding_resolver, "effective_provider_instances", None)
        if callable(effective_instances):
            catalog = await effective_instances(catalog)
        if normalized_instance not in catalog.get(normalized_type, {}):
            raise HTTPException(status_code=404, detail="Provider instance not found")
        runtime_config = dict(catalog[normalized_type][normalized_instance])
        resource = normalized_path.removeprefix("storage/").strip("/")
        if not resource or "/" in resource:
            raise HTTPException(status_code=404, detail="Provider storage resource not found")
        registry = getattr(api_context, "service_provider_registry", None)
        template = getattr(registry, "_templates", {}).get(normalized_type)
        if template is None or not (template.path / "dbschema.json").is_file():
            raise HTTPException(status_code=404, detail="Provider storage is unavailable")
        if not str(getattr(authz.db_user, "id", "") or ""):
            raise HTTPException(status_code=403, detail="Core database identity is required")
        try:
            storage_schema = load_provider_schema(template.path)
            action = {"GET": "read", "POST": "create", "PATCH": "update", "DELETE": "delete"}.get(request.method)
            token = request.headers.get("X-AtlasClaw-Storage-Capability", "")
            if not action or not verify_http_capability(
                token, user_id=str(authz.db_user.id), provider_type=normalized_type,
                instance=normalized_instance, resource=resource, action=action,
            ):
                raise HTTPException(status_code=403, detail="Provider storage capability is required")
            declared_operations = [
                str(operation)
                for policy in storage_schema.resources.values()
                for operation in policy.operations.values()
                if operation and operation != "@provider_user"
            ]
            for policy in storage_schema.resources.values():
                declared_operations.extend(
                    operation for operation in (
                        policy.manager_operation,
                        *(policy.manager_operations or ()),
                        *(policy.read_manager_operations or ()),
                        *(policy.management_operations or ()),
                        (policy.shared_acl or {}).get("manager_operation"),
                    )
                    if operation and operation != "@provider_user"
                )
            storage_operations = effective_provider_operations(
                authz, normalized_type, normalized_instance, declared_operations
            )
            db = ProviderDatabase(
                get_db_manager(), storage_schema, normalized_type,
                normalized_instance, str(authz.db_user.id), str(authz.user.tenant_id or "default"),
                tuple(authz.effective_role_ids), storage_operations,
                is_admin=authz.is_admin,
                namespace_aliases=resolve_storage_namespace_aliases(
                    storage_schema, runtime_config,
                    workspace=api_context.session_manager_router.for_user(str(authz.user.user_id or "")).workspace_path,
                    provider_type=normalized_type,
                ),
            )
            await db.initialize(verify_only=True)
            payload = await request.json() if request.method in {"POST", "PUT", "PATCH"} else {}
            if request.method == "GET":
                import json
                payload = {
                    "filters": json.loads(request.query_params.get("filters", "{}")),
                    "page": request.query_params.get("page", 1),
                    "page_size": request.query_params.get("page_size", 20),
                }
            if request.method == "DELETE":
                import json
                payload = {"key": json.loads(request.query_params.get("key", "null"))}
            if not isinstance(payload, dict):
                raise HTTPException(status_code=422, detail="Storage request body must be an object")
            if request.method == "GET":
                result = await db.query(resource, payload.get("filters"), payload.get("order_by", ()),
                                        int(payload.get("page", 1)), int(payload.get("page_size", 20)))
            elif request.method == "POST":
                result = await db.create(resource, payload.get("values", {}))
            elif request.method == "PATCH":
                result = await db.update(resource, payload.get("key"), payload.get("values", {}))
            elif request.method == "DELETE":
                result = await db.delete(resource, payload.get("key"))
            else:
                raise HTTPException(status_code=405, detail="Unsupported storage method")
            return JSONResponse(jsonable_encoder(result))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Provider storage operation is not authorized") from exc
        except (ProviderSchemaError, ProviderStorageError) as exc:
            raise HTTPException(status_code=503, detail="Provider storage is unavailable") from exc
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=422, detail="Invalid provider storage request") from exc
    registry = getattr(api_context, "service_provider_registry", None)
    matcher = getattr(registry, "match_provider_http_route", None)
    if not callable(matcher):
        raise HTTPException(status_code=503, detail="Provider HTTP registry is unavailable")
    route, path_params = matcher(normalized_type, request.method, normalized_path)
    if route is None:
        raise HTTPException(status_code=404, detail="Provider API route not found")

    schema = registry.get_provider_schema_definition(normalized_type)
    if not is_extension_default(schema, normalized_instance):
        ensure_provider_instance_access(authz, normalized_type, normalized_instance)
    allowed_operations = provider_allowed_operations(authz, schema, normalized_type, normalized_instance)
    _ensure_provider_operation_access(route.required_operation, allowed_operations)
    if route.access == "admin" and not authz.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")

    try:
        provider_context = await build_provider_runtime_context(
            api_context,
            authz,
            provider_type=normalized_type,
            provider_instance=normalized_instance,
            schema=schema,
            allowed_operations=allowed_operations,
            request_cookies=dict(request.cookies),
            path_params=path_params,
            role_directory_route=(route.required_operation, route.path),
        )
    except ProviderHttpRuntimeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    provider_ref = f"{normalized_type}.{normalized_instance}"
    try:
        async with _body_limited_request(request, max_body_bytes=route.max_body_bytes) as provider_request:
            try:
                result: Any = await asyncio.wait_for(
                    invoke_provider_http_handler(route, provider_request, provider_context),
                    timeout=float(route.timeout_seconds or 30.0),
                )
            except asyncio.TimeoutError as exc:
                raise HTTPException(
                    status_code=504,
                    detail={"code": "provider_route_timeout", "message": "Provider route timed out"},
                ) from exc
            response = _build_provider_http_response(
                result,
                status_code=route.success_status,
                response_mode=route.response,
            )
    except ClientDisconnect:
        logger.info(
            "Client disconnected during provider HTTP request: provider=%s method=%s route=%s",
            provider_ref,
            request.method,
            route.path,
        )
        return Response(status_code=499)
    except HTTPException:
        raise
    except Exception as exc:
        raise _runtime_error_response(
            exc,
            provider_ref=provider_ref,
            route_path=normalized_path,
        ) from exc

    logger.info(
        "Provider HTTP operation completed: provider=%s method=%s route=%s actor=%s token=%s",
        provider_ref,
        request.method,
        route.path,
        provider_context.user_id,
        provider_context.token_id,
    )
    return response
