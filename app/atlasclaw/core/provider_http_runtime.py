# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Provider-declared HTTP route manifests and dynamic runtime invocation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import importlib.util
import inspect
import json
import logging
from pathlib import Path, PurePosixPath
import re
import sys
from types import ModuleType
from typing import Any, AsyncIterable, Awaitable, Callable, Mapping, Optional

from pydantic_ai import Agent, BinaryContent, capture_run_messages
import pydantic_ai.exceptions as pydantic_ai_exceptions


RUNTIME_API_FILENAME = "runtime-api.json"
logger = logging.getLogger(__name__)
_ALLOWED_METHODS = frozenset({"DELETE", "GET", "PATCH", "POST", "PUT"})
_ALLOWED_ACCESS_POLICIES = frozenset({"admin", "provider_user", "user"})
_PATH_PARAMETER = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_STATIC_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")
_PYTHON_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RUNTIME_CACHE: dict[Path, tuple[int, ModuleType]] = {}
_VISUAL_IDENTITY_VERSION = "provider-visual-v1"
_StreamProgress = Callable[[str], None] | Callable[[], None]


class ProviderVisualResult(str):
    """String-compatible visual output carrying the identity of its actual model call."""

    def __new__(cls, value: str, cache_identity: str = "") -> ProviderVisualResult:
        instance = super().__new__(cls, value)
        instance.cache_identity = cache_identity
        return instance


class ProviderHttpRuntimeError(RuntimeError):
    """Represent a provider-runtime failure safe for Core's HTTP error mapper.

    Instances carry a bounded public detail, HTTP status, and stable error code;
    provider exceptions that do not implement this contract remain generic 500s.
    """

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 500,
        code: str = "provider_http_runtime_failed",
        cause_category: str = "provider_error",
        finish_reason: str | None = None,
        response_metadata: Optional[dict[str, Any]] = None,
        exception_chain: Optional[list[str]] = None,
    ) -> None:
        """Create an error whose status, code, and detail can be mapped by the API layer."""
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.cause_category = cause_category
        self.finish_reason = finish_reason
        self.response_metadata = dict(response_metadata or {})
        self.exception_chain = list(exception_chain or [])

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Return bounded structured diagnostics without exception or response bodies."""
        chain = self.exception_chain or (
            _safe_exception_chain(self.__cause__) if self.__cause__ is not None else []
        )
        return {
            "code": self.code,
            "status": self.status_code,
            "cause_category": self.cause_category,
            "finish_reason": self.finish_reason,
            "exception_chain": list(chain),
            "response_metadata": dict(self.response_metadata),
        }


@dataclass(frozen=True)
class ProviderHttpRouteDefinition:
    """Describe one immutable provider-owned route from ``runtime-api.json``.

    Registry construction validates every field before this descriptor becomes
    discoverable. ``match`` performs only deterministic method/path matching and
    never imports code or consults mutable instance configuration.
    """

    provider_type: str
    method: str
    path: str
    module_path: Path
    handler: str
    capability: str
    access: str
    success_status: int = 200
    route_id: str = ""
    response: str = "json"
    timeout_seconds: float = 0.0
    max_body_bytes: int = 0
    required_operation: str = ""
    _segments: tuple[str, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Normalize the route once so request matching does not reparse its manifest."""
        object.__setattr__(self, "provider_type", self.provider_type.strip().lower())
        object.__setattr__(self, "method", self.method.strip().upper())
        object.__setattr__(self, "path", self.path.strip())
        object.__setattr__(self, "handler", self.handler.strip())
        object.__setattr__(self, "capability", self.capability.strip().lower())
        object.__setattr__(self, "access", self.access.strip().lower())
        object.__setattr__(self, "route_id", str(self.route_id or "").strip())
        object.__setattr__(self, "response", str(self.response or "json").strip().lower())
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds or 0.0))
        object.__setattr__(self, "max_body_bytes", int(self.max_body_bytes or 0))
        object.__setattr__(self, "required_operation", str(self.required_operation or "").strip())
        object.__setattr__(self, "_segments", tuple(self.path.split("/")))

    @property
    def static_segment_count(self) -> int:
        """Return the literal-segment count used for deterministic route precedence.

        Routes with more static segments sort before equally long parameterized routes.
        """
        return sum(1 for segment in self._segments if _PATH_PARAMETER.fullmatch(segment) is None)

    def match(self, method: str, runtime_path: str) -> Optional[dict[str, str]]:
        """Match an incoming method and normalized relative provider path.

        Args:
            method: Incoming HTTP method; comparison is case-insensitive.
            runtime_path: Dispatcher path below the provider instance prefix.

        Returns:
            Captured path parameters for a complete match, or ``None`` when the
            method, segment count, or any literal segment differs.
        """
        if self.method != str(method or "").strip().upper():
            return None
        normalized_path = runtime_path.strip("/")
        if not normalized_path or "//" in normalized_path:
            return None
        incoming = tuple(normalized_path.split("/"))
        if len(incoming) != len(self._segments):
            return None
        parameters: dict[str, str] = {}
        for declared, actual in zip(self._segments, incoming):
            parameter_match = _PATH_PARAMETER.fullmatch(declared)
            if parameter_match is not None:
                parameters[parameter_match.group(1)] = actual
            elif declared != actual:
                return None
        return parameters


@dataclass(frozen=True)
class ProviderHttpManifest:
    """Contain all validated HTTP routes published by one provider package.

    The registry installs this immutable value only after every route module and
    handler contract succeeds, so capability discovery can fail closed per package.
    """

    provider_type: str
    routes: tuple[ProviderHttpRouteDefinition, ...]
    timeout_seconds: float = 30.0
    max_body_bytes: int = 32 * 1024 * 1024


