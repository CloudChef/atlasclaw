# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Compatibility helpers for OpenAI-compatible chat backends."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import fields as dataclass_fields, is_dataclass
from typing import Any, Optional

from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import (
    OpenAIChatModel,
    OpenAIChatModelSettings,
    OpenAIStreamedResponse,
)
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

_NON_TOKEN_USAGE_FIELDS = frozenset({"requests", "tool_calls", "details", "cost"})


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _usage_token_fields(usage: RequestUsage) -> set[str]:
    names: set[str] = set()
    if is_dataclass(usage):
        names.update(f.name for f in dataclass_fields(usage))
    instance_dict = getattr(usage, "__dict__", None)
    if isinstance(instance_dict, dict):
        names.update(instance_dict.keys())
    return names - _NON_TOKEN_USAGE_FIELDS


def _usage_has_data(usage: RequestUsage) -> bool:
    if usage.cost is not None or usage.details:
        return True
    for key in _usage_token_fields(usage):
        value = getattr(usage, key, 0)
        if _is_number(value) and value != 0:
            return True
    return False


def _clone_request_usage(usage: RequestUsage) -> RequestUsage:
    cloned = RequestUsage()
    for key in _usage_token_fields(usage):
        setattr(cloned, key, getattr(usage, key, 0))
    cloned.details = dict(usage.details or {})
    cloned.cost = usage.cost
    return cloned


def _merge_request_usage_high_water(previous: RequestUsage, current: RequestUsage) -> RequestUsage:
    """Merge cumulative streaming usage snapshots using per-field high-water marks."""
    merged = _clone_request_usage(previous)
    for key in _usage_token_fields(previous) | _usage_token_fields(current):
        prev_val = getattr(previous, key, 0)
        cur_val = getattr(current, key, 0)
        if _is_number(prev_val) and _is_number(cur_val):
            setattr(merged, key, max(prev_val, cur_val))
        elif _is_number(cur_val):
            setattr(merged, key, cur_val)
    merged_details = dict(previous.details or {})
    for key, cur_val in (current.details or {}).items():
        prev_val = merged_details.get(key)
        if _is_number(prev_val) and _is_number(cur_val):
            merged_details[key] = max(prev_val, cur_val)
        elif _is_number(cur_val):
            merged_details[key] = cur_val
    merged.details = merged_details
    if previous.cost is None:
        merged.cost = current.cost
    elif current.cost is not None:
        merged.cost = max(previous.cost, current.cost)
    return merged


def _diff_request_usage(previous: RequestUsage, high_water: RequestUsage) -> RequestUsage:
    """Return the non-negative delta from ``previous`` to ``high_water``."""
    delta = RequestUsage()
    for key in _usage_token_fields(previous) | _usage_token_fields(high_water):
        prev_val = getattr(previous, key, 0)
        hi_val = getattr(high_water, key, 0)
        if _is_number(prev_val) and _is_number(hi_val) and hi_val > prev_val:
            setattr(delta, key, hi_val - prev_val)
    delta_details: dict[str, int] = {}
    for key, hi_val in (high_water.details or {}).items():
        prev_val = (previous.details or {}).get(key, 0)
        if _is_number(prev_val) and _is_number(hi_val) and hi_val > prev_val:
            delta_details[key] = hi_val - prev_val
    delta.details = delta_details
    if high_water.cost is not None:
        if previous.cost is None:
            delta.cost = high_water.cost
        elif high_water.cost > previous.cost:
            delta.cost = high_water.cost - previous.cost
    return delta