class ProviderVisualRuntime:
    """Expose the active Agent model through narrow text and visual contracts.

    Providers supply prompts and binary semantics. Core retains model ownership,
    enforces the timeout, and maps model/transport failures without exposing the
    broader ``AgentRunner`` or request dependency graph.
    """

    def __init__(
        self,
        agent_runner: Any,
        *,
        binding_resolver: Any = None,
        authz: Any = None,
        provider_type: str = "",
        provider_instance: str = "",
        user_id: str = "",
        skill_registry: Any = None,
        admission: Any = None,
    ) -> None:
        """Capture compatibility defaults and trusted identity for dynamic routing."""
        self._agent_runner = agent_runner
        self._binding_resolver = binding_resolver
        self._authz = authz
        self._provider_type = str(provider_type or "").strip().lower()
        self._provider_instance = str(provider_instance or "").strip()
        self._user_id = str(user_id or "").strip()
        self._skill_registry = skill_registry
        self._admission = admission
        agent = getattr(agent_runner, "agent", None)
        self._model = getattr(agent, "model", None)
        self._model_settings = getattr(agent, "model_settings", None)
        self._token_policy = (
            getattr(binding_resolver, "token_policy", None)
            or getattr(agent_runner, "token_policy", None)
        )
        self._explicit_model_name = str(getattr(self._model, "model_name", "") or "").strip()
        self._visual_identity_inflight: dict[tuple[str, str], asyncio.Task[str]] = {}

    @property
    def model_name(self) -> str:
        """Return the configured seed or active runtime pool model name."""
        if self._explicit_model_name:
            return self._explicit_model_name
        pool_tokens = getattr(getattr(self._token_policy, "token_pool", None), "tokens", None)
        if isinstance(pool_tokens, dict) and pool_tokens:
            primary_id = getattr(self._token_policy, "primary_token_id", None)
            primary_tok = pool_tokens.get(primary_id) if primary_id else None
            if primary_tok is None:
                primary_tok = next(iter(pool_tokens.values()), None)
            return str(getattr(primary_tok, "model", "") or "").strip()
        return ""

    @model_name.setter
    def model_name(self, value: str) -> None:
        self._explicit_model_name = str(value or "").strip()

    @property
    def available(self) -> bool:
        """Return whether a configured Agent model can receive visual operations.

        This indicates model presence only; provider-specific format capability is
        still validated by the provider converter.
        """
        if self._model is not None:
            return True
        if self._binding_resolver is None:
            return False
        pool_tokens = getattr(getattr(self._token_policy, "token_pool", None), "tokens", None)
        if isinstance(pool_tokens, dict):
            return bool(pool_tokens)
        return True

    async def visual_cache_identity(
        self,
        *,
        skill_id: str = "",
        reasoning_effort: str | None = None,
    ) -> str:
        """Resolve the currently authorized visual model identity without making a request.

        Coalesces simultaneous in-flight lookups for the same ``(skill_id, reasoning_effort)``
        while leaving sequential calls fresh so credential rotation, settings edits, and
        authorization revocations take effect immediately. Does not acquire an invocation
        concurrency slot.
        """
        cache_key = (
            str(skill_id or "").strip().lower(),
            str(reasoning_effort or "").strip().lower(),
        )
        task = self._visual_identity_inflight.get(cache_key)
        if task is None or task.done():
            current_task: asyncio.Task[str] | None = None

            async def _resolve() -> str:
                try:
                    return await self._compute_visual_cache_identity(
                        skill_id=skill_id,
                        reasoning_effort=reasoning_effort,
                    )
                finally:
                    if current_task is not None and self._visual_identity_inflight.get(cache_key) is current_task:
                        self._visual_identity_inflight.pop(cache_key, None)

            current_task = asyncio.create_task(_resolve())
            current_task.add_done_callback(
                lambda done: done.exception() if not done.cancelled() else None
            )
            self._visual_identity_inflight[cache_key] = current_task
            task = current_task
        return await asyncio.shield(task)

    async def _compute_visual_cache_identity(
        self,
        *,
        skill_id: str = "",
        reasoning_effort: str | None = None,
    ) -> str:
        """Compute the opaque cache digest without taking an invocation concurrency slot."""
        model, settings, _semaphore, token, _usage_deps = await self._acquire_model(
            skill_id=skill_id,
            required_capabilities={"vision": True},
            acquire_slot=False,
        )
        if model is None or token is None:
            return ""
        fingerprint = str(getattr(token, "credential_fingerprint", "") or "")
        actor_id = str(
            getattr(getattr(_usage_deps, "user_info", None), "user_id", "") or self._user_id
        )
        if not fingerprint or not actor_id or not self._provider_type or not self._provider_instance:
            return ""
        vendor = str(getattr(token, "provider", "") or getattr(model, "system", "") or "").strip().lower()
        base_url = str(getattr(token, "base_url", "") or "").strip()
        effective_settings = _apply_reasoning_effort(
            _effective_visual_settings(settings),
            vendor=vendor,
            base_url=base_url,
            reasoning_effort=reasoning_effort,
        )
        return _visual_cache_digest(
            actor_id=actor_id,
            provider_type=self._provider_type,
            provider_instance=self._provider_instance,
            skill_id=str(skill_id or "").strip().lower(),
            credential_fingerprint=fingerprint,
            model_name=str(getattr(token, "model", "") or self.model_name),
            capabilities=getattr(token, "capabilities", {}),
            model_settings=effective_settings,
        )

    async def _resolve_binding(
        self,
        *,
        skill_id: str,
        required_capabilities: dict[str, Any],
    ) -> tuple[Any, str]:
        """Validate actor/skill context and resolve the committed binding selection."""
        from fastapi import HTTPException

        from app.atlasclaw.core.model_bindings import BindingTarget, ModelBindingError

        authz = await self._refresh_current_authorization_context()
        if authz is None:
            raise ProviderHttpRuntimeError(
                "Authenticated Provider context is required for model routing",
                status_code=403,
                code="provider_model_authz_required",
            )
        canonical_skill = self._canonical_provider_skill(skill_id, authz=authz) if skill_id else ""
        authz_user_id = str(getattr(getattr(authz, "user", None), "user_id", "") or "")
        if self._user_id and authz_user_id != self._user_id:
            raise ProviderHttpRuntimeError(
                "Provider model user context is invalid",
                status_code=403,
                code="provider_model_authz_mismatch",
            )
        target = (
            BindingTarget(
                kind="provider_skill",
                provider_type=self._provider_type,
                instance_name=self._provider_instance,
                skill_id=canonical_skill,
            )
            if canonical_skill
            else BindingTarget(
                kind="provider",
                provider_type=self._provider_type,
                instance_name=self._provider_instance,
            )
        )
        try:
            selection = await self._binding_resolver.resolve(
                target,
                authz=authz,
                required_capabilities=required_capabilities,
                admission=self._admission,
            )
        except HTTPException as exc:
            if exc.status_code in {401, 403}:
                raise ProviderHttpRuntimeError(
                    "Provider Skill permission denied",
                    status_code=exc.status_code,
                    code="provider_skill_permission_denied",
                ) from exc
            raise ProviderHttpRuntimeError(
                "Provider authorization could not be refreshed",
                status_code=503,
                code="provider_model_authz_unavailable",
            ) from exc
        except ModelBindingError as exc:
            message = str(exc) or "A configured Provider model is required for this operation"
            lowered = message.lower()
            if "not registered or is disabled" in lowered:
                raise ProviderHttpRuntimeError(
                    message,
                    status_code=403,
                    code="provider_disabled",
                ) from exc
            if "admission" in lowered:
                raise ProviderHttpRuntimeError(
                    message,
                    status_code=403,
                    code="provider_model_authz_mismatch",
                ) from exc
            if lowered.startswith("unknown ") or "does not belong" in lowered:
                raise ProviderHttpRuntimeError(
                    message,
                    status_code=404,
                    code="provider_skill_unavailable",
                ) from exc
            raise ProviderHttpRuntimeError(
                message,
                status_code=503,
                code="provider_model_unavailable",
            ) from exc
        return selection, authz_user_id

    async def check_model_binding(
        self,
        *,
        skill_id: str = "",
        required_capabilities: dict[str, Any] | None = None,
    ) -> bool:
        """Verify an authorized matching model exists without instantiating an Agent."""
        if self._binding_resolver is None:
            return self._model is not None
        selection, _authz_user_id = await self._resolve_binding(
            skill_id=skill_id,
            required_capabilities=dict(required_capabilities or {}),
        )
        if getattr(selection, "token", None) is None:
            raise ProviderHttpRuntimeError(
                "A configured Provider model is required for this operation",
                status_code=503,
                code="provider_model_unavailable",
            )
        return True

    async def _refresh_current_authorization_context(self) -> Any:
        """Reload committed grants before each bridge call when a DB is available."""
        authz = self._authz
        user = getattr(authz, "user", None) if authz is not None else None
        if user is None:
            return authz
        from fastapi import HTTPException

        from app.atlasclaw.auth.guards import resolve_authorization_context
        from app.atlasclaw.db import get_db_manager

        try:
            manager = get_db_manager()
            if not manager.is_initialized:
                return authz
            async with manager.get_session() as session:
                return await resolve_authorization_context(session, user)
        except HTTPException as exc:
            if exc.status_code in {401, 403}:
                raise ProviderHttpRuntimeError(
                    "Provider authorization is no longer valid",
                    status_code=exc.status_code,
                    code="provider_model_authz_denied",
                ) from exc
            raise ProviderHttpRuntimeError(
                "Provider authorization could not be refreshed",
                status_code=503,
                code="provider_model_authz_unavailable",
            ) from exc
        except Exception as exc:
            raise ProviderHttpRuntimeError(
                "Provider authorization could not be refreshed",
                status_code=503,
                code="provider_model_authz_unavailable",
            ) from exc

    def _canonical_provider_skill(self, skill_id: str, *, authz: Any) -> str:
        """Validate a bridge Skill ID against the trusted Provider registry."""
        requested = str(skill_id or "").strip()
        if not requested:
            return ""
        if self._skill_registry is None or not self._provider_type:
            raise ProviderHttpRuntimeError(
                "Provider Skill identity is unavailable",
                status_code=503,
                code="provider_skill_context_unavailable",
            )
        from app.atlasclaw.auth.guards import has_provider_instance_access
        from app.atlasclaw.skills.permission_service import skill_permission_service

        if authz is None or not has_provider_instance_access(
            authz, self._provider_type, self._provider_instance
        ):
            raise ProviderHttpRuntimeError(
                "Provider Skill permission denied",
                status_code=403,
                code="provider_skill_permission_denied",
            )
        canonical = ""
        for entry in self._skill_registry.md_snapshot():
            if not isinstance(entry, dict):
                continue
            qualified = str(entry.get("qualified_name") or "").strip()
            if qualified.lower() != requested.lower():
                continue
            if skill_permission_service.provider_type_from_md_skill_snapshot(entry) != self._provider_type:
                continue
            canonical = qualified
            break
        if not canonical:
            raise ProviderHttpRuntimeError(
                f"Provider Skill is unavailable: {requested}",
                status_code=404,
                code="provider_skill_unavailable",
            )
        return canonical

    async def _acquire_model(
        self,
        *,
        skill_id: str,
        required_capabilities: dict[str, Any],
        acquire_slot: bool = True,
    ) -> tuple[Any, Any, Any, Any, Any]:
        """Resolve a trusted binding, optionally acquire its slot, and return call-local metadata."""
        if self._binding_resolver is None:
            if self._model is None:
                return None, None, None, None, None
            return self._model, self._model_settings, None, None, None

        from app.atlasclaw.core.model_bindings import ProviderAdmission

        selection, authz_user_id = await self._resolve_binding(
            skill_id=skill_id,
            required_capabilities=required_capabilities,
        )
        token = getattr(selection, "token", None)
        runner = self._agent_runner
        pool = getattr(runner, "agent_pool", None)
        factory = getattr(runner, "agent_factory", None)
        if token is None or pool is None or not callable(factory):
            raise ProviderHttpRuntimeError(
                "A configured Provider model is required for this operation",
                status_code=503,
                code="provider_model_unavailable",
            )
        instance = await pool.get_or_create(
            str(getattr(runner, "agent_id", "main") or "main"), token, factory
        )
        semaphore = getattr(instance, "concurrency_sem", None) if acquire_slot else None
        if semaphore is not None:
            await semaphore.acquire()
        selected_agent = getattr(instance, "agent", None)
        selected_model = getattr(selected_agent, "model", None)
        if selected_model is None:
            if semaphore is not None:
                semaphore.release()
            raise ProviderHttpRuntimeError(
                "A configured Provider model is required for this operation",
                status_code=503,
                code="provider_model_unavailable",
            )
        from app.atlasclaw.auth.models import UserInfo
        from app.atlasclaw.core.deps import SkillDeps

        admission = self._admission
        admitted_run_id = ""
        if (
            isinstance(admission, ProviderAdmission)
            and admission.provider_type.strip().lower() == self._provider_type
            and admission.instance_name.strip() == self._provider_instance
            and admission.user_id == authz_user_id
        ):
            admitted_run_id = str(admission.run_id or "").strip()
        # Only copy the canonical actor identifier into model-call dependencies.
        # Browser credentials and authorization metadata are not needed by the
        # usage meter and must not enter the narrow bridge Agent context.
        usage_deps = SkillDeps(
            user_info=UserInfo(user_id=authz_user_id),
            session_key=(
                f"provider-http:{admitted_run_id}"
                if admitted_run_id
                else f"provider-http:{self._provider_type}:{self._provider_instance}"
            ),
            channel="provider_http",
            extra={"run_id": admitted_run_id} if admitted_run_id else {},
        )
        return (
            selected_model,
            getattr(selected_agent, "model_settings", None),
            semaphore,
            token,
            usage_deps,
        )

    async def run_visual(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None = None,
        skill_id: str = "",
        data: bytes | None = None,
        media_type: str | None = None,
        identifier: str = "",
        images: list[dict[str, Any]] | None = None,
        reasoning_effort: str | None = None,
        stream: bool = False,
    ) -> str:
        """Run one provider-supplied visual prompt with the active Agent model.

        The provider owns extraction semantics and prompts. Core owns only model access,
        optional timeout enforcement, and the binary-input transport used by Pydantic AI.

        Args:
            data: Legacy single binary image supplied by the provider.
            media_type: MIME type for the legacy single image.
            prompt: Provider-owned task prompt for this asset.
            system_prompt: Provider-owned system contract used to cache a narrow agent.
            timeout_seconds: Optional remaining provider request budget for this model call.
            identifier: Safe legacy image label included in diagnostic errors.
            images: Ordered image dictionaries with data, media_type, and identifier.

        Returns:
            Text output produced by the active model.

        Raises:
            ProviderHttpRuntimeError: If no model is configured, the configured deadline expires,
                or visual model execution fails.
        """
        model, model_settings, semaphore, usage_token, usage_deps = await self._acquire_model(
            skill_id=skill_id,
            required_capabilities={"vision": True},
        )
        if model is None:
            raise ProviderHttpRuntimeError(
                "A visual-capable Agent model is required for this provider operation",
                status_code=503,
                code="visual_model_unavailable",
            )
        try:
            agent_options: dict[str, Any] = {}
            if usage_token is not None and usage_deps is not None:
                from app.atlasclaw.agent.model_usage import build_usage_hooks
                from app.atlasclaw.core.deps import SkillDeps

                agent_options.update(
                    deps_type=SkillDeps,
                    capabilities=[build_usage_hooks(usage_token)],
                )
            vendor = str(getattr(usage_token, "provider", "") or getattr(model, "system", "") or "").strip().lower()
            base_url = str(getattr(usage_token, "base_url", "") or "").strip()
            visual_model_settings = _apply_reasoning_effort(
                dict(model_settings or {}),
                vendor=vendor,
                base_url=base_url,
                reasoning_effort=reasoning_effort,
            )
            # Match text bridging: provider-owned long-running work must not inherit
            # a finite transport timeout from the host Agent configuration.
            visual_model_settings["timeout"] = None
            visual_agent = Agent(
                model,
                output_type=str,
                system_prompt=system_prompt,
                model_settings=visual_model_settings,
                retries=1,
                **agent_options,
            )
            parts: list[Any] = [prompt]
            image_labels: list[str] = []
            if images is not None:
                if not images:
                    raise ProviderHttpRuntimeError(
                        "At least one visual image is required",
                        status_code=422,
                        code="visual_input_missing",
                    )
                for image in images:
                    if not isinstance(image, dict):
                        raise ProviderHttpRuntimeError(
                            "Visual image input is invalid",
                            status_code=422,
                            code="visual_input_invalid",
                        )
                    image_data = image.get("data")
                    image_type = image.get("media_type")
                    image_id = str(image.get("identifier") or "image")
                    if not isinstance(image_data, bytes) or not isinstance(image_type, str) or not image_type:
                        raise ProviderHttpRuntimeError(
                            "Visual image input is invalid",
                            status_code=422,
                            code="visual_input_invalid",
                        )
                    parts.extend([
                        f"图像标识：{image_id}",
                        BinaryContent(data=image_data, media_type=image_type, identifier=image_id),
                    ])
                    image_labels.append(image_id)
            elif isinstance(data, bytes) and isinstance(media_type, str) and media_type:
                label = identifier or "image"
                parts.append(BinaryContent(data=data, media_type=media_type, identifier=label))
                image_labels.append(label)
            else:
                raise ProviderHttpRuntimeError(
                    "At least one visual image is required",
                    status_code=422,
                    code="visual_input_missing",
                )
            error_identifier = ", ".join(image_labels) or identifier or "images"

            async def run_with_optional_timeout(request):
                if timeout_seconds is None:
                    return await request
                return await asyncio.wait_for(request, timeout=max(float(timeout_seconds), 0.1))

            captured_messages: list[Any] = []
            finish_reason: str | None = None
            try:
                if usage_token is not None and usage_deps is not None:
                    from app.atlasclaw.agent.model_usage import usage_action
                    from app.atlasclaw.core.trace import bind_trace_context, get_current_trace_context, resolve_trace_context

                    bridge_trace = get_current_trace_context() or resolve_trace_context(
                        usage_deps.session_key,
                        run_id=str((usage_deps.extra or {}).get("run_id") or ""),
                        deps=usage_deps,
                    )
                    with bind_trace_context(bridge_trace), usage_action("provider_bridge_visual"):
                        with capture_run_messages() as captured_messages:
                            result = await run_with_optional_timeout(
                                _run_agent_stream_or_direct(
                                    visual_agent, parts, deps=usage_deps, use_stream=stream,
                                )
                            )
                else:
                    with capture_run_messages() as captured_messages:
                        result = await run_with_optional_timeout(
                            _run_agent_stream_or_direct(visual_agent, parts, use_stream=stream)
                        )
                captured_messages = captured_messages or list(result.new_messages())
                response_summaries = _safe_response_summaries(captured_messages)
                finish_reason = _last_visual_finish_reason(captured_messages)
                if finish_reason in {"length", "content_filter", "error"}:
                    raise ProviderHttpRuntimeError(
                        f"Provider visual model response is incomplete (finish_reason={finish_reason})",
                        status_code=502,
                        code="visual_model_incomplete",
                    )
            except TimeoutError as exc:
                finish_reason = finish_reason or _last_visual_finish_reason(captured_messages)
                raise ProviderHttpRuntimeError(
                    f"Provider visual processing timed out for {error_identifier}",
                    status_code=504,
                    code="visual_model_timeout",
                    cause_category="timeout",
                    finish_reason=finish_reason,
                    exception_chain=_safe_exception_chain(exc),
                    response_metadata={"response_summaries": _safe_response_summaries(captured_messages)},
                ) from exc
            except ProviderHttpRuntimeError as exc:
                if exc.code == "visual_model_incomplete":
                    exc.cause_category = "incomplete"
                    exc.finish_reason = finish_reason or exc.finish_reason or _last_visual_finish_reason(
                        captured_messages
                    )
                    exc.response_metadata = {"response_summaries": _safe_response_summaries(captured_messages)}
                raise
            except Exception as exc:
                response_summaries = _safe_response_summaries(captured_messages)
                finish_reason = finish_reason or _last_visual_finish_reason(captured_messages)
                output_token_limit_error = getattr(
                    pydantic_ai_exceptions, "OutputTokenLimitExceeded", None
                )
                if isinstance(output_token_limit_error, type) and isinstance(exc, output_token_limit_error):
                    raise ProviderHttpRuntimeError(
                        "Provider visual model response is incomplete (output token limit exceeded)",
                        status_code=502,
                        code="visual_model_incomplete",
                        cause_category="incomplete",
                        finish_reason="length",
                        exception_chain=_safe_exception_chain(exc),
                        response_metadata={"response_summaries": _safe_response_summaries(captured_messages)},
                    ) from exc
                upstream_status, response_metadata = _safe_response_metadata(exc)
                response_metadata["response_summaries"] = _safe_response_summaries(captured_messages)
                category = _visual_error_category(exc, upstream_status, response_summaries)
                raise ProviderHttpRuntimeError(
                    f"Provider visual processing failed for {error_identifier}: {type(exc).__name__}",
                    status_code=502,
                    code="visual_model_failed",
                    cause_category=category,
                    finish_reason=finish_reason,
                    response_metadata=response_metadata,
                    exception_chain=_safe_exception_chain(exc),
                ) from exc
            token_fingerprint = str(getattr(usage_token, "credential_fingerprint", "") or "")
            actor_id = str(
                getattr(getattr(usage_deps, "user_info", None), "user_id", "") or self._user_id
            )
            cache_identity = ""
            if token_fingerprint and actor_id and self._provider_type and self._provider_instance:
                cache_identity = _visual_cache_digest(
                    actor_id=actor_id,
                    provider_type=self._provider_type,
                    provider_instance=self._provider_instance,
                    skill_id=str(skill_id or "").strip().lower(),
                    credential_fingerprint=token_fingerprint,
                    model_name=str(getattr(usage_token, "model", "") or getattr(model, "model_name", "")),
                    capabilities=getattr(usage_token, "capabilities", {}),
                    model_settings=visual_model_settings,
                )
            return ProviderVisualResult(str(result.output or ""), cache_identity)
        finally:
            if semaphore is not None:
                semaphore.release()

    async def _run_text_stage(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None,
        skill_id: str,
        grounded: bool,
        require_web_search: bool = True,
        request_limit: int | None,
        reasoning_effort: str | None = None,
        stream: bool = False,
        on_stream_progress: _StreamProgress | None = None,
    ) -> "GroundedTextResult":
        """Run one direct text or live-search text stage on the bound Core model."""
        if not isinstance(prompt, str) or not prompt.strip() or not isinstance(system_prompt, str) or not system_prompt.strip():
            raise ProviderHttpRuntimeError(
                "Provider text input is invalid", status_code=422, code="text_input_invalid"
            )
        if request_limit is not None and (type(request_limit) is not int or request_limit < 1):
            raise ProviderHttpRuntimeError(
                "Provider request limit is invalid", status_code=422, code="text_input_invalid"
            )
        if grounded and timeout_seconds is None:
            timeout_seconds = _DEFAULT_GROUNDED_TIMEOUT_SECONDS
        model, model_settings, semaphore, usage_token, usage_deps = await self._acquire_model(
            skill_id=skill_id,
            required_capabilities={},
        )
        if model is None:
            raise ProviderHttpRuntimeError(
                "A configured Agent model is required for this provider operation",
                status_code=503,
                code="text_model_unavailable",
            )
        vendor = str(getattr(usage_token, "provider", "") or getattr(model, "system", "") or "").strip().lower()
        base_url = str(getattr(usage_token, "base_url", "") or "").strip()
        try:
            use_grounded = grounded
            if grounded and not _supports_native_web_search(vendor, model):
                if require_web_search:
                    raise ProviderHttpRuntimeError(
                        "The bound model does not support native web search",
                        status_code=503,
                        code="web_search_unsupported",
                    )
                logger.info("Provider grounded text skipping unsupported native web search (%s)", vendor or "model")
                use_grounded = False
            if use_grounded:
                model = _grounded_search_model(vendor, model)
                settings, capabilities = _grounded_search_options(
                    vendor, model_settings, timeout_seconds=float(timeout_seconds)
                )
            else:
                settings = _apply_reasoning_effort(
                    {**dict(model_settings or {}), "timeout": None},
                    vendor=vendor,
                    base_url=base_url,
                    reasoning_effort=reasoning_effort,
                )
                capabilities = []
            agent_options: dict[str, Any] = {"retries": 0} if use_grounded else {}
            if usage_token is not None and usage_deps is not None:
                from app.atlasclaw.agent.model_usage import build_usage_hooks
                from app.atlasclaw.core.deps import SkillDeps

                agent_options["deps_type"] = SkillDeps
                capabilities = [build_usage_hooks(usage_token), *capabilities]
            if capabilities:
                agent_options["capabilities"] = capabilities
            agent = Agent(
                model,
                output_type=str,
                system_prompt=system_prompt,
                model_settings=settings,
                **agent_options,
            )
            run_kwargs: dict[str, Any] = {}
            if stream and not use_grounded and on_stream_progress is not None:
                run_kwargs["event_stream_handler"] = _text_stream_handler(on_stream_progress)
            if request_limit is not None:
                from pydantic_ai import UsageLimits

                run_kwargs["usage_limits"] = UsageLimits(request_limit=request_limit)
            if usage_token is not None and usage_deps is not None:
                from app.atlasclaw.agent.model_usage import usage_action

                action = "provider_bridge_grounded_text" if use_grounded else "provider_bridge_text"
                from app.atlasclaw.core.trace import bind_trace_context, get_current_trace_context, resolve_trace_context

                bridge_trace = get_current_trace_context() or resolve_trace_context(
                    usage_deps.session_key,
                    run_id=str((usage_deps.extra or {}).get("run_id") or ""),
                    deps=usage_deps,
                )
                with bind_trace_context(bridge_trace), usage_action(action):
                    call = _run_agent_stream_or_direct(
                        agent, prompt, deps=usage_deps, run_kwargs=run_kwargs,
                        use_stream=bool(stream and not use_grounded),
                    )
                    result = await (call if timeout_seconds is None
                                    else asyncio.wait_for(call, timeout=float(timeout_seconds)))
            else:
                call = _run_agent_stream_or_direct(
                    agent, prompt, run_kwargs=run_kwargs,
                    use_stream=bool(stream and not use_grounded),
                )
                result = await (call if timeout_seconds is None
                                else asyncio.wait_for(call, timeout=float(timeout_seconds)))
            finish_reason = _last_visual_finish_reason(result.new_messages())
            if finish_reason in {"length", "content_filter", "error"}:
                raise ProviderHttpRuntimeError(
                    f"Provider text model response is incomplete (finish_reason={finish_reason})",
                    status_code=502,
                    code="text_model_incomplete",
                )
        except TimeoutError as exc:
            raise ProviderHttpRuntimeError(
                "Provider text model operation timed out",
                status_code=504,
                code="text_model_timeout",
                cause_category="timeout",
                exception_chain=_safe_exception_chain(exc),
            ) from exc
        except ProviderHttpRuntimeError:
            raise
        except Exception as exc:
            if use_grounded and _is_web_search_unsupported_error(exc):
                raise ProviderHttpRuntimeError(
                    "The bound model does not support native web search",
                    status_code=503,
                    code="web_search_unsupported",
                ) from exc
            output_token_limit_error = getattr(
                pydantic_ai_exceptions, "OutputTokenLimitExceeded", None
            )
            if isinstance(output_token_limit_error, type) and isinstance(exc, output_token_limit_error):
                raise ProviderHttpRuntimeError(
                    "Provider text model response is incomplete (output token limit exceeded)",
                    status_code=502,
                    code="text_model_incomplete",
                ) from exc
            if use_grounded:
                logger.warning("Provider grounded text model call failed (%s): %s", type(exc).__name__, exc)
            raise ProviderHttpRuntimeError(
                f"Provider text model operation failed: {type(exc).__name__}",
                status_code=502,
                code="text_model_failed",
            ) from exc
        finally:
            if semaphore is not None:
                semaphore.release()
        search_completed = _web_search_completed(vendor, result.response) if use_grounded else False
        if use_grounded and require_web_search and not search_completed:
            raise ProviderHttpRuntimeError(
                "The model returned no completed web search",
                status_code=502,
                code="web_search_not_completed",
            )
        output = str(result.output or "")
        if not output.strip():
            raise ProviderHttpRuntimeError(
                "Provider text model returned empty output", status_code=502, code="text_model_empty"
            )
        return GroundedTextResult(
            output=output,
            model=str(getattr(model, "model_name", "") or ""),
            grounded=search_completed,
        )

    async def run_text(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None = None,
        skill_id: str = "",
        reasoning_effort: str | None = None,
        stream: bool = False,
        on_stream_progress: _StreamProgress | None = None,
    ) -> str:
        """Run one provider-supplied text task directly on the active Core model."""
        result = await self._run_text_stage(
            prompt=prompt,
            system_prompt=system_prompt,
            timeout_seconds=timeout_seconds,
            skill_id=skill_id,
            grounded=False,
            request_limit=None,
            reasoning_effort=reasoning_effort,
            stream=stream,
            on_stream_progress=on_stream_progress,
        )
        return result.output

    async def run_grounded_text(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None = None,
        skill_id: str = "",
        request_limit: int = 1,
        require_web_search: bool = True,
    ) -> "GroundedTextResult":
        """Run one provider text task with native web search (strict or best-effort)."""
        stage = dict(
            prompt=prompt,
            system_prompt=system_prompt,
            timeout_seconds=timeout_seconds,
            skill_id=skill_id,
            request_limit=request_limit,
        )
        try:
            return await self._run_text_stage(**stage, grounded=True, require_web_search=require_web_search)
        except ProviderHttpRuntimeError as exc:
            if require_web_search or exc.code != "web_search_unsupported":
                raise
            logger.info("Provider grounded text falling back to ungrounded call (%s)", exc.code)
            return await self._run_text_stage(**stage, grounded=False, require_web_search=False)


@dataclass(frozen=True)
class GroundedTextResult:
    """Text produced by a provider text call, with optional Core-verified live web search."""

    output: str
    model: str = ""
    grounded: bool = False


_DEEPSEEK_SEARCH_TOOL = {"type": "deepseek_web_search"}
_OPENROUTER_WEB_PLUGIN = {"id": "web", "engine": "exa", "max_results": 5}
_DEFAULT_GROUNDED_TIMEOUT_SECONDS = 600.0
_WEB_SEARCH_UNSUPPORTED_TOKENS = ("search", "plugin", "tool", "builtin")


def _supports_native_web_search(vendor: str, model: Any) -> bool:
    """Return whether the bound model/vendor declares native web search support."""
    if vendor in {"openrouter", "deepseek"}:
        return True
    profile = getattr(model, "profile", None)
    supported = (
        profile.get("supported_native_tools")
        if isinstance(profile, dict)
        else getattr(profile, "supported_native_tools", None)
    )
    if supported is None:
        return True
    from pydantic_ai import WebSearchTool

    return WebSearchTool in supported


def _is_web_search_unsupported_error(exc: BaseException) -> bool:
    """Return whether a grounded call failed because the model/endpoint lacks web search."""
    if isinstance(exc, pydantic_ai_exceptions.UserError):
        return "search" in str(exc).lower()
    if (
        isinstance(exc, pydantic_ai_exceptions.ModelHTTPError)
        and not isinstance(exc, pydantic_ai_exceptions.ModelContextWindowExceededError)
        and exc.status_code in {400, 422}
    ):
        return any(token in str(exc).lower() for token in _WEB_SEARCH_UNSUPPORTED_TOKENS)
    return False