class CumulativeUsageOpenAIStreamedResponse(OpenAIStreamedResponse):
    """Deduplicate cumulative usage frames emitted during OpenAI-compatible streams.

    Some OpenAI-compatible gateways/workers attach cumulative request usage to
    every streaming chunk even when ``openai_continuous_usage_stats`` is unset
    (sending that flag in ``stream_options`` is rejected by strict endpoints).
    Returning only the monotonic high-water delta avoids multiplying prompt
    tokens by chunk count and avoids summing triangular output totals across
    PydanticAI's additive stream usage tracking without altering outbound wire
    parameters or zeroing usage on trailing usage-less chunks.
    """

    def _map_usage(self, response: Any) -> RequestUsage:
        mapped = super()._map_usage(response)
        previous = getattr(self, "_high_water_usage", None)
        continuous = bool(self._model_settings and self._model_settings.get("openai_continuous_usage_stats"))
        if previous is None:
            if not _usage_has_data(mapped):
                return mapped
            previous = RequestUsage()
        elif not _usage_has_data(mapped):
            return _clone_request_usage(previous) if continuous else mapped
        high_water = _merge_request_usage_high_water(previous, mapped)
        self._high_water_usage = high_water
        if continuous:
            return _clone_request_usage(high_water)
        return _diff_request_usage(previous, high_water)


class CompatOpenAIChatModel(OpenAIChatModel):
    """OpenAI chat model variant with cumulative streaming usage deduplication."""

    @property
    def _streamed_response_cls(self) -> type[OpenAIStreamedResponse]:
        return CumulativeUsageOpenAIStreamedResponse


def requires_single_leading_system_message(
    *,
    provider: str,
    model: str,
    base_url: str = "",
) -> bool:
    """Return whether the backend rejects multiple or non-leading system messages."""
    provider_name = str(provider or "").strip().lower().replace("_", "-")
    model_name = str(model or "").strip().lower()
    if provider_name == "vllm" or provider_name.startswith("vllm-"):
        return "qwen" in model_name
    if "minimax" in model_name:
        return True
    return False


def normalize_openai_chat_system_messages(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge all system messages into one leading system message.

    Qwen chat templates served by vLLM may reject any system message that is not
    exactly the first message. PydanticAI can emit a base system prompt plus
    per-run instructions as separate system messages, so normalize them at the
    model-adapter boundary while preserving non-system message order.
    """
    system_template: Optional[dict[str, Any]] = None
    system_blocks: list[str] = []
    non_system_messages: list[dict[str, Any]] = []

    for message in messages:
        copied = dict(message)
        if str(copied.get("role", "") or "").strip().lower() != "system":
            non_system_messages.append(copied)
            continue

        if system_template is None:
            system_template = copied
        system_text = _stringify_system_content(copied.get("content")).strip()
        if system_text:
            system_blocks.append(system_text)

    if not system_blocks:
        return non_system_messages

    system_message = dict(system_template or {})
    system_message["role"] = "system"
    system_message["content"] = "\n\n".join(system_blocks)
    return [system_message, *non_system_messages]


def _stringify_system_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping):
                text = item.get("text", item.get("content", ""))
                parts.append(str(text) if text is not None else "")
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    return str(content)


class QwenVllmOpenAIChatModel(CompatOpenAIChatModel):
    """OpenAI chat model variant that normalizes system messages for vLLM Qwen."""

    async def _map_messages(
        self,
        messages: Sequence[ModelMessage],
        model_request_parameters: ModelRequestParameters,
        *,
        model_settings: ModelSettings | None = None,
    ) -> list[Any]:
        mapped_messages = await super()._map_messages(
            messages,
            model_request_parameters,
            model_settings=model_settings,
        )
        return normalize_openai_chat_system_messages(mapped_messages)


class DeepSeekOpenAIChatModel(CompatOpenAIChatModel):
    """OpenAI-compatible DeepSeek model with explicit thinking-mode toggles."""

    async def _completions_create(
        self,
        messages: list[ModelMessage],
        stream: bool,
        model_settings: OpenAIChatModelSettings,
        model_request_parameters: ModelRequestParameters,
    ) -> Any:
        thinking = model_request_parameters.thinking
        if thinking is not None:
            settings = dict(model_settings)
            existing_extra_body = settings.get("extra_body")
            extra_body = (
                dict(existing_extra_body)
                if isinstance(existing_extra_body, Mapping)
                else {}
            )
            extra_body["thinking"] = {
                "type": "disabled" if thinking is False else "enabled"
            }
            settings["extra_body"] = extra_body
            model_settings = OpenAIChatModelSettings(**settings)
        return await super()._completions_create(
            messages,
            stream,
            model_settings,
            model_request_parameters,
        )