def _grounded_search_model(vendor: str, model: Any) -> Any:
    """Return a model class that maps live web search citations for the bound vendor.

    OpenRouter tokens are served through the OpenAI-compatible chat model, which
    drops OpenRouter's ``annotations`` metadata. ``OpenRouterModel`` reuses the
    same client and exposes ``url_citation`` annotations in ``provider_details``.
    """
    if vendor != "openrouter":
        return model
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.models.openrouter import OpenRouterModel
    from pydantic_ai.providers.openrouter import OpenRouterProvider

    if isinstance(model, OpenRouterModel) or not isinstance(model, OpenAIChatModel):
        return model
    return OpenRouterModel(model.model_name, provider=OpenRouterProvider(openai_client=model.client))


def _grounded_search_options(
    vendor: str,
    model_settings: Any,
    *,
    timeout_seconds: float = _DEFAULT_GROUNDED_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], list[Any]]:
    """Return model settings and capabilities that enable the vendor's live web search."""
    settings = dict(model_settings or {})
    settings["timeout"] = float(timeout_seconds)
    if vendor == "openrouter":
        extra_body = dict(settings.get("extra_body") or {})
        plugins = list(extra_body.get("plugins") or [])
        if not any(isinstance(plugin, dict) and plugin.get("id") == "web" for plugin in plugins):
            plugins.append(dict(_OPENROUTER_WEB_PLUGIN))
        extra_body["plugins"] = plugins
        settings["extra_body"] = extra_body
        return settings, []
    if vendor == "deepseek":
        extra_body = dict(settings.get("extra_body") or {})
        extra_body["tools"] = [*(extra_body.get("tools") or []), _DEEPSEEK_SEARCH_TOOL]
        settings.update(thinking=True, openai_include_unmapped_response_data=True, extra_body=extra_body)
        return settings, []
    from pydantic_ai.capabilities.web_search import WebSearch

    return settings, [WebSearch()]


def _web_search_completed(vendor: str, response: Any) -> bool:
    """Return whether the final model response proves a completed live search."""
    details = getattr(response, "provider_details", None) or {}
    if vendor == "openrouter":
        # OpenRouter attaches the search sources it used as url_citation annotations.
        return any(
            isinstance(annotation, dict) and annotation.get("type") == "url_citation"
            for annotation in details.get("annotations", []) or []
        )
    if vendor == "deepseek":
        groups = details.get("unmapped", {}).get("message", {}).get("server_tool_calls", []) or []
        return any(
            isinstance(call, dict)
            and call.get("status") == "completed"
            and (call.get("action") or {}).get("type") == "search"
            for group in groups if isinstance(group, dict)
            for call in group.get("calls", []) or []
        )
    from pydantic_ai.messages import NativeToolReturnPart

    return any(
        isinstance(part, NativeToolReturnPart)
        and part.tool_name == "web_search"
        and getattr(part, "outcome", "success") == "success"
        for part in getattr(response, "parts", ()) or ()
    )


def _last_visual_finish_reason(messages: Any) -> str | None:
    """Return the finish reason from the last model response, if present."""
    if not isinstance(messages, (list, tuple)):
        return None
    for message in reversed(messages):
        if message is None:
            continue
        kind = message.get("kind") if isinstance(message, dict) else getattr(message, "kind", None)
        is_response_dict = isinstance(message, dict) and message.get("role") in {"assistant", "model"}
        if kind == "response" or is_response_dict or type(message).__name__ == "ModelResponse":
            reason = message.get("finish_reason") if isinstance(message, dict) else getattr(message, "finish_reason", None)
            return str(getattr(reason, "value", reason)) if reason is not None else None
    return None


def _stable_json_value(value: Any) -> Any:
    """Convert model configuration to deterministic JSON-safe values."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _stable_json_value(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, (list, tuple)):
        return [_stable_json_value(item) for item in value]
    return str(value)


def _visual_cache_digest(
    *, actor_id: str, provider_type: str, provider_instance: str, skill_id: str,
    credential_fingerprint: str, model_name: str, capabilities: Any, model_settings: Any,
) -> str:
    """Hash identity inputs so callers never receive credential or config values."""
    payload = {
        "version": _VISUAL_IDENTITY_VERSION,
        "actor": actor_id,
        "provider": provider_type,
        "instance": provider_instance,
        "skill": skill_id,
        "credential_fingerprint": credential_fingerprint,
        "model": model_name,
        "capabilities": _stable_json_value(capabilities),
        "settings": _stable_json_value(model_settings),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _effective_visual_settings(settings: Any) -> dict[str, Any]:
    """Return the settings actually passed to the visual Agent constructor."""
    result = dict(settings or {})
    result["timeout"] = None
    return result


_ALLOWED_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high"})


def _apply_reasoning_effort(
    settings: Mapping[str, Any] | None,
    *,
    vendor: str,
    base_url: str = "",
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Apply an optional stage reasoning-effort hint without altering default calls."""
    result = dict(settings or {})
    if not isinstance(reasoning_effort, str) or not reasoning_effort.strip():
        return result
    effort = reasoning_effort.strip().lower()
    if effort not in _ALLOWED_REASONING_EFFORTS:
        return result
    is_openrouter = vendor == "openrouter" or "openrouter.ai" in base_url.lower()
    if is_openrouter:
        extra_body = dict(result.get("extra_body") or {})
        existing = extra_body.get("reasoning")
        reasoning_cfg = dict(existing) if isinstance(existing, Mapping) else {}
        if effort == "none":
            reasoning_cfg = {"enabled": False}
        else:
            reasoning_cfg["effort"] = effort
        extra_body["reasoning"] = reasoning_cfg
        result["extra_body"] = extra_body
    elif vendor == "deepseek":
        if effort in {"none", "minimal"}:
            extra_body = dict(result.get("extra_body") or {})
            extra_body["thinking"] = {"type": "disabled"}
            result["extra_body"] = extra_body
    elif vendor in {"opencode", "opencode-go"} or "opencode.ai" in base_url.lower():
        mapped_effort = "low" if effort in {"none", "minimal"} else ("high" if effort == "medium" else effort)
        extra_body = dict(result.get("extra_body") or {})
        extra_body["reasoning_effort"] = mapped_effort
        result["extra_body"] = extra_body
    elif vendor == "openai":
        result["openai_reasoning_effort"] = "low" if effort in {"none", "minimal"} else effort
    return result


@dataclass(frozen=True)
class _StreamedBridgeResult:
    """Adapter exposing `.output`, `.new_messages()`, and `.response` from `run_stream`."""

    output: Any
    _messages: tuple[Any, ...]
    response: Any = None

    def new_messages(self) -> list[Any]:
        return list(self._messages)


def _text_stream_handler(progress: Callable[..., None]) -> Callable[[Any, AsyncIterable[Any]], Awaitable[None]]:
    from pydantic_ai.messages import (
        PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta, ThinkingPart, ThinkingPartDelta,
    )

    try:
        inspect.signature(progress).bind("text")
        accepts_kind = True
    except (TypeError, ValueError):
        accepts_kind = False

    async def observe(_ctx: Any, events: AsyncIterable[Any]) -> None:
        async for event in events:
            if isinstance(event, PartStartEvent) and isinstance(event.part, (TextPart, ThinkingPart)):
                part, content = event.part, event.part.content
            elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, (TextPartDelta, ThinkingPartDelta)):
                part, content = event.delta, event.delta.content_delta
            else:
                continue
            if content and content.strip():
                is_text = isinstance(part, (TextPart, TextPartDelta))
                if accepts_kind:
                    progress("text" if is_text else "thinking")
                elif is_text:
                    progress()

    return observe


async def _run_agent_stream_or_direct(
    agent: Any,
    user_prompt: Any,
    *,
    deps: Any = None,
    run_kwargs: Mapping[str, Any] | None = None,
    use_stream: bool = False,
) -> Any:
    """Stream real PydanticAI agents when requested; call `.run` otherwise."""
    kwargs = dict(run_kwargs or {})
    if deps is not None:
        kwargs["deps"] = deps
    if (
        use_stream
        # run() streams all events to the handler. run_stream() stops forwarding at the first result.
        and "event_stream_handler" not in kwargs
        and isinstance(Agent, type)
        and isinstance(agent, Agent)
        and callable(getattr(agent, "run_stream", None))
    ):
        async with agent.run_stream(user_prompt, **kwargs) as stream:
            output = await stream.get_output()
            messages = tuple(stream.new_messages())
            response = getattr(stream, "response", None)
            return _StreamedBridgeResult(output=output, _messages=messages, response=response)
    return await agent.run(user_prompt, **kwargs)


def _safe_exception_chain(error: BaseException) -> list[str]:
    """Return exception type names only; exception messages can contain secrets."""
    result: list[str] = []
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(result) < 8:
        seen.add(id(current))
        result.append(type(current).__name__[:100])
        current = current.__cause__ or current.__context__
    return result


def _safe_response_metadata(error: BaseException) -> tuple[int | None, dict[str, Any]]:
    """Extract safe HTTP metadata from an exception and its nested cause chain."""
    metadata: dict[str, Any] = {}
    status: int | None = None
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        response = getattr(current, "response", None)
        raw_status = (
            getattr(response, "status_code", None)
            or getattr(current, "status_code", None)
            or getattr(current, "status", None)
        )
        if status is None:
            try:
                status = int(raw_status) if raw_status is not None else None
            except (TypeError, ValueError):
                status = None
        headers = getattr(response, "headers", None)
        if isinstance(headers, Mapping):
            for name in ("x-request-id", "request-id", "retry-after"):
                if name in metadata:
                    continue
                value = headers.get(name)
                if value is None:
                    continue
                safe_value = (
                    str(value).strip()
                    if name == "retry-after" and re.fullmatch(r"\d{1,8}(?:\.\d{1,3})?", str(value).strip())
                    else _safe_identifier(value)
                )
                if safe_value:
                    metadata[name] = safe_value
        current = current.__cause__ or current.__context__
    if status is not None:
        metadata["upstream_status"] = status
    return status, metadata


def _safe_response_summaries(messages: Any) -> list[dict[str, Any]]:
    """Describe captured agent messages without storing any prompt or response text."""
    if not isinstance(messages, (list, tuple)):
        return []
    summaries: list[dict[str, Any]] = []
    for message in messages[-8:]:
        kind = getattr(message, "kind", None)
        if kind != "response" and type(message).__name__ != "ModelResponse":
            continue
        parts = getattr(message, "parts", ())
        part_types: list[str] = []
        text_lengths: list[int] = []
        for part in list(parts or ())[:16]:
            part_types.append(type(part).__name__[:80])
            if "text" in type(part).__name__.lower():
                text_value = getattr(part, "content", getattr(part, "text", ""))
                if isinstance(text_value, str):
                    text_lengths.append(len(text_value))
        finish_reason = getattr(message, "finish_reason", None)
        state = getattr(message, "state", None)
        summary: dict[str, Any] = {
            "state": _safe_identifier(getattr(state, "value", state)),
            "finish_reason": _safe_identifier(getattr(finish_reason, "value", finish_reason)),
            "part_types": part_types,
            "text_lengths": text_lengths,
        }
        failed_attempts = getattr(message, "failed_attempts", None)
        if isinstance(failed_attempts, (list, tuple)):
            summary["failed_attempt_count"] = min(len(failed_attempts), 100)
        for field_name in ("model_name", "provider_name", "provider_response_id"):
            safe_value = _safe_identifier(getattr(message, field_name, None))
            if safe_value:
                summary[field_name] = safe_value
        summaries.append(summary)
    return summaries


def _safe_identifier(value: Any) -> str:
    """Bound protocol identifiers and reject arbitrary text or control characters."""
    if value is None:
        return ""
    text = str(value)
    if not text or len(text) > 200 or not re.fullmatch(r"[A-Za-z0-9._:/-]+", text):
        return ""
    return text


def _visual_error_category(
    error: BaseException,
    upstream_status: int | None,
    response_summaries: list[dict[str, Any]] | None = None,
) -> str:
    """Classify common transport and model validation errors without their messages."""
    if upstream_status is not None or "http" in type(error).__name__.lower():
        return "http"
    name = type(error).__name__.lower()
    summaries = response_summaries or []
    if any(int(item.get("failed_attempt_count", 0) or 0) > 0 for item in summaries):
        return "retry_exhausted"
    if summaries and not any(
        length > 0
        for item in summaries
        for length in item.get("text_lengths", [])
        if isinstance(length, int) and not isinstance(length, bool)
    ):
        return "empty_text"
    if any(item.get("state") == "interrupted" for item in summaries):
        return "incomplete"
    if any(part in name for part in ("validation", "unexpectedmodelbehavior", "outputvalidation")):
        return "agent_validation"
    return "model_error"


@dataclass
class ProviderHttpContext:
    """Supply one authorized request with immutable routing and actor context.

    Core constructs this object only after route access and instance RBAC checks.
    Providers own validation of request/domain fields and may use the optional visual
    bridge without receiving authentication secrets or ``AgentRunner`` internals.
    """

    provider_type: str
    provider_instance: str
    provider_config: dict[str, Any]
    path_params: dict[str, str]
    user_id: str
    tenant_id: str
    is_admin: bool
    effective_role_ids: tuple[str, ...] = ()
    allowed_operations: tuple[str, ...] = ()
    token_id: str = ""
    visual_runtime: Optional[ProviderVisualRuntime] = None
    host: Any = None

    @property
    def visual_model_name(self) -> str:
        """Return the configured visual model name without exposing the model object.

        An empty value means the request has no active visual runtime.
        """
        return self.visual_runtime.model_name if self.visual_runtime is not None else ""

    @property
    def visual_available(self) -> bool:
        """Return whether this request can submit input through the visual bridge.

        Providers must still enforce their own supported media types and limits.
        """
        return bool(self.visual_runtime is not None and self.visual_runtime.available)

    async def visual_cache_identity(
        self,
        *,
        skill_id: str = "",
        reasoning_effort: str | None = None,
    ) -> str:
        """Return the fresh authorized identity eligible for visual result reuse."""
        if self.visual_runtime is None:
            return ""
        kwargs: dict[str, Any] = {"skill_id": skill_id}
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        return await self.visual_runtime.visual_cache_identity(**kwargs)

    async def check_model_binding(
        self,
        *,
        skill_id: str = "",
        required_capabilities: dict[str, Any] | None = None,
    ) -> bool:
        """Check committed policy resolution without constructing a runtime Agent."""
        if self.visual_runtime is None:
            return False
        return await self.visual_runtime.check_model_binding(
            skill_id=skill_id,
            required_capabilities=required_capabilities,
        )

    async def run_visual(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None = None,
        skill_id: str = "",
        data: bytes | None = None,
        media_type: str | None = None,
        identifier: str = "",
        images: list[dict[str, Any]] | None = None,
        reasoning_effort: str | None = None,
        stream: bool = False,
    ) -> str:
        """Delegate bounded provider visual input through Core's model bridge.

        Args:
            prompt: Provider-owned prompt for the asset.
            system_prompt: Provider-owned conversion contract.
            timeout_seconds: Optional remaining request budget for the model call.
            data: Legacy provider-validated binary image or rendered page.
            media_type: MIME type for the legacy single image.
            identifier: Safe legacy asset label used in errors.
            images: Ordered image dictionaries with data, media_type, and identifier.
            reasoning_effort: Optional reasoning effort hint for structural/extraction calls.
            stream: Whether to stream responses on real PydanticAI agents.

        Returns:
            Text output from the active model.

        Raises:
            ProviderHttpRuntimeError: If no visual runtime is available or the
                delegated operation fails.
        """
        if self.visual_runtime is None:
            raise ProviderHttpRuntimeError(
                "A visual-capable Agent model is required for this provider operation",
                status_code=503,
                code="visual_model_unavailable",
            )
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "system_prompt": system_prompt,
            "timeout_seconds": timeout_seconds,
            "skill_id": skill_id,
            "data": data,
            "media_type": media_type,
            "identifier": identifier,
            "images": images,
        }
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        if stream:
            kwargs["stream"] = True
        return await self.visual_runtime.run_visual(**kwargs)

    async def run_text(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None = None,
        skill_id: str = "",
        reasoning_effort: str | None = None,
        stream: bool = False,
        on_stream_progress: _StreamProgress | None = None,
    ) -> str:
        """Report non-empty 'text' or 'thinking' events without content. No-arg callbacks get text only."""
        if self.visual_runtime is None:
            raise ProviderHttpRuntimeError(
                "A configured Agent model is required for this provider operation",
                status_code=503,
                code="text_model_unavailable",
            )
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "system_prompt": system_prompt,
            "timeout_seconds": timeout_seconds,
            "skill_id": skill_id,
        }
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        if stream:
            kwargs["stream"] = True
        if on_stream_progress is not None:
            kwargs["on_stream_progress"] = on_stream_progress
        return await self.visual_runtime.run_text(**kwargs)

    async def run_grounded_text(
        self,
        *,
        prompt: str,
        system_prompt: str,
        timeout_seconds: float | None = None,
        skill_id: str = "",
        request_limit: int = 1,
        require_web_search: bool = True,
    ) -> GroundedTextResult:
        """Delegate one provider text task with strict or optional live web search."""
        if self.visual_runtime is None:
            raise ProviderHttpRuntimeError(
                "A configured Agent model is required for this provider operation",
                status_code=503,
                code="text_model_unavailable",
            )
        return await self.visual_runtime.run_grounded_text(
            prompt=prompt,
            system_prompt=system_prompt,
            timeout_seconds=timeout_seconds,
            skill_id=skill_id,
            request_limit=request_limit,
            require_web_search=require_web_search,
        )


def _safe_runtime_module_path(provider_root: Path, value: Any, manifest_path: Path) -> Path:
    """Resolve a provider module while rejecting absolute, escaping, and symlink paths."""
    raw_path = str(value or "").strip()
    candidate = PurePosixPath(raw_path)
    if (
        not raw_path
        or candidate.is_absolute()
        or ".." in candidate.parts
        or candidate.suffix != ".py"
    ):
        raise ValueError(f"{manifest_path}: route module must be a safe relative .py path")
    lexical_path = provider_root.joinpath(*candidate.parts)
    if lexical_path.is_symlink():
        raise ValueError(f"{manifest_path}: route module must not be a symlink")
    resolved_root = provider_root.resolve()
    resolved_path = lexical_path.resolve()
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"{manifest_path}: route module escapes provider root") from exc
    if not resolved_path.is_file():
        raise ValueError(f"{manifest_path}: route module does not exist: {raw_path}")
    return resolved_path


def _validate_runtime_path(value: Any, manifest_path: Path) -> str:
    """Validate a relative route template containing literal and named segments."""
    path = str(value or "").strip()
    if not path or path.startswith("/") or path.endswith("/") or "//" in path:
        raise ValueError(f"{manifest_path}: route path must be a non-empty relative path")
    parameter_names: set[str] = set()
    for segment in path.split("/"):
        parameter_match = _PATH_PARAMETER.fullmatch(segment)
        if parameter_match is not None:
            name = parameter_match.group(1)
            if name in parameter_names:
                raise ValueError(f"{manifest_path}: duplicate route parameter {name!r}")
            parameter_names.add(name)
            continue
        if not _STATIC_PATH_SEGMENT.fullmatch(segment) or segment in {".", ".."}:
            raise ValueError(f"{manifest_path}: invalid route path segment {segment!r}")
    return path


def _route_templates_overlap(left: str, right: str) -> bool:
    """Return whether two equal-length templates can match the same request path."""
    left_segments = left.split("/")
    right_segments = right.split("/")
    if len(left_segments) != len(right_segments):
        return False
    for left_segment, right_segment in zip(left_segments, right_segments):
        left_parameter = _PATH_PARAMETER.fullmatch(left_segment) is not None
        right_parameter = _PATH_PARAMETER.fullmatch(right_segment) is not None
        if not left_parameter and not right_parameter and left_segment != right_segment:
            return False
    return True


def load_provider_http_manifest(
    provider_root: Path,
    *,
    provider_type: str,
    runtime_capabilities: tuple[str, ...],
    operation_permissions: tuple[str, ...] = (),
) -> Optional[ProviderHttpManifest]:
    """Load and validate a provider's optional fixed-name HTTP route manifest.

    Args:
        provider_root: Trusted provider package directory containing the optional
            ``runtime-api.json`` and provider-owned handler modules.
        provider_type: Registry identity that every returned route is bound to.
        runtime_capabilities: Capabilities declared by ``provider.schema.json``;
            each HTTP route must reference one of these values.
        operation_permissions: Provider-owned role operations routes may require.

    Returns:
        A fully validated immutable manifest, or ``None`` when the provider does
        not publish an HTTP runtime manifest.

    Raises:
        ValueError: If the manifest, route declarations, module paths, async
            handlers, or ``(request, context)`` handler signatures are invalid.
    """
    provider_root = Path(provider_root)
    manifest_path = provider_root / RUNTIME_API_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{manifest_path}: invalid JSON: {exc}") from exc
    if not isinstance(raw_manifest, Mapping):
        raise ValueError(f"{manifest_path}: runtime API manifest must be an object")
    manifest_version = raw_manifest.get("version", raw_manifest.get("schema_version"))
    if manifest_version != 1:
        raise ValueError(
            f"{manifest_path}: unsupported version {manifest_version!r}"
        )
    try:
        manifest_timeout = float(raw_manifest.get("timeout_seconds", 30.0))
        if manifest_timeout <= 0:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{manifest_path}: timeout_seconds must be positive") from exc
    try:
        manifest_max_body = int(raw_manifest.get("max_body_bytes", 32 * 1024 * 1024))
        if manifest_max_body <= 0 or manifest_max_body > 256 * 1024 * 1024:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{manifest_path}: max_body_bytes is invalid") from exc
    raw_routes = raw_manifest.get("routes")
    if not isinstance(raw_routes, list) or not raw_routes:
        raise ValueError(f"{manifest_path}: routes must be a non-empty list")

    normalized_provider_type = str(provider_type or "").strip().lower()
    declared_capabilities = {str(item).strip().lower() for item in runtime_capabilities}
    declared_operations = {str(item).strip() for item in operation_permissions if str(item).strip()}
    routes: list[ProviderHttpRouteDefinition] = []
    for raw_route in raw_routes:
        if not isinstance(raw_route, Mapping):
            raise ValueError(f"{manifest_path}: route entries must be objects")
        method = str(raw_route.get("method") or "").strip().upper()
        if method not in _ALLOWED_METHODS:
            raise ValueError(f"{manifest_path}: unsupported route method {method!r}")
        path = _validate_runtime_path(raw_route.get("path"), manifest_path)
        overlapping_route = next(
            (
                route
                for route in routes
                if route.method == method and _route_templates_overlap(route.path, path)
            ),
            None,
        )
        if overlapping_route is not None:
            raise ValueError(
                f"{manifest_path}: ambiguous overlapping routes "
                f"{method} {overlapping_route.path} and {method} {path}"
            )
        capability = str(raw_route.get("capability") or "").strip().lower()
        if capability not in declared_capabilities:
            raise ValueError(
                f"{manifest_path}: route capability {capability!r} is not declared by provider.schema.json"
            )
        access = str(raw_route.get("access") or "").strip().lower()
        if access not in _ALLOWED_ACCESS_POLICIES:
            raise ValueError(f"{manifest_path}: unsupported route access policy {access!r}")
        required_operation = str(raw_route.get("required_operation") or "").strip()
        if required_operation and required_operation not in declared_operations:
            raise ValueError(
                f"{manifest_path}: route operation {required_operation!r} is not declared by provider.schema.json"
            )
        handler = str(raw_route.get("handler") or "").strip()
        if _PYTHON_IDENTIFIER.fullmatch(handler) is None:
            raise ValueError(f"{manifest_path}: route handler must be a Python identifier")
        try:
            success_status = int(raw_route.get("success_status", 200))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{manifest_path}: success_status must be an integer") from exc
        if success_status < 200 or success_status > 299:
            raise ValueError(f"{manifest_path}: success_status must be a 2xx status")
        response_mode = str(raw_route.get("response") or "json").strip().lower()
        if response_mode not in {"json", "binary"}:
            raise ValueError(f"{manifest_path}: unsupported route response {response_mode!r}")
        try:
            route_timeout = float(raw_route.get("timeout_seconds", manifest_timeout))
            if route_timeout <= 0:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{manifest_path}: route timeout_seconds must be positive") from exc
        try:
            route_max_body = int(raw_route.get("max_body_bytes", manifest_max_body))
            if route_max_body <= 0 or route_max_body > 256 * 1024 * 1024:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{manifest_path}: route max_body_bytes is invalid") from exc
        routes.append(
            ProviderHttpRouteDefinition(
                provider_type=normalized_provider_type,
                method=method,
                path=path,
                module_path=_safe_runtime_module_path(
                    provider_root,
                    raw_route.get("module"),
                    manifest_path,
                ),
                handler=handler,
                capability=capability,
                access=access,
                success_status=success_status,
                route_id=str(raw_route.get("id") or f"{method} {path}"),
                response=response_mode,
                timeout_seconds=route_timeout,
                max_body_bytes=route_max_body,
                required_operation=required_operation,
            )
        )
    for route in routes:
        try:
            module = _load_provider_http_module(route.module_path)
        except Exception as exc:
            raise ValueError(
                f"{manifest_path}: cannot load route module {route.module_path.name}: {exc}"
            ) from exc
        handler = getattr(module, route.handler, None)
        if not inspect.iscoroutinefunction(handler):
            raise ValueError(
                f"{manifest_path}: route handler does not exist or is not async: {route.handler}"
            )
        try:
            inspect.signature(handler).bind(object(), object())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{manifest_path}: route handler must accept (request, context): {route.handler}"
            ) from exc
    routes.sort(key=lambda route: (-route.static_segment_count, route.path, route.method))
    return ProviderHttpManifest(
        provider_type=normalized_provider_type,
        routes=tuple(routes),
        timeout_seconds=manifest_timeout,
        max_body_bytes=manifest_max_body,
    )


def _load_provider_http_module(module_path: Path) -> ModuleType:
    """Load and cache a provider runtime module inside an isolated synthetic package."""
    resolved_path = Path(module_path).resolve()
    if not resolved_path.is_file() or resolved_path.is_symlink():
        raise ProviderHttpRuntimeError("Provider HTTP runtime module is unavailable", status_code=503)
    mtime_ns = resolved_path.stat().st_mtime_ns
    cached = _RUNTIME_CACHE.get(resolved_path)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]

    provider_root = resolved_path.parent
    package_suffix = hashlib.sha256(str(provider_root).encode("utf-8")).hexdigest()[:16]
    module_suffix = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:16]
    package_name = f"atlasclaw_provider_http_{package_suffix}"
    package = sys.modules.get(package_name)
    if package is None:
        package = ModuleType(package_name)
        package.__package__ = package_name
        package.__path__ = [str(provider_root)]  # type: ignore[attr-defined]
        sys.modules[package_name] = package
    module_name = f"{package_name}.runtime_{module_suffix}"
    spec = importlib.util.spec_from_file_location(module_name, resolved_path)
    if spec is None or spec.loader is None:
        raise ProviderHttpRuntimeError("Cannot load provider HTTP runtime", status_code=503)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    _RUNTIME_CACHE[resolved_path] = (mtime_ns, module)
    return module


async def invoke_provider_http_handler(
    route: ProviderHttpRouteDefinition,
    request: Any,
    context: ProviderHttpContext,
) -> Any:
    """Invoke one registered provider handler through Core's generic call contract.

    Args:
        route: Route definition previously validated during provider discovery.
        request: Bounded replayable request whose body spool remains owned by Core.
        context: Authorized instance, actor, path-parameter, and visual-runtime context.

    Returns:
        The eager JSON-compatible value returned by the provider handler.

    Raises:
        ProviderHttpRuntimeError: If the registered module or async handler is no
            longer available at dispatch time.
        Exception: Provider-domain failures are intentionally propagated for the
            API dispatcher to map without embedding provider semantics in Core.
    """
    module = _load_provider_http_module(route.module_path)
    handler = getattr(module, route.handler, None)
    if not inspect.iscoroutinefunction(handler):
        raise ProviderHttpRuntimeError(
            f"Provider HTTP handler is unavailable: {route.handler}",
            status_code=503,
            code="provider_http_handler_unavailable",
        )
    return await handler(request, context)
