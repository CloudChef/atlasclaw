# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

from __future__ import annotations

import json
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import time
from typing import Any, AsyncIterator, Iterator, Optional

from app.atlasclaw.agent import prompt_sections
from app.atlasclaw.agent.prompt_builder import PromptMode
from app.atlasclaw.agent.context_pruning import prune_context_messages, should_apply_context_pruning
from app.atlasclaw.agent.context_window_guard import evaluate_context_window_guard
from app.atlasclaw.agent.runner_prompt_context import (
    build_system_prompt,
    collect_capability_index_snapshot,
    collect_tool_groups_snapshot,
    collect_tools_snapshot,
    collect_ui_locale,
)
from app.atlasclaw.agent.runner_tool.runner_llm_routing import (
    resolve_artifact_goal_from_intent_plan,
    selected_capability_ids_from_intent_plan,
)
from app.atlasclaw.agent.selected_capability import (
    SELECTED_CAPABILITY_KEY,
    get_selected_capability_from_deps,
    selected_capability_provider_instance_ref,
    selected_capability_targets,
    unique_capability_values,
)
from app.atlasclaw.agent.runner_tool.runner_tool_result_mode import normalize_tool_result_mode
from app.atlasclaw.agent.runner_tool.runner_tool_projection import (
    project_explicit_read_only_tools,
    project_minimal_toolset,
    tool_is_coordination_support,
    turn_action_requires_tool_execution,
)
from app.atlasclaw.agent.stream import StreamEvent
from app.atlasclaw.agent.thinking_stream import ThinkingStreamEmitter
from app.atlasclaw.agent.tool_gate import CapabilityMatcher
from app.atlasclaw.agent.skill_stage_context import (
    build_stage_context_message,
    completed_stage_for,
    new_stage_state,
    stage_identity,
)
from app.atlasclaw.agent.tool_gate_models import (
    CapabilitySelectorOutcome,
    ConversationTurnAction,
    ConversationTurnPlan,
    ConversationTurnRoute,
    ToolGateDecision,
    ToolIntentAction,
    ToolIntentPlan,
    ToolPolicyMode,
)
from app.atlasclaw.core.deps import SkillDeps
from app.atlasclaw.memory.access import MEMORY_TOOL_NAMES
from app.atlasclaw.tools.providers.instance_tools import (
    PROVIDER_INSTANCE_SELECTIONS_KEY,
    persist_provider_instance_selection,
)


logger = logging.getLogger(__name__)


def _is_memory_tool(tool: dict[str, Any]) -> bool:
    """Return whether a runtime tool is one of the read-only memory tools."""
    name = str(tool.get("name", "") or "").strip()
    capability_class = str(tool.get("capability_class", "") or "").strip().lower()
    group_ids = {
        str(group_id or "").strip().lower()
        for group_id in (tool.get("group_ids", []) or [])
        if str(group_id or "").strip()
    }
    return (
        name in MEMORY_TOOL_NAMES
        or capability_class == "memory"
        or "group:memory" in group_ids
    )


def filter_implicit_only_tools(
    tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Hide tools reserved for explicit selection or internal orchestration.

    Explicit slash capabilities bypass this filter. Plain chat turns cannot
    access memory tools or tools whose routing visibility excludes implicit
    model selection.
    """
    filtered: list[dict[str, Any]] = []
    removed: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name", "") or "").strip()
        routing_visibility = str(
            tool.get("routing_visibility", "")
            or tool.get("planner_visibility", "")
        ).strip().lower()
        if _is_memory_tool(tool) or routing_visibility in {"hidden", "internal"}:
            if name:
                removed.append(name)
            continue
        filtered.append(tool)
    return filtered, removed


_EXPLICIT_ONLY_ROUTING_VISIBILITIES = {"explicit", "explicit_only"}


def filter_implicit_only_capabilities(
    capability_index: list[dict[str, Any]],
    *,
    active_capability_id: str = "",
) -> list[dict[str, Any]]:
    """Hide explicit-only capabilities from implicit natural-language turn planning.

    Capabilities marked `routing_visibility: explicit` remain selectable through
    slash commands and keep their scope when already active in the current workflow,
    but must not be auto-selected as fallbacks during plain chat turns.
    """
    normalized_active = str(active_capability_id or "").strip().casefold()
    filtered: list[dict[str, Any]] = []
    for entry in capability_index:
        if not isinstance(entry, dict):
            continue
        capability_id = str(entry.get("capability_id", "") or "").strip()
        visibility = str(
            entry.get("routing_visibility", "")
            or entry.get("planner_visibility", "")
        ).strip().lower()
        if (
            visibility in _EXPLICIT_ONLY_ROUTING_VISIBILITIES
            and (not normalized_active or capability_id.casefold() != normalized_active)
        ):
            continue
        filtered.append(entry)
    return filtered


def select_execution_prompt_mode(
    *,
    intent_action: str,
    is_follow_up: bool,
    projected_tool_count: int,
    has_target_md_skill: bool = False,
) -> PromptMode:
    """Choose a lighter prompt for explicit tool turns with a small projected toolset."""
    normalized_action = str(intent_action or "").strip().lower()
    safe_projected_count = max(0, int(projected_tool_count or 0))
    if has_target_md_skill:
        return PromptMode.MINIMAL
    if not normalized_action and safe_projected_count == 0:
        return PromptMode.MINIMAL
    if (
        normalized_action in {
            ToolIntentAction.DIRECT_ANSWER.value,
            ToolIntentAction.ASK_CLARIFICATION.value,
        }
        and safe_projected_count == 0
    ):
        return PromptMode.MINIMAL
    if normalized_action != ToolIntentAction.USE_TOOLS.value:
        return PromptMode.FULL
    if is_follow_up:
        return PromptMode.FULL
    if 0 < safe_projected_count <= 12:
        return PromptMode.MINIMAL
    return PromptMode.FULL


def should_resolve_target_md_skill(intent_plan: ToolIntentPlan | None) -> bool:
    """Load the target markdown skill whenever the turn has an explicit md-skill target."""
    if intent_plan is None:
        return False
    if any(str(item).strip() for item in (intent_plan.target_skill_names or [])):
        return True
    if any(str(item).strip() for item in (intent_plan.target_provider_skill_names or [])):
        return True
    if any(str(item).strip() for item in (intent_plan.target_tool_names or [])):
        return True
    return turn_action_requires_tool_execution(intent_plan)


def _resolve_registered_executable_skill_id(
    *,
    intent_plan: ToolIntentPlan | None,
    capability_index: list[dict[str, Any]],
    skill_registry: Any,
) -> tuple[str, str, str]:
    """Resolve one selected executable Skill from the current authorized catalog."""
    if intent_plan is None or skill_registry is None:
        return "", "", ""
    requested = {
        str(item or "").strip().casefold()
        for item in (intent_plan.target_skill_names or [])
        if str(item or "").strip()
    }
    from app.atlasclaw.core.model_bindings import registered_skill_catalog

    registered_executable = {
        str(item.get("skill_id") or "").strip().casefold(): item
        for item in registered_skill_catalog(skill_registry)
        if item.get("source") == "executable" and str(item.get("skill_id") or "").strip()
    }
    requested_provider_skills = {
        str(item or "").strip().casefold()
        for item in (intent_plan.target_provider_skill_names or [])
        if str(item or "").strip()
    }
    if requested_provider_skills:
        provider_refs = [
            str(item or "").strip()
            for item in (intent_plan.target_provider_instances or [])
            if str(item or "").strip()
        ]
        provider_types = {
            str(item or "").strip().casefold()
            for item in (intent_plan.target_provider_types or [])
            if str(item or "").strip()
        }
        if (
            len(requested_provider_skills) != 1
            or len(provider_refs) != 1
            or len(provider_types) != 1
            or requested
        ):
            return "", "", ""
        provider_type, instance_name = _split_provider_instance_ref(provider_refs[0])
        if (
            not provider_type
            or not instance_name
            or provider_type.casefold() not in provider_types
        ):
            return "", "", ""
        normalized_ref = f"{provider_type}.{instance_name}".casefold()
        provider_matches: set[str] = set()
        for entry in capability_index:
            if (
                not isinstance(entry, dict)
                or str(entry.get("kind") or "").strip().lower() != "provider_skill"
            ):
                continue
            entry_provider_types = {
                str(item or "").strip().casefold()
                for item in (entry.get("target_provider_types") or [])
                if str(item or "").strip()
            }
            entry_provider_refs = {
                str(item or "").strip().casefold()
                for item in (entry.get("target_provider_instances") or [])
                if str(item or "").strip()
            }
            entry_provider_skill_names = {
                str(item or "").strip().casefold()
                for item in (entry.get("target_provider_skill_names") or [])
                if str(item or "").strip()
            }
            if (
                provider_type.casefold() not in entry_provider_types
                or normalized_ref not in entry_provider_refs
                or not requested_provider_skills.intersection(entry_provider_skill_names)
            ):
                continue
            canonical = str(entry.get("qualified_skill_name") or "").strip()
            catalog_entry = registered_executable.get(canonical.casefold())
            if (
                canonical
                and catalog_entry is not None
                and str(catalog_entry.get("provider_type") or "").strip().casefold()
                == provider_type.casefold()
            ):
                provider_matches.add(canonical)
        return (
            (next(iter(provider_matches)), provider_type, instance_name)
            if len(provider_matches) == 1
            else ("", "", "")
        )
    if len(requested) != 1:
        return "", "", ""
    matches: set[str] = set()
    for entry in capability_index:
        if not isinstance(entry, dict) or str(entry.get("kind") or "").strip().lower() != "skill":
            continue
        names = {
            str(value or "").strip().casefold()
            for value in [
                entry.get("name"),
                entry.get("qualified_skill_name"),
                *(entry.get("declared_tool_names") or []),
                *(entry.get("target_skill_names") or []),
            ]
            if str(value or "").strip()
        }
        if not names.intersection(requested):
            continue
        canonical = str(
            entry.get("qualified_skill_name") or entry.get("name") or ""
        ).strip()
        catalog_entry = registered_executable.get(canonical.casefold())
        if catalog_entry is not None and not str(catalog_entry.get("provider_type") or "").strip():
            matches.add(str(catalog_entry.get("skill_id") or canonical).strip())
    return (next(iter(matches)), "", "") if len(matches) == 1 else ("", "", "")


def build_user_selected_capability_scope(deps: SkillDeps) -> ToolIntentPlan | None:
    """Translate a validated explicit capability into a planning scope.

    A selection constrains which capability a turn may start; it does not prove
    that the current user message needs an external action.  The conversation
    planner decides whether the scoped turn collects input or uses tools.
    """
    selected = get_selected_capability_from_deps(deps)
    if not selected:
        return None

    targets = selected_capability_targets(selected)
    if not targets.has_any():
        return None

    return ToolIntentPlan(
        action=ToolIntentAction.DIRECT_ANSWER,
        target_provider_instances=targets.provider_instances,
        target_provider_types=targets.provider_types,
        target_provider_skill_names=targets.provider_skill_names,
        target_capability_classes=targets.capability_classes,
        target_skill_names=targets.skill_names,
        target_group_ids=targets.group_ids,
        target_tool_names=targets.tool_names,
        reason="user_selected_capability",
    )


def _restrict_capability_index_to_selected_scope(
    *,
    capability_index: list[dict[str, Any]],
    scope_plan: ToolIntentPlan | None,
) -> list[dict[str, Any]]:
    """Keep only capability entries covered by one validated explicit selection."""
    if scope_plan is None:
        return list(capability_index)
    selected_ids = {
        _normalize_text(capability_id).lower()
        for capability_id in selected_capability_ids_from_intent_plan(scope_plan)
        if _normalize_text(capability_id)
    }
    if not selected_ids:
        return []
    return [
        entry
        for entry in capability_index
        if isinstance(entry, dict)
        and _normalize_text(entry.get("capability_id", "")).lower() in selected_ids
    ]


def _selected_plan_matches_active_capability(
    *,
    intent_plan: ToolIntentPlan | None,
    active_provider_skill: Optional[str],
    active_skill: Optional[str],
) -> bool:
    """Return whether a repeated selected capability is the current workflow scope."""
    if intent_plan is None:
        return False
    normalized_provider_skill = _normalize_text(active_provider_skill).lower()
    if normalized_provider_skill:
        return normalized_provider_skill in {
            _normalize_text(item).lower()
            for item in (intent_plan.target_provider_skill_names or [])
            if _normalize_text(item)
        }
    normalized_skill = _normalize_text(active_skill).lower()
    if normalized_skill:
        return normalized_skill in {
            _normalize_text(item).lower()
            for item in (intent_plan.target_skill_names or [])
            if _normalize_text(item)
        }
    return False


def build_preselected_md_skill_intent_plan(deps: SkillDeps) -> ToolIntentPlan | None:
    """Translate a request-scoped target markdown skill into a hard skill plan."""
    extra = getattr(deps, "extra", None)
    if not isinstance(extra, dict):
        return None

    target_md_skill = extra.get("target_md_skill")
    if not isinstance(target_md_skill, dict):
        return None

    # Webhook dispatch stores a validated provider-qualified skill here. Require
    # the canonical name so this hard plan has no legacy or display-name fallback.
    qualified_name = _normalize_text(target_md_skill.get("qualified_name"))
    if not qualified_name:
        return None

    provider_type = _normalize_text(
        target_md_skill.get("provider") or target_md_skill.get("provider_type")
    )
    target_provider_instances = unique_capability_values(
        target_md_skill.get("target_provider_instances")
    )
    target_provider_types = unique_capability_values(target_md_skill.get("target_provider_types"))
    target_provider_skill_names = unique_capability_values(
        target_md_skill.get("target_provider_skill_names")
    )
    if provider_type and (
        not target_provider_instances
        or not target_provider_types
        or not target_provider_skill_names
    ):
        return None
    return ToolIntentPlan(
        action=ToolIntentAction.USE_TOOLS,
        target_provider_instances=target_provider_instances,
        target_provider_types=target_provider_types,
        target_provider_skill_names=target_provider_skill_names,
        target_skill_names=[] if provider_type else [qualified_name],
        target_group_ids=[f"group:{provider_type}"] if provider_type else [],
        reason="preselected_target_md_skill",
    )


def select_explicit_tool_execution_target(
    *,
    intent_plan: ToolIntentPlan | None,
    is_follow_up: bool,
    projected_tools: list[dict[str, Any]],
    has_target_md_skill: bool = False,
) -> Optional[dict[str, Any]]:
    """Return the single direct-execution tool for low-noise explicit tool turns."""
    actionable_turn = (
        intent_plan is not None
        and intent_plan.action in {ToolIntentAction.USE_TOOLS, ToolIntentAction.CREATE_ARTIFACT}
    )
    if not actionable_turn:
        return None

    candidate_tools: list[dict[str, Any]] = []
    for tool in projected_tools or []:
        if not isinstance(tool, dict):
            continue
        tool_name = str(tool.get("name", "") or "").strip()
        if not tool_name or tool_is_coordination_support(tool):
            continue
        candidate_tools.append(tool)

    if len(candidate_tools) != 1:
        return None

    target_tool = candidate_tools[0]
    normalized_result_mode = normalize_tool_result_mode(target_tool)
    if normalized_result_mode == "silent_ok":
        # When the runtime has already narrowed execution to exactly one silent tool,
        # prefer the compact single-tool prompt so the model performs the tool call
        # instead of drifting into extra narration.
        return dict(target_tool)
    if is_follow_up:
        return None
    if has_target_md_skill:
        return None
    if normalized_result_mode != "tool_only_ok":
        return None
    return dict(target_tool)


def toolset_has_only_coordination_support_tools(tools: list[dict[str, Any]]) -> bool:
    """Return whether the projected set contains only non-executing support tools."""
    normalized_tools = [
        tool
        for tool in (tools or [])
        if isinstance(tool, dict) and str(tool.get("name", "") or "").strip()
    ]
    if not normalized_tools:
        return False
    for tool in normalized_tools:
        group = str(tool.get("group", "") or "").strip()
        capability_class = str(tool.get("capability_class", "") or "").strip()
        if group == "skill_runtime" or capability_class.startswith("skill_runtime:"):
            return False
    return all(tool_is_coordination_support(tool) for tool in normalized_tools)


def build_explicit_tool_execution_prompt(
    *,
    tool: dict[str, Any],
    now_local: Optional[datetime] = None,
    response_language: Optional[str] = None,
    ui_locale: str = "",
) -> str:
    """Build a tiny system prompt for single-tool explicit execution turns."""
    tool_name = str(tool.get("name", "") or "").strip() or "tool"
    description = str(tool.get("description", "") or "").strip() or "No description provided."
    capability_class = str(tool.get("capability_class", "") or "").strip()
    provider_type = str(tool.get("provider_type", "") or "").strip()
    result_mode = normalize_tool_result_mode(tool) or "llm"
    parameters_schema = tool.get("parameters_schema", {})
    required_fields: list[str] = []
    properties: dict[str, Any] = {}
    if isinstance(parameters_schema, dict):
        raw_properties = parameters_schema.get("properties")
        if isinstance(raw_properties, dict):
            properties = raw_properties
        required_fields = [
            str(item).strip()
            for item in (parameters_schema.get("required", []) or [])
            if str(item).strip()
        ]

    local_now = (now_local or datetime.now().astimezone()).isoformat(timespec="seconds")
    argument_lines: list[str] = []
    for field_name, field_spec in properties.items():
        if not isinstance(field_spec, dict):
            continue
        type_name = str(field_spec.get("type", "") or "string").strip()
        field_desc = str(field_spec.get("description", "") or "").strip()
        required_label = "required" if field_name in required_fields else "optional"
        line = f"- {field_name} ({type_name}, {required_label})"
        if field_desc:
            line += f": {field_desc}"
        argument_lines.append(line)
    if not argument_lines:
        argument_lines.append("- no explicit arguments")

    capability_line = capability_class or "unknown"
    if provider_type:
        capability_line = f"{capability_line}; provider={provider_type}"

    prompt = (
        "You are the assistant.\n"
        "This turn has already been narrowed to exactly one allowed runtime tool.\n"
        "Your valid actions are:\n"
        "1) If the tool has not been called yet this turn, call the allowed tool exactly once with concrete arguments.\n"
        "2) If the tool result is already available in the conversation, use that evidence to continue the workflow.\n"
        "3) Ask one concise clarification question only if required inputs are still missing.\n"
        "Do not answer from memory.\n"
        "Do not mention hidden reasoning.\n"
        "Do not mention any other tool.\n\n"
        f"Current local time:\n{local_now}\n\n"
        "Allowed tool:\n"
        f"- name: {tool_name}\n"
        f"- description: {description}\n"
        f"- capability: {capability_line}\n"
        f"- result_mode: {result_mode}\n"
        "Arguments:\n"
        f"{chr(10).join(argument_lines)}\n"
    )
    if result_mode == "silent_ok":
        prompt += (
            "If you call this tool, continue directly to the next user-facing question or confirmation afterward.\n"
            "If this tool is an internal lookup step, do not stop at the lookup result.\n"
            "Phrase that next user-facing step naturally instead of narrating the lookup itself.\n"
            "Use only the resolved facts from the lookup. Never quote scaffolding phrases such as "
            "'Found N ...', replay numbered raw dumps, or surface raw JSON or unlabeled UUID/ID dumps.\n"
            "Do not call the same tool again with the same arguments after its result is available.\n"
            "Do not mention the tool call to the user and do not surface its raw output.\n"
        )
    prompt += "\n" + prompt_sections.build_response_language(
        response_language=response_language,
        ui_locale=ui_locale,
    )
    return prompt


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _resolve_turn_context_capability_id(
    *,
    deps: SkillDeps,
    capability_index: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Resolve a server-validated page Context Skill against authorized capabilities.

    The boolean distinguishes a run without page Context from a page-bound
    Skill that is no longer available. The resolved capability scopes both
    object-action buttons and natural-language turns about the current object.
    """
    extra = getattr(deps, "extra", None)
    request_context = extra.get("context") if isinstance(extra, dict) else None
    turn_context = (
        request_context.get("turn_context")
        if isinstance(request_context, dict)
        else None
    )
    default_skill = (
        turn_context.get("default_skill")
        if isinstance(turn_context, dict)
        else None
    )
    if not isinstance(default_skill, dict):
        return False, ""

    provider_type = _normalize_text(default_skill.get("provider_type")).casefold()
    provider_instance = _normalize_text(
        default_skill.get("provider_instance")
    ).casefold()
    qualified_skill_name = _normalize_text(default_skill.get("ref")).casefold()
    if not provider_type or not provider_instance or not qualified_skill_name:
        return True, ""

    matches = [
        _normalize_text(entry.get("capability_id"))
        for entry in capability_index
        if isinstance(entry, dict)
        and _normalize_text(entry.get("kind")).casefold() == "provider_skill"
        and _normalize_text(entry.get("provider_type")).casefold() == provider_type
        and _normalize_text(entry.get("instance_name")).casefold() == provider_instance
        and _normalize_text(entry.get("qualified_skill_name")).casefold()
        == qualified_skill_name
        and _normalize_text(entry.get("capability_id"))
    ]
    return True, matches[0] if len(matches) == 1 else ""


def _build_md_skill_tool_index(
    *,
    md_skills_snapshot: list[dict[str, Any]],
) -> dict[str, set[str]]:
    """Build a qualified skill -> declared tool names index."""
    skill_tool_index: dict[str, set[str]] = {}
    for skill in md_skills_snapshot:
        if not isinstance(skill, dict):
            continue
        qname = str(
            skill.get("qualified_name") or skill.get("name") or ""
        ).strip().lower()
        if not qname:
            continue
        metadata = skill.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        declared: set[str] = set()
        for key, value in metadata.items():
            key_str = str(key)
            if key_str.startswith("tool_") and key_str.endswith("_name"):
                tool_name = str(value or "").strip().lower()
                if tool_name:
                    declared.add(tool_name)
        single = str(metadata.get("tool_name", "")).strip().lower()
        if single:
            declared.add(single)
        for raw_list_key in ("declared_tool_names", "tool_names"):
            for item in (metadata.get(raw_list_key) or skill.get(raw_list_key) or []):
                tool_name = str(item).strip().lower()
                if tool_name:
                    declared.add(tool_name)
        if declared:
            skill_tool_index[qname] = declared
    return skill_tool_index


def _md_skill_snapshot_has_provider_binding(
    skill: dict[str, Any],
    *,
    provider_instances: Any = None,
) -> bool:
    """Return whether a Markdown skill retains Provider ownership and identity."""
    if not isinstance(skill, dict):
        return False
    metadata = skill.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    explicit_provider_type = _normalize_text(
        metadata.get("provider_type")
        or skill.get("provider_type")
        or skill.get("provider")
    )
    if explicit_provider_type:
        return True

    qualified_name = _normalize_text(skill.get("qualified_name") or skill.get("name"))
    if ":" not in qualified_name:
        return False
    provider_type = qualified_name.split(":", 1)[0].strip()
    _, bucket = _provider_instance_bucket(provider_instances or {}, provider_type)
    return bool(bucket)


def _recent_tool_names_from_transcript(
    *,
    message_history: list[dict[str, Any]],
    max_scan: int,
) -> list[str]:
    """Collect recent tool names from transcript evidence, newest first."""
    recent_tool_names: list[str] = []

    def _append_tool_name(raw_name: Any) -> None:
        tool_name = str(raw_name or "").strip().lower()
        if tool_name and tool_name not in recent_tool_names:
            recent_tool_names.append(tool_name)

    for msg in reversed(message_history[-max_scan:]):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "") or "").strip().lower()
        if role in {"tool", "toolresult", "tool_result"}:
            _append_tool_name(msg.get("tool_name", "") or msg.get("name", ""))
        for tool_result in reversed(msg.get("tool_results", []) or []):
            if not isinstance(tool_result, dict):
                continue
            _append_tool_name(tool_result.get("tool_name", "") or tool_result.get("name", ""))
        for tool_call in reversed(msg.get("tool_calls", []) or []):
            if not isinstance(tool_call, dict):
                continue
            _append_tool_name(tool_call.get("name", "") or tool_call.get("tool_name", ""))
        for summary in reversed(msg.get("tool_call_summaries", []) or []):
            if not isinstance(summary, dict):
                continue
            _append_tool_name(summary.get("name", "") or summary.get("tool_name", ""))
    return recent_tool_names


def _iter_transcript_tool_results(
    message: dict[str, Any],
) -> Iterator[tuple[str, Any]]:
    """Yield real tool results from either persisted transcript representation.

    Session history can preserve a tool return as a standalone ``role=tool``
    message or as an entry in an assistant message's ``tool_results`` list.
    Both forms are produced by the runtime and carry equivalent provenance, so
    trace-bound workflow handling must consume them identically.
    """

    def _normalized_content(value: Any) -> Any:
        """Restore the object envelope emitted by JSON-string tool adapters."""
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text.startswith("{"):
            return value
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            return value
        return parsed if isinstance(parsed, dict) else value

    role = str(message.get("role", "") or "").strip().lower()
    if role in {"tool", "toolresult", "tool_result"}:
        tool_name = str(message.get("tool_name", "") or message.get("name", "")).strip()
        yield tool_name, _normalized_content(message.get("content"))

    tool_results = message.get("tool_results", []) or []
    if not isinstance(tool_results, list):
        return
    for result in tool_results:
        if not isinstance(result, dict):
            continue
        tool_name = str(result.get("tool_name", "") or result.get("name", "")).strip()
        yield tool_name, _normalized_content(result.get("content"))


def _infer_active_skill_from_transcript(
    *,
    message_history: list[dict[str, Any]],
    md_skills_snapshot: list[dict[str, Any]],
    provider_instances: Any = None,
    max_scan: int = 20,
) -> Optional[str]:
    """Scan recent transcript tool calls to infer the currently active md skill.

    Returns the qualified name of the Markdown skill whose declared tools
    appear most recently in the conversation. The capability selector receives
    this as a non-binding active-workflow candidate; the model still decides
    whether to continue it, switch capabilities, or use ordinary conversation.
    """
    if not message_history or not md_skills_snapshot:
        return None

    recent_tool_names = _recent_tool_names_from_transcript(
        message_history=message_history,
        max_scan=max_scan,
    )

    if not recent_tool_names:
        return None

    standalone_md_skills = [
        skill
        for skill in md_skills_snapshot
        if not _md_skill_snapshot_has_provider_binding(
            skill,
            provider_instances=provider_instances,
        )
    ]
    skill_tool_index = _build_md_skill_tool_index(md_skills_snapshot=standalone_md_skills)
    if not skill_tool_index:
        return None

    # Pick the skill whose declared tools match the most-recent transcript tool
    for tool_name in recent_tool_names:
        for qname, declared_tools in skill_tool_index.items():
            if tool_name in declared_tools:
                return qname

    return None


def _infer_active_provider_skill_from_transcript(
    *,
    message_history: list[dict[str, Any]],
    capability_index: list[dict[str, Any]],
    active_provider_name: str = "",
    active_provider_names: Optional[list[str]] = None,
    max_scan: int = 20,
) -> Optional[str]:
    """Infer the active provider-name.skill target from recent provider tool calls."""
    provider_entries = [
        entry
        for entry in capability_index
        if isinstance(entry, dict)
        and _normalize_text(entry.get("kind", "")).lower() == "provider_skill"
    ]
    if not message_history or not provider_entries:
        return None

    recent_tool_names = _recent_tool_names_from_transcript(
        message_history=message_history,
        max_scan=max_scan,
    )
    if not recent_tool_names:
        return None

    skill_tool_index = _build_md_skill_tool_index(md_skills_snapshot=provider_entries)
    if not skill_tool_index:
        return None

    provider_prefixes = []
    for raw_name in [active_provider_name, *(active_provider_names or [])]:
        provider_name = _normalize_text(raw_name).lower()
        if provider_name and provider_name not in provider_prefixes:
            provider_prefixes.append(provider_name)
    for tool_name in recent_tool_names:
        matches = [
            skill_name
            for skill_name, declared_tools in skill_tool_index.items()
            if tool_name in declared_tools
        ]
        if not matches:
            continue
        for provider_prefix in provider_prefixes:
            for skill_name in matches:
                if skill_name.startswith(f"{provider_prefix}."):
                    return skill_name
        if len(matches) == 1:
            return matches[0]
    return None


def _split_provider_instance_ref(value: Any) -> tuple[str, str]:
    normalized = _normalize_text(value)
    if "." not in normalized:
        return "", ""
    provider_type, instance_name = normalized.split(".", 1)
    return provider_type.strip(), instance_name.strip()


def _provider_instance_bucket(
    provider_instances: dict[str, Any],
    provider_type: str,
) -> tuple[str, dict[str, dict[str, Any]]]:
    normalized = _normalize_text(provider_type)
    if not normalized:
        return "", {}
    for key in (normalized, normalized.lower()):
        bucket = provider_instances.get(key)
        if isinstance(bucket, dict):
            return str(key), {
                str(name): dict(config)
                for name, config in bucket.items()
                if str(name or "").strip() and isinstance(config, dict)
            }
    for key, bucket in provider_instances.items():
        if str(key or "").strip().lower() != normalized.lower() or not isinstance(bucket, dict):
            continue
        return str(key), {
            str(name): dict(config)
            for name, config in bucket.items()
            if str(name or "").strip() and isinstance(config, dict)
        }
    return normalized, {}


def _apply_direct_provider_instance(
    *,
    extra: dict[str, Any],
    provider_type: str,
    instance_name: str,
    instance_config: dict[str, Any],
) -> None:
    instance = dict(instance_config)
    instance["provider_type"] = provider_type
    instance["instance_name"] = instance_name
    extra["provider_type"] = provider_type
    extra["provider_instance_name"] = instance_name
    extra["provider_instance"] = instance


def apply_provider_instance_selection_policy(
    *,
    deps: SkillDeps,
    intent_plan: ToolIntentPlan | None,
) -> tuple[ToolIntentPlan | None, dict[str, Any]]:
    """Apply instance-level routing targets to request extras before tool projection."""
    trace: dict[str, Any] = {
        "enabled": False,
        "selected_provider_instances": [],
        "target_provider_types": [],
    }
    if intent_plan is None or not isinstance(getattr(deps, "extra", None), dict):
        return intent_plan, trace

    extra = deps.extra
    provider_instances = extra.get("provider_instances")
    if not isinstance(provider_instances, dict) or not provider_instances:
        return intent_plan, trace

    target_refs: list[tuple[str, str, str, dict[str, Any]]] = []
    provider_types = [
        _normalize_text(item).lower()
        for item in (intent_plan.target_provider_types or [])
        if _normalize_text(item)
    ]

    for raw_ref in intent_plan.target_provider_instances or []:
        raw_provider_type, instance_name = _split_provider_instance_ref(raw_ref)
        provider_type, bucket = _provider_instance_bucket(provider_instances, raw_provider_type)
        if not provider_type or not instance_name or instance_name not in bucket:
            continue
        target_refs.append(
            (
                provider_type,
                instance_name,
                f"{provider_type}.{instance_name}",
                bucket[instance_name],
            )
        )
        if provider_type.lower() not in provider_types:
            provider_types.append(provider_type.lower())

    if not target_refs:
        return intent_plan, trace

    selections = extra.setdefault(PROVIDER_INSTANCE_SELECTIONS_KEY, {})
    if not isinstance(selections, dict):
        selections = {}
        extra[PROVIDER_INSTANCE_SELECTIONS_KEY] = selections
    for provider_type, instance_name, _, instance_config in target_refs:
        selections[provider_type] = instance_name
        selections[provider_type.lower()] = instance_name
        if len(target_refs) == 1:
            _apply_direct_provider_instance(
                extra=extra,
                provider_type=provider_type,
                instance_name=instance_name,
                instance_config=instance_config,
            )

    selected_refs = [ref for _, _, ref, _ in target_refs]
    updated_plan = intent_plan.model_copy(
        update={
            "target_provider_instances": selected_refs,
            "target_provider_types": provider_types,
        }
    )
    trace.update(
        {
            "enabled": True,
            "selected_provider_instances": selected_refs,
            "target_provider_types": provider_types,
        }
    )
    return updated_plan, trace


async def persist_provider_instance_targets_from_intent_plan(
    *,
    deps: SkillDeps,
    intent_plan: ToolIntentPlan | None,
) -> list[str]:
    """Persist provider instances fixed by a provider-skill routing plan."""
    if intent_plan is None:
        return []

    persisted_refs: list[str] = []
    for raw_ref in intent_plan.target_provider_instances or []:
        provider_type, instance_name = _split_provider_instance_ref(raw_ref)
        if not provider_type or not instance_name:
            continue
        await persist_provider_instance_selection(deps, provider_type, instance_name)
        persisted_refs.append(f"{provider_type}.{instance_name}")
    return persisted_refs


def _active_provider_instance_names_from_extra(extra: dict[str, Any]) -> list[str]:
    """Return provider instance names already fixed in the current session/run scope."""
    names: list[str] = []
    direct_instance_name = _normalize_text(extra.get("provider_instance_name"))
    if direct_instance_name:
        names.append(direct_instance_name)

    selections = extra.get(PROVIDER_INSTANCE_SELECTIONS_KEY)
    if isinstance(selections, dict):
        for instance_name in selections.values():
            normalized_instance_name = _normalize_text(instance_name)
            if normalized_instance_name:
                names.append(normalized_instance_name)
    return unique_capability_values(names)


def _artifact_classes_for_entry(entry: dict[str, Any]) -> set[str]:
    return {
        f"artifact:{str(item).strip().lower()}"
        for item in (entry.get("artifact_types", []) or [])
        if str(item).strip()
    }


def _match_selected_md_skill_entry(
    *,
    entry: dict[str, Any],
    selected_capability_ids: set[str],
    target_provider_instances: set[str],
    target_provider_skill_names: set[str],
    target_skill_names: set[str],
    target_tool_names: set[str],
    target_capability_classes: set[str],
) -> bool:
    kind = _normalize_text(entry.get("kind", "")).lower()
    capability_id = _normalize_text(entry.get("capability_id", "")).lower()
    name = _normalize_text(entry.get("name", "")).lower()
    entry_provider_instances = {
        _normalize_text(item).lower()
        for item in (entry.get("target_provider_instances", []) or [])
        if _normalize_text(item)
    }
    entry_target_provider_skill_names = {
        _normalize_text(item).lower()
        for item in (entry.get("target_provider_skill_names", []) or [])
        if _normalize_text(item)
    }
    qualified_skill_name = _normalize_text(entry.get("qualified_skill_name", "")).lower()
    skill_name = _normalize_text(entry.get("skill_name", "")).lower()
    entry_target_skill_names = {
        _normalize_text(item).lower()
        for item in (entry.get("target_skill_names", []) or [])
        if _normalize_text(item)
    }
    declared_tool_names = {
        _normalize_text(item).lower()
        for item in (entry.get("declared_tool_names", []) or [])
        if _normalize_text(item)
    }
    artifact_classes = _artifact_classes_for_entry(entry)

    if kind == "provider_skill":
        if not entry_provider_instances.intersection(target_provider_instances):
            return False
        if capability_id and capability_id in selected_capability_ids:
            return True
        if name and name in target_provider_skill_names:
            return True
        if entry_target_provider_skill_names and entry_target_provider_skill_names.intersection(
            target_provider_skill_names
        ):
            return True
        return False
    if capability_id and capability_id in selected_capability_ids:
        return True
    if name and name in target_skill_names:
        return True
    if qualified_skill_name and qualified_skill_name in target_skill_names:
        return True
    if skill_name and skill_name in target_skill_names:
        return True
    if entry_target_skill_names and entry_target_skill_names.intersection(target_skill_names):
        return True
    if declared_tool_names and declared_tool_names.intersection(target_tool_names):
        return True
    if artifact_classes and artifact_classes.intersection(target_capability_classes):
        return True
    return False


def _rank_selected_md_skill_entry(
    *,
    entry: dict[str, Any],
    original_index: int,
    selected_capability_ids: set[str],
    target_provider_skill_order: dict[str, int],
    target_skill_order: dict[str, int],
    target_tool_order: dict[str, int],
    target_capability_classes: set[str],
) -> tuple[int, int, int, int, int, int, int]:
    capability_id = _normalize_text(entry.get("capability_id", "")).lower()
    name = _normalize_text(entry.get("name", "")).lower()
    qualified_skill_name = _normalize_text(entry.get("qualified_skill_name", "")).lower()
    skill_name = _normalize_text(entry.get("skill_name", "")).lower()
    entry_target_skill_names = [
        _normalize_text(item).lower()
        for item in (entry.get("target_skill_names", []) or [])
        if _normalize_text(item)
    ]
    entry_target_provider_skill_names = [
        _normalize_text(item).lower()
        for item in (entry.get("target_provider_skill_names", []) or [])
        if _normalize_text(item)
    ]
    declared_tool_names = [
        _normalize_text(item).lower()
        for item in (entry.get("declared_tool_names", []) or [])
        if _normalize_text(item)
    ]
    artifact_classes = _artifact_classes_for_entry(entry)

    capability_rank = 0 if capability_id and capability_id in selected_capability_ids else 1
    standard_skill_rank = 1 if bool(entry.get("declares_executable_tools")) else 0
    provider_skill_rank = min(
        (
            target_provider_skill_order.get(candidate, len(target_provider_skill_order) + 1)
            for candidate in [name, *entry_target_provider_skill_names]
            if candidate
        ),
        default=len(target_provider_skill_order) + 1,
    )
    skill_rank = min(
        (
            target_skill_order.get(candidate, len(target_skill_order) + 1)
            for candidate in [name, qualified_skill_name, skill_name, *entry_target_skill_names]
            if candidate
        ),
        default=len(target_skill_order) + 1,
    )
    tool_rank = min(
        (target_tool_order.get(item, len(target_tool_order) + 1) for item in declared_tool_names),
        default=len(target_tool_order) + 1,
    )
    artifact_rank = (
        0
        if artifact_classes and artifact_classes.intersection(target_capability_classes)
        else 1
    )
    return (
        capability_rank,
        standard_skill_rank,
        provider_skill_rank,
        skill_rank,
        tool_rank,
        artifact_rank,
        original_index,
    )


def _load_target_md_skill_full_instructions(
    *,
    file_path: str,
) -> str:
    """Load selected SKILL.md instructions for execution-stage prompting."""
    normalized_path = _normalize_text(file_path)
    if not normalized_path:
        return ""

    try:
        text = Path(normalized_path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""

    text = re.sub(r"^---\s.*?---\s*", "", text, count=1, flags=re.DOTALL).strip()
    return text


def resolve_selected_md_skill_target(
    *,
    agent: Any,
    deps: SkillDeps,
    intent_plan: ToolIntentPlan | None,
    max_file_bytes: int,
) -> Optional[dict[str, Any]]:
    """Resolve the selected markdown skill for stage-two prompt expansion."""
    if intent_plan is None:
        return None

    capability_index = collect_capability_index_snapshot(agent=agent, deps=deps)
    if not capability_index:
        return None

    selected_capability_ids = {
        _normalize_text(item).lower()
        for item in selected_capability_ids_from_intent_plan(intent_plan)
        if _normalize_text(item)
    }
    target_provider_instances = {
        _normalize_text(item).lower()
        for item in (intent_plan.target_provider_instances or [])
        if _normalize_text(item)
    }
    target_provider_skill_names_ordered = [
        _normalize_text(item).lower()
        for item in (intent_plan.target_provider_skill_names or [])
        if _normalize_text(item)
    ]
    target_provider_skill_names = set(target_provider_skill_names_ordered)
    target_skill_names_ordered = [
        _normalize_text(item).lower()
        for item in (intent_plan.target_skill_names or [])
        if _normalize_text(item)
    ]
    target_skill_names = set(target_skill_names_ordered)
    target_tool_names_ordered = [
        _normalize_text(item).lower()
        for item in (intent_plan.target_tool_names or [])
        if _normalize_text(item)
    ]
    target_tool_names = set(target_tool_names_ordered)
    target_capability_classes = {
        _normalize_text(item).lower()
        for item in (intent_plan.target_capability_classes or [])
        if _normalize_text(item)
    }
    target_skill_order = {
        name: index
        for index, name in enumerate(target_skill_names_ordered)
    }
    target_provider_skill_order = {
        name: index
        for index, name in enumerate(target_provider_skill_names_ordered)
    }
    target_tool_order = {
        name: index
        for index, name in enumerate(target_tool_names_ordered)
    }

    matching_entries: list[tuple[tuple[int, int, int, int, int, int, int], dict[str, Any]]] = []
    for original_index, entry in enumerate(capability_index):
        if not isinstance(entry, dict):
            continue
        if _normalize_text(entry.get("kind", "")).lower() not in {"md_skill", "provider_skill"}:
            continue
        file_path = _normalize_text(entry.get("locator", ""))
        if not file_path:
            continue
        if not _match_selected_md_skill_entry(
            entry=entry,
            selected_capability_ids=selected_capability_ids,
            target_provider_instances=target_provider_instances,
            target_provider_skill_names=target_provider_skill_names,
            target_skill_names=target_skill_names,
            target_tool_names=target_tool_names,
            target_capability_classes=target_capability_classes,
        ):
            continue
        matching_entries.append(
            (
                _rank_selected_md_skill_entry(
                    entry=entry,
                    original_index=original_index,
                    selected_capability_ids=selected_capability_ids,
                    target_provider_skill_order=target_provider_skill_order,
                    target_skill_order=target_skill_order,
                    target_tool_order=target_tool_order,
                    target_capability_classes=target_capability_classes,
                ),
                entry,
            )
        )

    if not matching_entries:
        return None

    _, selected_entry = min(matching_entries, key=lambda item: item[0])
    file_path = _normalize_text(selected_entry.get("locator", ""))
    provider = _normalize_text(selected_entry.get("provider_type", ""))
    instructions = _load_target_md_skill_full_instructions(
        file_path=file_path,
    )
    return {
        "provider": provider,
        "provider_name": _normalize_text(selected_entry.get("provider_name", "")),
        "instance_name": _normalize_text(selected_entry.get("instance_name", "")),
        "provider_skill_name": _normalize_text(selected_entry.get("provider_skill_name", "")),
        "qualified_name": _normalize_text(
            selected_entry.get("qualified_skill_name") or selected_entry.get("name", "")
        ),
        "description": _normalize_text(selected_entry.get("description", "")),
        "artifact_types": list(selected_entry.get("artifact_types", []) or []),
        "file_path": file_path,
        "instructions": instructions,
    }


def enrich_target_md_skill_with_workflow_context(
    *,
    target_md_skill: Optional[dict[str, Any]],
    workflow_trace: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Attach current-turn workflow context to the selected markdown skill prompt."""
    if not isinstance(target_md_skill, dict):
        return target_md_skill
    enriched = dict(target_md_skill)
    if isinstance(workflow_trace, dict) and workflow_trace:
        enriched["workflow_context"] = dict(workflow_trace)
    return enriched


def _parse_target_md_skill_workflow_metadata(value: Any) -> Any:
    """Normalize runtime-only metadata into a compact prompt-safe structure."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            return text
    return str(value)


def _infer_active_request_trace_id(
    recent_history: list[dict[str, Any]],
    *,
    allowed_tool_names: Optional[set[str]] = None,
) -> Optional[str]:
    """Infer the active internal_request_trace_id from recent tool metadata.

    Scans message history in reverse to find the most recent tool result
    that carries an internal_request_trace_id in its _internal metadata.
    Returns the trace ID string or None if not found.
    """
    if not isinstance(recent_history, list):
        return None
    for message in reversed(recent_history):
        if not isinstance(message, dict):
            continue
        tool_results = list(_iter_transcript_tool_results(message))
        for tool_name, content in reversed(tool_results):
            if (
                allowed_tool_names is not None
                and tool_name.strip().lower() not in allowed_tool_names
            ):
                continue
            if not isinstance(content, dict):
                continue
            internal = _parse_target_md_skill_workflow_metadata(content.get("_internal"))
            trace_id = _extract_trace_id_from_metadata(internal)
            if trace_id:
                return trace_id
    return None


def _choice_prompt_has_causal_active_tool_result(
    message_history: list[dict[str, Any]],
    *,
    prompt_message_index: int,
    allowed_tool_names: set[str],
    active_trace_id: str,
    expected_provider_instance_refs: set[str],
) -> bool:
    """Bind a visible choice prompt to its immediately preceding workflow result."""

    if not 0 <= prompt_message_index < len(message_history):
        return False
    for message_index in range(prompt_message_index, -1, -1):
        message = message_history[message_index]
        if not isinstance(message, dict):
            continue
        results = list(_iter_transcript_tool_results(message))
        if results:
            tool_name, content = results[-1]
            normalized_name = str(tool_name or "").strip().casefold()
            if normalized_name not in allowed_tool_names or not isinstance(content, dict):
                return False
            internal = _parse_target_md_skill_workflow_metadata(content.get("_internal"))
            if _extract_trace_id_from_metadata(internal) != active_trace_id:
                return False
            observed_provider_refs = _extract_provider_instance_refs_from_metadata(internal)
            return (
                not expected_provider_instance_refs
                or observed_provider_refs == expected_provider_instance_refs
            )
        if message_index == prompt_message_index:
            continue
        role = str(message.get("role", "") or "").strip().lower()
        if role == "user":
            return False
        if role == "assistant" and str(message.get("content", "") or "").strip():
            return False
    return False


def _extract_trace_id_from_metadata(metadata: Any) -> Optional[str]:
    """Extract internal_request_trace_id from a parsed metadata value."""
    if isinstance(metadata, dict):
        trace_id = metadata.get("internal_request_trace_id")
        if isinstance(trace_id, str) and trace_id.strip():
            return trace_id.strip()
    elif isinstance(metadata, list):
        for item in metadata:
            if isinstance(item, dict):
                trace_id = item.get("internal_request_trace_id")
                if isinstance(trace_id, str) and trace_id.strip():
                    return trace_id.strip()
    return None


def _extract_provider_instance_refs_from_metadata(metadata: Any) -> set[str]:
    """Extract normalized Provider instance references from workflow metadata."""

    entries = metadata if isinstance(metadata, list) else [metadata]
    refs: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        provider_instance_ref = str(entry.get("provider_instance_ref", "") or "").strip()
        if provider_instance_ref:
            refs.add(provider_instance_ref.casefold())
    return refs


def _extract_workflow_candidate_items_from_metadata(
    metadata: Any,
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """Return the candidate container key and candidate items when metadata is a single list payload."""
    if isinstance(metadata, list) and all(isinstance(item, dict) for item in metadata):
        return "__root__", [dict(item) for item in metadata]
    if not isinstance(metadata, dict):
        return None, []

    list_keys = [
        key
        for key, value in metadata.items()
        if isinstance(value, list) and all(isinstance(item, dict) for item in value)
    ]
    if len(list_keys) != 1:
        return None, []
    key = list_keys[0]
    return key, [dict(item) for item in metadata.get(key, [])]


def _workflow_candidate_selection_tokens(item: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("id", "key", "code"):
        value = str(item.get(key) or "").strip()
        if value:
            tokens.add(value)
    return tokens


def _normalize_workflow_candidate_text(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return re.sub(r"\s+", " ", text)


def _workflow_candidate_mention_tokens(item: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("name", "label", "title", "displayName", "display_name"):
        token = _normalize_workflow_candidate_text(item.get(key))
        if len(token) >= 2 and not token.isdigit():
            tokens.add(token)
    return tokens


def _collect_explicit_selection_tokens(value: Any) -> set[str]:
    tokens: set[str] = set()
    if value is None:
        return tokens
    if isinstance(value, dict):
        for nested in value.values():
            tokens.update(_collect_explicit_selection_tokens(nested))
        return tokens
    if isinstance(value, list):
        for nested in value:
            tokens.update(_collect_explicit_selection_tokens(nested))
        return tokens
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return tokens
        if text[:1] in {"{", "["}:
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            else:
                tokens.update(_collect_explicit_selection_tokens(parsed))
                return tokens
        tokens.add(text)
        return tokens
    if isinstance(value, (int, float)):
        tokens.add(str(value))
        return tokens
    return tokens


def _narrow_target_md_skill_workflow_metadata(
    metadata: Any,
    *,
    following_messages: list[dict[str, Any]],
) -> Any:
    """Narrow candidate-list metadata to the explicitly selected item for active workflow context."""
    if not following_messages:
        return metadata

    container_key, candidates = _extract_workflow_candidate_items_from_metadata(metadata)
    if not container_key or len(candidates) <= 1:
        return metadata

    candidate_lookup: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        for token in _workflow_candidate_selection_tokens(candidate):
            candidate_lookup.setdefault(token, candidate)
    if not candidate_lookup:
        return metadata

    matched: list[dict[str, Any]] = []
    seen_signatures: set[str] = set()
    mention_candidates = [
        (candidate, _workflow_candidate_mention_tokens(candidate)) for candidate in candidates
    ]
    for message in following_messages:
        if str(message.get("role", "")).strip().lower() != "assistant":
            continue
        for call in message.get("tool_calls", []) or []:
            if not isinstance(call, dict):
                continue
            args = call.get("args", call.get("arguments"))
            for token in _collect_explicit_selection_tokens(args):
                candidate = candidate_lookup.get(token)
                if not candidate:
                    continue
                signature = json.dumps(candidate, ensure_ascii=False, sort_keys=True)
                if signature in seen_signatures:
                    continue
                seen_signatures.add(signature)
                matched.append(dict(candidate))
        normalized_content = _normalize_workflow_candidate_text(message.get("content"))
        if not normalized_content:
            continue
        for candidate, mention_tokens in mention_candidates:
            if not mention_tokens or not any(token in normalized_content for token in mention_tokens):
                continue
            signature = json.dumps(candidate, ensure_ascii=False, sort_keys=True)
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)
            matched.append(dict(candidate))

    if len(matched) != 1:
        return metadata
    if container_key == "__root__":
        return matched
    if not isinstance(metadata, dict):
        return metadata

    narrowed = dict(metadata)
    narrowed[container_key] = matched
    return narrowed


def _collect_same_flow_following_messages(
    *,
    recent_history: list[dict[str, Any]],
    start_index: int,
    entry_trace_id: Optional[str],
) -> list[dict[str, Any]]:
    if not isinstance(recent_history, list):
        return []
    following_messages: list[dict[str, Any]] = []
    for message in recent_history[start_index + 1 :]:
        if entry_trace_id and isinstance(message, dict):
            for _, content in _iter_transcript_tool_results(message):
                if not isinstance(content, dict) or "_internal" not in content:
                    continue
                parsed_metadata = _parse_target_md_skill_workflow_metadata(content.get("_internal"))
                following_trace_id = _extract_trace_id_from_metadata(parsed_metadata)
                if following_trace_id and following_trace_id != entry_trace_id:
                    return following_messages
        following_messages.append(message)
    return following_messages


def build_target_md_skill_workflow_context(
    *,
    recent_history: list[dict[str, Any]],
    active_trace_id: Optional[str] = None,
    max_entries: int = 6,
    max_chars: int = 12000,
    allow_legacy_fallback: bool = True,
) -> Optional[dict[str, Any]]:
    """Collect recent tool metadata for the current selected markdown skill only.

    When an active_trace_id is provided (or inferred from recent history),
    only metadata entries belonging to the same trace are collected.  This
    ensures that multiple request flow instances within the same session do
    not cross-contaminate each other's workflow context.

    If no trace ID is available (legacy providers), falls back to collecting
    all recent _internal metadata (backward compatible).
    """
    if not isinstance(recent_history, list) or not recent_history:
        return None

    # Determine the active trace ID
    resolved_trace_id: Optional[str] = None
    if isinstance(active_trace_id, str) and active_trace_id.strip():
        resolved_trace_id = active_trace_id.strip()
    else:
        resolved_trace_id = _infer_active_request_trace_id(recent_history)
    if not resolved_trace_id and not allow_legacy_fallback:
        return None

    safe_max_entries = max(1, int(max_entries or 0))
    safe_max_chars = max(512, int(max_chars or 0))
    same_trace_metadata: list[dict[str, Any]] = []
    same_trace_size = 0
    legacy_metadata: list[dict[str, Any]] = []
    legacy_size = 0
    stop_scan = False

    for message_index in range(len(recent_history) - 1, -1, -1):
        message = recent_history[message_index]
        if not isinstance(message, dict):
            continue
        tool_results = list(_iter_transcript_tool_results(message))
        for tool_name, content in reversed(tool_results):
            if not isinstance(content, dict) or "_internal" not in content:
                continue
            metadata = _parse_target_md_skill_workflow_metadata(content.get("_internal"))
            if metadata is None:
                continue

            # Filter by trace ID if one is active.
            entry_trace_id = _extract_trace_id_from_metadata(metadata)
            if resolved_trace_id and entry_trace_id and entry_trace_id != resolved_trace_id:
                continue

            metadata = _narrow_target_md_skill_workflow_metadata(
                metadata,
                following_messages=_collect_same_flow_following_messages(
                    recent_history=recent_history,
                    start_index=message_index,
                    entry_trace_id=entry_trace_id,
                ),
            )

            entry = {"tool_name": tool_name, "metadata": metadata}
            serialized_entry = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
            if len(serialized_entry) > safe_max_chars:
                logger.error(
                    "workflow_context_metadata_budget_exceeded "
                    "reason=single_entry_oversized tool_name=%s entry_chars=%d "
                    "accumulated_chars=0 max_chars=%d trace_id=%s",
                    tool_name or "<unknown>",
                    len(serialized_entry),
                    safe_max_chars,
                    entry_trace_id or resolved_trace_id or "<none>",
                )
                continue
            if resolved_trace_id:
                entry_trace_id = _extract_trace_id_from_metadata(metadata)
                if entry_trace_id == resolved_trace_id:
                    if same_trace_metadata and same_trace_size + len(serialized_entry) > safe_max_chars:
                        logger.error(
                            "workflow_context_metadata_budget_exceeded "
                            "reason=aggregate_limit tool_name=%s entry_chars=%d "
                            "accumulated_chars=%d max_chars=%d trace_id=%s",
                            tool_name or "<unknown>",
                            len(serialized_entry),
                            same_trace_size,
                            safe_max_chars,
                            resolved_trace_id,
                        )
                        stop_scan = True
                        break
                    same_trace_metadata.append(entry)
                    same_trace_size += len(serialized_entry)
                    if len(same_trace_metadata) >= safe_max_entries:
                        stop_scan = True
                        break
                    continue
                if entry_trace_id:
                    continue
                if legacy_metadata and legacy_size + len(serialized_entry) > safe_max_chars:
                    logger.error(
                        "workflow_context_metadata_budget_exceeded "
                        "reason=aggregate_limit tool_name=%s entry_chars=%d "
                        "accumulated_chars=%d max_chars=%d trace_id=%s",
                        tool_name or "<unknown>",
                        len(serialized_entry),
                        legacy_size,
                        safe_max_chars,
                        resolved_trace_id,
                    )
                    continue
                if len(legacy_metadata) >= safe_max_entries:
                    continue
                legacy_metadata.append(entry)
                legacy_size += len(serialized_entry)
                continue
            if legacy_metadata and legacy_size + len(serialized_entry) > safe_max_chars:
                logger.error(
                    "workflow_context_metadata_budget_exceeded "
                    "reason=aggregate_limit tool_name=%s entry_chars=%d "
                    "accumulated_chars=%d max_chars=%d trace_id=<none>",
                    tool_name or "<unknown>",
                    len(serialized_entry),
                    legacy_size,
                    safe_max_chars,
                )
                stop_scan = True
                break
            legacy_metadata.append(entry)
            legacy_size += len(serialized_entry)
            if len(legacy_metadata) >= safe_max_entries:
                stop_scan = True
                break
        if stop_scan:
            break

    recent_tool_metadata = (
        same_trace_metadata
        if same_trace_metadata
        else (legacy_metadata if allow_legacy_fallback else [])
    )
    if not recent_tool_metadata:
        return None

    recent_tool_metadata.reverse()
    result: dict[str, Any] = {"recent_tool_metadata": recent_tool_metadata}
    if resolved_trace_id:
        result["internal_request_trace_id"] = resolved_trace_id
    return result


def _workflow_context_matches_provider_instances(
    workflow_context: dict[str, Any],
    intent_plan: ToolIntentPlan,
) -> bool:
    """Require traced Provider workflow state to match its authorized instance."""

    expected_refs = {
        str(item or "").strip().casefold()
        for item in intent_plan.target_provider_instances or []
        if str(item or "").strip()
    }
    if not expected_refs:
        return True
    observed_refs: set[str] = set()
    for entry in workflow_context.get("recent_tool_metadata", []) or []:
        if not isinstance(entry, dict):
            continue
        metadata = entry.get("metadata")
        if not isinstance(metadata, dict):
            continue
        provider_instance_ref = str(
            metadata.get("provider_instance_ref", "") or ""
        ).strip()
        if provider_instance_ref:
            observed_refs.add(provider_instance_ref.casefold())
    return bool(observed_refs) and observed_refs == expected_refs


def prune_auto_selected_provider_instance_tools(
    *,
    available_tools: list[dict[str, Any]],
    deps: Optional[SkillDeps],
    intent_plan: ToolIntentPlan | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Remove provider-selector tools once the provider instance is fixed."""
    trace: dict[str, Any] = {
        "enabled": False,
        "removed_tools": [],
        "target_provider_instances": [],
        "target_provider_types": [],
        "auto_selected_provider_types": [],
        "explicit_selected_provider_types": [],
        "explicit_selected_instances": [],
    }
    if not available_tools:
        return list(available_tools or []), trace
    if deps is None or not isinstance(getattr(deps, "extra", None), dict):
        return list(available_tools), trace

    extra = deps.extra
    provider_instances = extra.get("provider_instances")
    if not isinstance(provider_instances, dict) or not provider_instances:
        return list(available_tools), trace

    explicit_selected_provider_types: list[str] = []
    explicit_selected_instances: list[str] = []
    target_provider_instances: list[str] = []
    selected_capability = extra.get(SELECTED_CAPABILITY_KEY)
    if isinstance(selected_capability, dict):
        selected_provider_type, selected_instance_name = selected_capability_provider_instance_ref(
            selected_capability
        )
        selected_provider_type = selected_provider_type.lower()
        if selected_provider_type and selected_instance_name:
            explicit_selected_provider_types.append(selected_provider_type)
            explicit_selected_instances.append(selected_instance_name)

    target_provider_types: list[str] = []
    if intent_plan is not None:
        for item in (intent_plan.target_provider_instances or []):
            provider_type, instance_name = _split_provider_instance_ref(item)
            provider_type = provider_type.strip().lower()
            if not provider_type or not instance_name:
                continue
            target_provider_instances.append(f"{provider_type}.{instance_name}")
            if provider_type not in target_provider_types:
                target_provider_types.append(provider_type)
            if provider_type not in explicit_selected_provider_types:
                explicit_selected_provider_types.append(provider_type)
                explicit_selected_instances.append(instance_name)
        for item in (intent_plan.target_provider_types or []):
            provider_type = str(item or "").strip().lower()
            if provider_type and provider_type not in target_provider_types:
                target_provider_types.append(provider_type)

    for provider_type in explicit_selected_provider_types:
        if provider_type not in target_provider_types:
            target_provider_types.append(provider_type)

    if not target_provider_types:
        selected_provider_type = ""
        provider_instance = extra.get("provider_instance")
        if isinstance(provider_instance, dict):
            selected_provider_type = str(
                provider_instance.get("provider_type", "") or ""
            ).strip().lower()
        if not selected_provider_type:
            selected_provider_type = str(extra.get("provider_type", "") or "").strip().lower()
        if selected_provider_type:
            target_provider_types.append(selected_provider_type)
        selected_instance_name = str(extra.get("provider_instance_name", "") or "").strip()
        if selected_provider_type and selected_instance_name:
            explicit_selected_provider_types.append(selected_provider_type)
            explicit_selected_instances.append(selected_instance_name)

    auto_selected_provider_types = [
        provider_type
        for provider_type in target_provider_types
        if (
            isinstance(provider_instances.get(provider_type), dict)
            and len(provider_instances.get(provider_type) or {}) == 1
        )
    ]
    prune_provider_types = set(auto_selected_provider_types)
    prune_provider_types.update(explicit_selected_provider_types)
    if not prune_provider_types:
        return list(available_tools), trace

    filtered_tools: list[dict[str, Any]] = []
    removed_tools: list[str] = []
    for tool in available_tools:
        if not isinstance(tool, dict):
            continue
        normalized_group_ids = {
            str(group_id or "").strip().lower()
            for group_id in (tool.get("group_ids", []) or [])
            if str(group_id or "").strip()
        }
        capability_class = str(tool.get("capability_class", "") or "").strip().lower()
        is_provider_selector = bool(tool.get("coordination_only")) and (
            "group:providers" in normalized_group_ids or capability_class == "provider:generic"
        )
        tool_name = str(tool.get("name", "") or "").strip()
        if is_provider_selector:
            removed_tools.append(tool_name or "<unnamed>")
            continue
        filtered_tools.append(dict(tool))

    trace.update(
        {
            "enabled": bool(removed_tools),
            "removed_tools": removed_tools,
            "target_provider_instances": target_provider_instances,
            "target_provider_types": list(target_provider_types),
            "auto_selected_provider_types": auto_selected_provider_types,
            "explicit_selected_provider_types": explicit_selected_provider_types,
            "explicit_selected_instances": explicit_selected_instances,
        }
    )
    if not removed_tools:
        return list(available_tools), trace
    return filtered_tools, trace


def _target_md_skill_declares_tools(
    *,
    target_md_skill: dict[str, Any],
    md_skills_snapshot: list[dict[str, Any]],
) -> bool:
    """Return whether the selected markdown skill already registers executable tools."""
    qname = _normalize_text(target_md_skill.get("qualified_name")).lower()
    if not qname:
        return False
    for skill in md_skills_snapshot or []:
        if not isinstance(skill, dict):
            continue
        skill_qname = _normalize_text(
            skill.get("qualified_name") or skill.get("name")
        ).lower()
        if skill_qname != qname:
            continue
        metadata = skill.get("metadata")
        if not isinstance(metadata, dict):
            return False
        if _normalize_text(metadata.get("tool_name")) and _normalize_text(
            metadata.get("entrypoint")
        ):
            return True
        ids: set[str] = set()
        for key in metadata.keys():
            key_text = str(key or "")
            if key_text.startswith("tool_") and key_text.endswith("_name"):
                ids.add(key_text[len("tool_") : -len("_name")])
            elif key_text.startswith("tool_") and key_text.endswith("_entrypoint"):
                ids.add(key_text[len("tool_") : -len("_entrypoint")])
        for tool_id in ids:
            if _normalize_text(metadata.get(f"tool_{tool_id}_name")) and _normalize_text(
                metadata.get(f"tool_{tool_id}_entrypoint")
            ):
                return True
        return False
    return False


def _target_md_skill_is_provider_bound(
    *,
    target_md_skill: dict[str, Any],
    md_skills_snapshot: list[dict[str, Any]],
) -> bool:
    """Return whether this selected Skill needs Provider tool execution.

    A matching, registered ``execution: standard`` Skill keeps its Provider
    ownership but uses the standard local runtime, so it may receive the
    standard runtime tools. Only the exact selected snapshot can make that
    execution-mode decision.
    """
    provider = _normalize_text(target_md_skill.get("provider"))
    qname = _normalize_text(target_md_skill.get("qualified_name")).lower()
    if qname:
        for skill in md_skills_snapshot or []:
            if not isinstance(skill, dict):
                continue
            skill_qname = _normalize_text(
                skill.get("qualified_name") or skill.get("name")
            ).lower()
            if skill_qname != qname:
                continue
            metadata = skill.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            execution = _normalize_text(metadata.get("execution")).lower()
            if execution == "standard":
                return False
            return bool(
                provider
                or _normalize_text(metadata.get("provider_type"))
                or _normalize_text(skill.get("provider"))
            )
    return bool(provider)


def inject_standard_skill_runtime_tools(
    *,
    available_tools: list[dict[str, Any]],
    deps: SkillDeps,
    target_md_skill: dict[str, Any] | None,
    execution_allowed: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None]:
    """Append internal runtime helpers for docs-only standard markdown skills.

    Provider-bound skills and skills that declare AtlasClaw executable metadata
    use their own registered tools. The internal runtime is reserved for
    selected standard markdown skills that otherwise only provide instructions.
    When execution is not authorized, instructions remain available but no
    internal runtime helper is exposed.
    """
    trace: dict[str, Any] = {
        "enabled": False,
        "reason": "no_target_md_skill",
        "tool_names": [],
    }
    if not execution_allowed:
        trace["reason"] = "execution_not_authorized"
        if isinstance(getattr(deps, "extra", None), dict):
            deps.extra.pop("standard_skill_runtime_enabled", None)
            deps.extra.pop("standard_skill_runtime_tools_visible", None)
        return list(available_tools or []), trace, target_md_skill
    if not isinstance(target_md_skill, dict):
        if isinstance(getattr(deps, "extra", None), dict):
            deps.extra.pop("standard_skill_runtime_enabled", None)
            deps.extra.pop("standard_skill_runtime_tools_visible", None)
        return list(available_tools or []), trace, target_md_skill

    extra = deps.extra if isinstance(getattr(deps, "extra", None), dict) else {}
    md_skills_snapshot = extra.get("md_skills_snapshot")
    if not isinstance(md_skills_snapshot, list):
        md_skills_snapshot = []
    if _target_md_skill_is_provider_bound(
        target_md_skill=target_md_skill,
        md_skills_snapshot=md_skills_snapshot,
    ):
        trace["reason"] = "target_skill_provider_bound"
        extra.pop("standard_skill_runtime_enabled", None)
        extra.pop("standard_skill_runtime_tools_visible", None)
        return list(available_tools or []), trace, target_md_skill
    if _target_md_skill_declares_tools(
        target_md_skill=target_md_skill,
        md_skills_snapshot=md_skills_snapshot,
    ):
        trace["reason"] = "target_skill_has_executable_tool"
        extra.pop("standard_skill_runtime_enabled", None)
        extra.pop("standard_skill_runtime_tools_visible", None)
        return list(available_tools or []), trace, target_md_skill

    runtime_tools = extra.get("internal_runtime_tools_snapshot")
    if not isinstance(runtime_tools, list) or not runtime_tools:
        trace["reason"] = "internal_runtime_tools_unavailable"
        extra.pop("standard_skill_runtime_enabled", None)
        extra.pop("standard_skill_runtime_tools_visible", None)
        return list(available_tools or []), trace, target_md_skill

    existing = {
        str(tool.get("name", "") or "").strip()
        for tool in (available_tools or [])
        if isinstance(tool, dict)
    }
    result = list(available_tools or [])
    added: list[str] = []
    for tool in runtime_tools:
        if not isinstance(tool, dict):
            continue
        tool_name = _normalize_text(tool.get("name"))
        if not tool_name or tool_name in existing:
            continue
        result.append(dict(tool))
        existing.add(tool_name)
        added.append(tool_name)

    if not added:
        trace["reason"] = "internal_runtime_tools_already_present"
        return result, trace, target_md_skill

    enriched_target = dict(target_md_skill)
    enriched_target["standard_runtime_enabled"] = True
    enriched_target["standard_runtime_tool_names"] = list(added)
    extra["standard_skill_runtime_enabled"] = True
    extra["standard_skill_runtime_tools_visible"] = True
    extra["target_md_skill"] = dict(enriched_target)
    trace.update(
        {
            "enabled": True,
            "reason": "target_standard_skill_selected",
            "tool_names": list(added),
        }
    )
    return result, trace, enriched_target




class RunnerExecutionPreparePhaseMixin:
    """Prepare routing, prompt context, and projected tools before model execution."""

    async def _run_prepare_phase(self, *, state: dict[str, Any], _log_step: Any) -> AsyncIterator[StreamEvent]:
        """Prepare runtime/session/prompt/tool-gate phase before model loop."""
        session_key = state.get("session_key")
        user_message = state.get("user_message")
        deps = state.get("deps")
        max_tool_calls = state.get("max_tool_calls")
        timeout_seconds = state.get("timeout_seconds")
        _token_failover_attempt = state.get("_token_failover_attempt")
        _emit_lifecycle_bounds = state.get("_emit_lifecycle_bounds")
        start_time = state.get("start_time")
        tool_calls_count = state.get("tool_calls_count")
        compaction_applied = state.get("compaction_applied")
        thinking_emitter = state.get("thinking_emitter")
        persist_override_messages = state.get("persist_override_messages")
        persist_override_base_len = state.get("persist_override_base_len")
        runtime_agent = state.get("runtime_agent")
        selected_token_id = state.get("selected_token_id")
        release_slot = state.get("release_slot")
        extra = state.get("extra")
        run_id = state.get("run_id")
        run_failed = state.get("run_failed")
        message_history = state.get("message_history")
        system_prompt = state.get("system_prompt")
        final_assistant = state.get("final_assistant")
        context_history_for_hooks = state.get("context_history_for_hooks")
        tool_call_summaries = state.get("tool_call_summaries")
        session_title = state.get("session_title")
        buffered_assistant_events = state.get("buffered_assistant_events")
        assistant_output_streamed = state.get("assistant_output_streamed")
        tool_request_message = state.get("tool_request_message")
        model_user_message = state.get("model_user_message") or user_message
        tool_intent_plan = state.get("tool_intent_plan")
        tool_gate_decision = state.get("tool_gate_decision")
        tool_match_result = state.get("tool_match_result")
        current_model_attempt = state.get("current_model_attempt")
        current_attempt_started_at = state.get("current_attempt_started_at")
        current_attempt_has_text = state.get("current_attempt_has_text")
        current_attempt_has_tool = state.get("current_attempt_has_tool")
        reasoning_retry_count = state.get("reasoning_retry_count")
        run_output_start_index = state.get("run_output_start_index")
        tool_execution_required = state.get("tool_execution_required")
        reasoning_retry_limit = state.get("reasoning_retry_limit")
        model_stream_timed_out = state.get("model_stream_timed_out")
        model_timeout_error_message = state.get("model_timeout_error_message")
        runtime_context_window_info = state.get("runtime_context_window_info")
        runtime_context_guard = state.get("runtime_context_guard")
        runtime_context_window = state.get("runtime_context_window")
        session_manager = state.get("session_manager")
        session = state.get("session")
        transcript = state.get("transcript")
        all_available_tools = state.get("all_available_tools")
        tool_groups_snapshot = state.get("tool_groups_snapshot")
        available_tools = state.get("available_tools")
        toolset_filter_trace = state.get("toolset_filter_trace")
        tool_projection_trace = state.get("tool_projection_trace")
        used_toolset_fallback = state.get("used_toolset_fallback")
        metadata_candidates = state.get("metadata_candidates")
        ranking_trace = state.get("ranking_trace")
        artifact_goal = state.get("artifact_goal")
        selector_elapsed_ms = state.get("selector_elapsed_ms") or 0
        selector_outcome = state.get("selector_outcome") or ""
        selector_attempted = bool(state.get("selector_attempted"))
        capability_selector_failed = bool(state.get("selector_failed"))
        runtime_message_history = state.get("runtime_message_history")
        session_message_history = state.get("session_message_history")
        runtime_base_history_len = state.get("runtime_base_history_len")
        persist_run_output_start_index = state.get("persist_run_output_start_index")
        prompt_mode = state.get("prompt_mode") or ""
        conversation_turn_plan = state.get("conversation_turn_plan")
        try:
            if _emit_lifecycle_bounds:
                yield StreamEvent.lifecycle_start()
            _log_step("lifecycle_start")
            yield StreamEvent.runtime_update(
                "reasoning",
                "Starting response analysis.",
                metadata={"phase": "start", "attempt": 0, "elapsed": 0.0},
            )

            runtime_agent, selected_token_id, release_slot = await self._resolve_runtime_agent(
                session_key,
                deps,
                for_planning=True,
            )
            coordinator_agent = runtime_agent
            coordinator_selection = (
                deps.extra.get("_current_binding_selection")
                if isinstance(deps.extra, dict)
                else None
            )
            coordinator_token_id = selected_token_id
            if isinstance(deps.extra, dict):
                deps.extra["_coordinator_token_id"] = coordinator_token_id
                coordinator_token = getattr(coordinator_selection, "token", None)
                if coordinator_token is None and coordinator_token_id and self.token_policy is not None:
                    coordinator_token = self.token_policy.token_pool.tokens.get(coordinator_token_id)
                if coordinator_token is not None:
                    deps.extra["_coordinator_model_metadata"] = {
                        "provider": str(getattr(coordinator_token, "provider", "") or ""),
                        "model": str(getattr(coordinator_token, "model", "") or ""),
                        "base_url": str(getattr(coordinator_token, "base_url", "") or ""),
                    }
                else:
                    deps.extra.pop("_coordinator_model_metadata", None)
            logger.warning(
                "runtime token resolved: session=%s selected_token_id=%s managed_tokens=%s",
                session_key,
                selected_token_id,
                len(self.token_policy.token_pool.tokens) if self.token_policy is not None else 0,
            )
            runtime_context_window_info = self._resolve_runtime_context_window_info(selected_token_id, deps)
            runtime_context_guard = evaluate_context_window_guard(
                tokens=runtime_context_window_info.tokens,
                source=runtime_context_window_info.source,
            )
            runtime_context_window = runtime_context_guard.tokens
            _log_step(
                "context_guard_evaluated",
                tokens=runtime_context_guard.tokens,
                source=runtime_context_guard.source,
                should_warn=runtime_context_guard.should_warn,
                should_block=runtime_context_guard.should_block,
            )
            if runtime_context_guard.should_warn and self.model_binding_resolver is None:
                yield StreamEvent.runtime_update(
                    "warning",
                    (
                        "Model context window is below the warning threshold. "
                        f"tokens={runtime_context_guard.tokens}, source={runtime_context_guard.source}"
                    ),
                    metadata={
                        "phase": "context_guard",
                        "tokens": runtime_context_guard.tokens,
                        "source": runtime_context_guard.source,
                        "guard": "warn",
                        "elapsed": round(time.monotonic() - start_time, 1),
                    },
                )
            if runtime_context_guard.should_block and self.model_binding_resolver is None:
                failure_message = (
                    "Model context window is below the minimum safety threshold. "
                    f"tokens={runtime_context_guard.tokens}, source={runtime_context_guard.source}"
                )
                run_failed = True
                await self.runtime_events.trigger_llm_failed(
                    session_key=session_key,
                    run_id=run_id,
                    error=failure_message,
                )
                await self.runtime_events.trigger_run_failed(
                    session_key=session_key,
                    run_id=run_id,
                    error=failure_message,
                )
                yield StreamEvent.runtime_update(
                    "failed",
                    failure_message,
                    metadata={
                        "phase": "context_guard",
                        "tokens": runtime_context_guard.tokens,
                        "source": runtime_context_guard.source,
                        "guard": "block",
                        "elapsed": round(time.monotonic() - start_time, 1),
                    },
                )
                yield StreamEvent.error_event(failure_message)
                state["should_stop"] = True
                return
            session_manager = self._resolve_session_manager(session_key, deps)

            # --:session + build prompt --

            session = await session_manager.get_or_create(session_key)
            _log_step("session_get_or_create_done")
            transcript = await session_manager.load_transcript(session_key)
            _log_step("session_load_transcript_done", transcript_entries=len(transcript))
            message_history = self.history.build_message_history(transcript)
            message_history = self.history.prune_summary_messages(message_history)
            if should_apply_context_pruning(settings=self.context_pruning_settings, session=session):
                message_history = prune_context_messages(
                    messages=message_history,
                    settings=self.context_pruning_settings,
                    context_window_tokens=runtime_context_window,
                )
            context_history_for_hooks = list(message_history)
            session_title = str(getattr(session, "title", "") or "")
            await self.runtime_events.trigger_message_received(
                session_key=session_key,
                run_id=run_id,
                user_message=user_message,
            )
            _log_step("hook_message_received_dispatched")
            await self.runtime_events.trigger_run_started(
                session_key=session_key,
                run_id=run_id,
                user_message=user_message,
            )
            _log_step("hook_run_started_dispatched")
            await self._maybe_set_draft_title(
                session_manager=session_manager,
                session_key=session_key,
                session=session,
                transcript=transcript,
                user_message=user_message,
            )
            _log_step("session_draft_title_done")
            all_available_tools = collect_tools_snapshot(agent=runtime_agent, deps=deps)
            # Apply skill permission filtering: remove handler tools whose skill
            # is disabled in the user's role.  Two filtering strategies:
            # 1. _disabled_tool_names: exact tool name match (from md_skill metadata)
            # 2. _disabled_skill_ids: match by skill_name/qualified_skill_name field
            _extra = deps.extra or {}
            _disabled_tools = _extra.get("_disabled_tool_names")
            _disabled_sids = _extra.get("_disabled_skill_ids")
            if (isinstance(_disabled_tools, set) and _disabled_tools) or (
                isinstance(_disabled_sids, set) and _disabled_sids
            ):
                _dt = _disabled_tools if isinstance(_disabled_tools, set) else set()
                _ds = _disabled_sids if isinstance(_disabled_sids, set) else set()
                def _tool_allowed(t: dict) -> bool:
                    tname = str(t.get("name", "") or "").strip()
                    if tname and tname in _dt:
                        return False
                    if _ds:
                        sname = str(t.get("skill_name", "") or "").strip().lower()
                        qsname = str(t.get("qualified_skill_name", "") or "").strip().lower()
                        bare_sname = sname.split(":")[-1] if sname else ""
                        bare_qsname = qsname.split(":")[-1] if qsname else ""
                        if (sname and (sname in _ds or bare_sname in _ds)) or (
                            qsname and (qsname in _ds or bare_qsname in _ds)
                        ):
                            return False
                    return True
                all_available_tools = [t for t in all_available_tools if _tool_allowed(t)]
            _log_step("tools_snapshot_collected", all_tools_count=len(all_available_tools))
            tool_groups_snapshot = collect_tool_groups_snapshot(deps)
            _log_step("tool_groups_snapshot_collected", group_count=len(tool_groups_snapshot))
            available_tools, toolset_filter_trace, used_toolset_fallback = self._build_turn_toolset(
                deps=deps,
                session_key=session_key,
                all_tools=all_available_tools,
                tool_groups=tool_groups_snapshot,
            )
            _log_step(
                "toolset_policy_applied",
                total_tools=len(all_available_tools),
                filtered_tools=len(available_tools),
                used_fallback=used_toolset_fallback,
                policy_layers=len(toolset_filter_trace),
            )
            if isinstance(deps.extra, dict):
                deps.extra["tools_snapshot"] = list(available_tools)
                deps.extra["tools_snapshot_authoritative"] = True
                deps.extra["toolset_policy_trace"] = list(toolset_filter_trace)
                deps.extra["tool_groups_snapshot"] = self._build_filtered_group_map(
                    tool_groups_snapshot,
                    available_tools,
                )
            tool_request_message = " ".join(str(user_message or "").split()).strip()
            if not tool_request_message:
                tool_request_message = user_message
            used_follow_up_context = False
            model_user_message = user_message
            if isinstance(deps.extra, dict):
                deps.extra.pop("current_follow_up_context", None)
            transcript_active_skill = None
            transcript_active_provider_skill = None
            capability_index: list[dict[str, Any]] | None = collect_capability_index_snapshot(
                agent=runtime_agent or self.agent,
                deps=deps,
            )
            planning_capability_index = list(capability_index or [])
            md_skills_snapshot = (
                list(deps.extra.get("md_skills_snapshot") or [])
                if isinstance(deps.extra, dict)
                else []
            )
            transcript_active_provider_skill = _infer_active_provider_skill_from_transcript(
                message_history=message_history,
                capability_index=capability_index,
                active_provider_name=(
                    str(deps.extra.get("provider_instance_name", "") or "")
                    if isinstance(deps.extra, dict)
                    else ""
                ),
                active_provider_names=(
                    _active_provider_instance_names_from_extra(deps.extra)
                    if isinstance(deps.extra, dict)
                    else []
                ),
            )
            if not transcript_active_provider_skill:
                transcript_active_skill = _infer_active_skill_from_transcript(
                    message_history=message_history,
                    md_skills_snapshot=md_skills_snapshot,
                    provider_instances=(
                        deps.extra.get("provider_instances")
                        if isinstance(deps.extra, dict)
                        else None
                    ),
                )
            has_transcript_active_capability = bool(
                transcript_active_provider_skill or transcript_active_skill
            )
            selected_capability_scope = build_user_selected_capability_scope(deps)
            selected_capability_executes_directly = bool(
                selected_capability_scope is not None
                and selected_capability_scope.target_tool_names
            )
            preselected_md_skill_plan = build_preselected_md_skill_intent_plan(deps)
            authenticated_webhook_authority = (
                isinstance(getattr(deps, "extra", None), dict)
                and deps.extra.get("authenticated_webhook_authority") is True
            )
            capability_selector_intent_plan: ToolIntentPlan | None = None
            conversation_turn_plan: ConversationTurnPlan | None = None
            workflow_context_for_execution: Optional[dict[str, Any]] = None
            choice_continuation_fast_path = False
            request_context = (
                deps.extra.get("context")
                if isinstance(getattr(deps, "extra", None), dict)
                else None
            )
            object_action_turn = (
                isinstance(request_context, dict)
                and request_context.get("object_action_turn") is True
            )
            (
                has_turn_context_skill,
                turn_context_capability_id,
            ) = _resolve_turn_context_capability_id(
                deps=deps,
                capability_index=planning_capability_index,
            )
            turn_context_intent_plan: ToolIntentPlan | None = None
            if turn_context_capability_id:
                turn_context_intent_plan = self._coerce_capability_selector_payload(
                    payload={
                        "outcome": CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY.value,
                        "targets": [turn_context_capability_id],
                        "reason": "Current page Context selected its server-validated Skill.",
                    },
                    capability_index=planning_capability_index,
                )
            current_context_scope = self._validated_context_scope_from_deps(deps)
            previous_context_scope = self._latest_persisted_context_scope(message_history)
            same_context_scope = bool(
                current_context_scope
                and previous_context_scope
                and current_context_scope == previous_context_scope
            )
            selector_elapsed_ms = 0
            selector_outcome = ""
            selector_attempted = False
            capability_selector_failed = False
            if authenticated_webhook_authority and preselected_md_skill_plan is not None:
                capability_selector_intent_plan = preselected_md_skill_plan
                metadata_candidates = {
                    "reason": "authenticated_webhook_skill",
                    "confidence": 1.0,
                    "preferred_provider_instances": list(
                        preselected_md_skill_plan.target_provider_instances
                    ),
                    "preferred_provider_types": list(
                        preselected_md_skill_plan.target_provider_types
                    ),
                    "preferred_provider_skill_names": list(
                        preselected_md_skill_plan.target_provider_skill_names
                    ),
                    "preferred_group_ids": list(
                        preselected_md_skill_plan.target_group_ids
                    ),
                    "preferred_capability_classes": list(
                        preselected_md_skill_plan.target_capability_classes
                    ),
                    "preferred_tool_names": list(
                        preselected_md_skill_plan.target_tool_names
                    ),
                    "preferred_skill_names": list(
                        preselected_md_skill_plan.target_skill_names
                    ),
                }
                _log_step(
                    "capability_selector_skipped",
                    reason="authenticated_webhook_skill",
                    target_provider_instances=list(
                        preselected_md_skill_plan.target_provider_instances
                    ),
                    target_provider_skill_names=list(
                        preselected_md_skill_plan.target_provider_skill_names
                    ),
                    target_tool_names=list(
                        preselected_md_skill_plan.target_tool_names
                    ),
                )
            elif isinstance(deps.extra, dict) and isinstance(
                deps.extra.get("_skill_stage_retry_snapshot"), dict
            ):
                retry_snapshot = deps.extra["_skill_stage_retry_snapshot"]
                retry_intent = retry_snapshot.get("tool_intent_plan")
                retry_turn = retry_snapshot.get("conversation_turn_plan")
                if isinstance(retry_intent, dict):
                    capability_selector_intent_plan = ToolIntentPlan.model_validate(retry_intent)
                if isinstance(retry_turn, dict):
                    conversation_turn_plan = ConversationTurnPlan.model_validate(retry_turn)
                if conversation_turn_plan is None:
                    conversation_turn_plan = ConversationTurnPlan(
                        route=ConversationTurnRoute.START_NEW,
                        action=ConversationTurnAction.USE_TOOLS,
                        stage_input=str(retry_snapshot.get("stage_input") or user_message or ""),
                    )
                selector_attempted = True
                selector_outcome = "bound_stage_retry"
                metadata_candidates = {
                    "reason": "retry_same_validated_stage",
                    "confidence": 1.0,
                    "preferred_provider_instances": list(
                        capability_selector_intent_plan.target_provider_instances
                        if capability_selector_intent_plan is not None else []
                    ),
                    "preferred_provider_types": list(
                        capability_selector_intent_plan.target_provider_types
                        if capability_selector_intent_plan is not None else []
                    ),
                    "preferred_provider_skill_names": list(
                        capability_selector_intent_plan.target_provider_skill_names
                        if capability_selector_intent_plan is not None else []
                    ),
                    "preferred_skill_names": list(
                        capability_selector_intent_plan.target_skill_names
                        if capability_selector_intent_plan is not None else []
                    ),
                    "preferred_group_ids": list(
                        capability_selector_intent_plan.target_group_ids
                        if capability_selector_intent_plan is not None else []
                    ),
                    "preferred_capability_classes": list(
                        capability_selector_intent_plan.target_capability_classes
                        if capability_selector_intent_plan is not None else []
                    ),
                    "preferred_tool_names": list(
                        capability_selector_intent_plan.target_tool_names
                        if capability_selector_intent_plan is not None else []
                    ),
                }
            elif object_action_turn and has_turn_context_skill:
                capability_selector_intent_plan = (
                    turn_context_intent_plan
                    if turn_context_intent_plan is not None
                    else ToolIntentPlan(
                        action=ToolIntentAction.DIRECT_ANSWER,
                        selector_outcome=CapabilitySelectorOutcome.UNAVAILABLE_CAPABILITY,
                        unavailable_runtime_capability=True,
                        reason="object_action_context_skill_unavailable",
                    )
                )
                selector_outcome = (
                    capability_selector_intent_plan.selector_outcome.value
                    if capability_selector_intent_plan.selector_outcome is not None
                    else ""
                )
                _log_step(
                    "object_action_context_skill_resolved",
                    target_provider_instances=list(
                        capability_selector_intent_plan.target_provider_instances
                    ),
                    target_provider_skill_names=list(
                        capability_selector_intent_plan.target_provider_skill_names
                    ),
                    unavailable=turn_context_intent_plan is None,
                )
            elif (
                has_turn_context_skill
                and current_context_scope
                and turn_context_intent_plan is None
            ):
                capability_selector_intent_plan = ToolIntentPlan(
                    action=ToolIntentAction.DIRECT_ANSWER,
                    selector_outcome=CapabilitySelectorOutcome.UNAVAILABLE_CAPABILITY,
                    unavailable_runtime_capability=True,
                    reason="turn_context_skill_unavailable",
                )
                selector_outcome = (
                    CapabilitySelectorOutcome.UNAVAILABLE_CAPABILITY.value
                )
                _log_step(
                    "turn_context_scope_resolved",
                    capability_id="",
                    same_context_scope=same_context_scope,
                    available=False,
                )
            else:
                if selected_capability_scope is not None:
                    planning_capability_index = _restrict_capability_index_to_selected_scope(
                        capability_index=planning_capability_index,
                        scope_plan=selected_capability_scope,
                    )
                    if not _selected_plan_matches_active_capability(
                        intent_plan=selected_capability_scope,
                        active_provider_skill=transcript_active_provider_skill,
                        active_skill=transcript_active_skill,
                    ):
                        transcript_active_provider_skill = None
                        transcript_active_skill = None
                        has_transcript_active_capability = False
                    _log_step(
                        "user_selected_capability_scope_applied",
                        target_provider_skill_names=list(
                            selected_capability_scope.target_provider_skill_names
                        ),
                        target_skill_names=list(
                            selected_capability_scope.target_skill_names
                        ),
                        indexed_capability_count=len(planning_capability_index),
                    )
                filtered_tools, hidden_implicit_tools = filter_implicit_only_tools(available_tools)
                if hidden_implicit_tools:
                    available_tools = filtered_tools
                    runtime_allowed_tool_names = [
                        str(tool.get("name", "") or "").strip()
                        for tool in available_tools
                        if isinstance(tool, dict) and str(tool.get("name", "") or "").strip()
                    ]
                    if isinstance(deps.extra, dict):
                        deps.extra["tools_snapshot"] = list(available_tools)
                        deps.extra["tools_snapshot_authoritative"] = True
                        deps.extra["runtime_allowed_tool_names"] = list(runtime_allowed_tool_names)
                        deps.extra["tool_groups_snapshot"] = self._build_filtered_group_map(
                            tool_groups_snapshot,
                            available_tools,
                        )
                    _log_step(
                        "implicit_only_tools_hidden",
                        reason="tools_require_explicit_selection_or_internal_orchestration",
                        removed_tools=hidden_implicit_tools,
                    )
                if isinstance(deps.extra, dict):
                    deps.extra.pop("current_follow_up_context", None)
                _log_step(
                    "tool_request_resolved",
                    used_follow_up_context=used_follow_up_context,
                    raw_user_message=user_message,
                    resolved_tool_request=tool_request_message,
                )
                if (
                    selected_capability_executes_directly
                    and selected_capability_scope is not None
                ):
                    capability_selector_intent_plan = selected_capability_scope.model_copy(
                        update={
                            "action": ToolIntentAction.USE_TOOLS,
                            "selector_outcome": (
                                CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY
                            ),
                            "reason": "explicit_selected_capability",
                        }
                    )
                    selector_outcome = (
                        CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY.value
                    )
                    _log_step(
                        "capability_selector_skipped",
                        reason="explicit_selected_capability",
                        target_provider_instances=list(
                            capability_selector_intent_plan.target_provider_instances
                        ),
                        target_provider_skill_names=list(
                            capability_selector_intent_plan.target_provider_skill_names
                        ),
                        target_tool_names=list(
                            capability_selector_intent_plan.target_tool_names
                        ),
                    )
                if capability_selector_intent_plan is None:
                    if isinstance(deps.extra, dict):
                        deps.extra["usage_profile_routing"] = {
                            "status": "not_used_by_main_turn_planner",
                            "elapsed_ms": 0,
                            "result_count": 0,
                        }
                    active_workflow_intent_plan: ToolIntentPlan | None = None
                    strict_active_workflow_context: Optional[dict[str, Any]] = None
                    active_skill_instructions = ""
                    active_trace_id = ""
                    active_capability_context = ""
                    context_bound_active_workflow = False
                    context_scoped_turn = bool(
                        current_context_scope
                        and turn_context_intent_plan is not None
                        and selected_capability_scope is None
                    )
                    context_scoped_intent_plan = (
                        turn_context_intent_plan
                        if context_scoped_turn
                        else None
                    )
                    if context_scoped_turn:
                        transcript_active_provider_skill = None
                        transcript_active_skill = None
                        has_transcript_active_capability = False
                        if context_scoped_intent_plan is not None:
                            active_workflow_intent_plan = context_scoped_intent_plan
                            strict_active_workflow_context = {
                                "context_scope": dict(current_context_scope)
                            }
                            active_capability_context = turn_context_capability_id
                            planning_target_md_skill = resolve_selected_md_skill_target(
                                agent=runtime_agent or self.agent,
                                deps=deps,
                                intent_plan=active_workflow_intent_plan,
                                max_file_bytes=int(
                                    getattr(
                                        self.prompt_builder.config,
                                        "md_skills_max_file_bytes",
                                        262144,
                                    )
                                    or 262144
                                ),
                            )
                            active_skill_instructions = str(
                                (planning_target_md_skill or {}).get("instructions", "") or ""
                            ).strip()
                            context_bound_active_workflow = True
                        _log_step(
                            "turn_context_scope_resolved",
                            capability_id=turn_context_capability_id,
                            same_context_scope=same_context_scope,
                            available=context_scoped_intent_plan is not None,
                        )
                    elif has_transcript_active_capability:
                        candidate_active_context = (
                            self._format_active_capability_name(
                                active_provider_skill=transcript_active_provider_skill or "",
                                active_skill=transcript_active_skill or "",
                            )
                        )
                        active_workflow_intent_plan = self._coerce_capability_selector_payload(
                            payload={
                                "outcome": CapabilitySelectorOutcome.AUTHORIZED_CONTEXT.value,
                                "targets": [candidate_active_context],
                                "reason": "Active workflow scope retained for main-model planning.",
                            },
                            capability_index=planning_capability_index,
                        )
                        active_entry = next(
                            (
                                entry
                                for entry in planning_capability_index
                                if isinstance(entry, dict)
                                and str(entry.get("capability_id", "") or "").strip()
                                == candidate_active_context
                            ),
                            None,
                        )
                        active_tool_names = {
                            str(name or "").strip().lower()
                            for name in (
                                (active_entry or {}).get("declared_tool_names", []) or []
                            )
                            if str(name or "").strip()
                        }
                        active_trace_id = (
                            _infer_active_request_trace_id(
                                message_history,
                                allowed_tool_names=active_tool_names,
                            )
                            if active_tool_names
                            else None
                        ) or ""
                        strict_active_workflow_context = build_target_md_skill_workflow_context(
                            recent_history=message_history,
                            active_trace_id=active_trace_id or None,
                            allow_legacy_fallback=False,
                        )
                        if (
                            active_trace_id
                            and isinstance(strict_active_workflow_context, dict)
                            and str(
                                strict_active_workflow_context.get(
                                    "internal_request_trace_id", ""
                                )
                                or ""
                            ).strip()
                            == active_trace_id
                            and active_workflow_intent_plan is not None
                            and _workflow_context_matches_provider_instances(
                                strict_active_workflow_context,
                                active_workflow_intent_plan,
                            )
                        ):
                            active_capability_context = candidate_active_context
                            planning_target_md_skill = resolve_selected_md_skill_target(
                                agent=runtime_agent or self.agent,
                                deps=deps,
                                intent_plan=active_workflow_intent_plan,
                                max_file_bytes=int(
                                    getattr(
                                        self.prompt_builder.config,
                                        "md_skills_max_file_bytes",
                                        262144,
                                    )
                                    or 262144
                                ),
                            )
                            active_skill_instructions = str(
                                (planning_target_md_skill or {}).get("instructions", "") or ""
                            ).strip()
                        else:
                            # A transcript skill name alone is not workflow authority.
                            # Without same-trace metadata, this turn must be planned as a
                            # new request rather than inheriting an unrelated workflow.
                            active_workflow_intent_plan = None
                            strict_active_workflow_context = None
                            active_trace_id = ""
                    exact_choice = (
                        self._resolve_exact_choice_reply(
                            user_message=user_message,
                            recent_history=message_history,
                        )
                        if active_workflow_intent_plan is not None
                        and active_trace_id
                        and isinstance(strict_active_workflow_context, dict)
                        else None
                    )
                    if exact_choice is not None and not _choice_prompt_has_causal_active_tool_result(
                        message_history,
                        prompt_message_index=exact_choice.prompt_message_index,
                        allowed_tool_names=active_tool_names,
                        active_trace_id=active_trace_id,
                        expected_provider_instance_refs={
                            str(item or "").strip().casefold()
                            for item in active_workflow_intent_plan.target_provider_instances or []
                            if str(item or "").strip()
                        },
                    ):
                        exact_choice = None
                    if exact_choice is not None:
                        choice_continuation_fast_path = True
                        used_follow_up_context = True
                        model_user_message = (
                            f"{tool_request_message}\n\n"
                            "Core resolved the latest visible choice exactly:\n"
                            f"Selected option number: {exact_choice.ordinal}.\n"
                            "Continue the active workflow from this selected value."
                        ).strip()
                        conversation_turn_plan = ConversationTurnPlan(
                            route=ConversationTurnRoute.CONTINUE_ACTIVE,
                            action=ConversationTurnAction.RESPOND,
                            reason="Exact visible choice continued the active workflow.",
                        )
                        _log_step(
                            "exact_choice_continuation_resolved",
                            match_mode=exact_choice.match_mode,
                            ordinal=exact_choice.ordinal,
                            active_trace_bound=True,
                        )
                    else:
                        yield StreamEvent.runtime_update(
                            "reasoning",
                            "Planning the current conversation turn.",
                            metadata={
                                "phase": "conversation_turn_planning",
                                "elapsed": round(time.monotonic() - start_time, 1),
                            },
                        )
                        selector_started_at = time.monotonic()
                        selector_attempted = True
                        candidate_state = (
                            deps.extra.get("_skill_stage_candidate_state")
                            if isinstance(deps.extra, dict)
                            else None
                        )
                        candidate_target_id = ""
                        if isinstance(candidate_state, dict):
                            interrupted = candidate_state.get("active_stage")
                            completed = candidate_state.get("completed_stages") or []
                            if isinstance(interrupted, dict):
                                candidate_target_id = str(
                                    interrupted.get("target_skill_id") or ""
                                ).strip()
                            elif completed and isinstance(completed[-1], dict):
                                candidate_target_id = str(
                                    completed[-1].get("target_skill_id") or ""
                                ).strip()
                        candidate_active_capability_id = ""
                        for entry in planning_capability_index:
                            if not isinstance(entry, dict):
                                continue
                            target_names = [
                                entry.get("qualified_skill_name"),
                                entry.get("skill_name"),
                                entry.get("capability_id"),
                                *(entry.get("target_skill_names") or []),
                            ]
                            target_names.extend(entry.get("target_provider_skill_names") or [])
                            if candidate_target_id and candidate_target_id.casefold() in {
                                str(value or "").strip().casefold()
                                for value in target_names
                            }:
                                candidate_active_capability_id = str(
                                    entry.get("capability_id") or ""
                                ).strip()
                                if candidate_active_capability_id:
                                    break
                        candidate_available = bool(
                            candidate_active_capability_id
                            and isinstance(deps.extra, dict)
                            and deps.extra.get("_skill_stage_candidate_context_message")
                        )
                        stage_continuation = bool(
                            isinstance(deps.extra, dict)
                            and deps.extra.get("_skill_stage_continuation")
                        )
                        planning_stage_context = bool(stage_continuation or candidate_available)
                        planner_request = (
                            str(deps.extra.get("_skill_stage_original_request") or "")
                            if stage_continuation and isinstance(deps.extra, dict)
                            else user_message
                        )
                        effective_active_capability = (
                            candidate_active_capability_id
                            if candidate_available and not stage_continuation
                            else active_capability_context
                        )
                        planner_capability_index = (
                            filter_implicit_only_capabilities(
                                planning_capability_index,
                                active_capability_id=effective_active_capability,
                            )
                            if selected_capability_scope is None
                            else planning_capability_index
                        )
                        conversation_turn_plan = await self._plan_conversation_turn_with_model(
                            agent=coordinator_agent or self.agent,
                            deps=deps,
                            # Plan from the real user turn. Synthetic follow-up context
                            # becomes execution input only after the typed route accepts
                            # CONTINUE_ACTIVE.
                            user_message=planner_request,
                            recent_history=message_history,
                            capability_index=planner_capability_index,
                            # An explicit selection narrows the authorized start-new
                            # scope, while active continuations use the strict trace
                            # context assembled above.
                            active_capability_context=effective_active_capability,
                            active_skill_instructions=active_skill_instructions,
                            active_workflow_context=strict_active_workflow_context,
                        )
                        if (
                            planning_stage_context
                            and conversation_turn_plan is not None
                            and conversation_turn_plan.route is ConversationTurnRoute.START_NEW
                            and len(conversation_turn_plan.target_capability_ids) != 1
                        ):
                            logger.warning(
                                "skill_stage_planning_ambiguous target_count=%s",
                                len(conversation_turn_plan.target_capability_ids),
                            )
                            conversation_turn_plan = None
                        selector_elapsed_ms = round(
                            (time.monotonic() - selector_started_at) * 1000
                        )
                    candidate_state = (
                        deps.extra.get("_skill_stage_candidate_state")
                        if isinstance(deps.extra, dict)
                        else None
                    )
                    candidate_adopted = False
                    candidate_direct_continuation = False
                    if (
                        isinstance(candidate_state, dict)
                        and conversation_turn_plan is not None
                        and conversation_turn_plan.route is ConversationTurnRoute.CONTINUE_ACTIVE
                    ):
                        interrupted_stage = candidate_state.get("active_stage")
                        if isinstance(interrupted_stage, dict):
                            from copy import deepcopy

                            unknown_state = deepcopy(candidate_state)
                            unknown_state["status"] = "unknown"
                            unknown_state["failure"] = (
                                "A Skill stage was interrupted after dispatch; its outcome is unknown "
                                "and it was not replayed."
                            )
                            candidate_run_id = str(
                                deps.extra.get("_skill_stage_candidate_run_id") or ""
                            ).strip()
                            session_manager_for_adoption = self._resolve_session_manager(
                                session_key,
                                deps,
                            )
                            await session_manager_for_adoption.update_extra(
                                session_key,
                                {
                                    f"skill_stage_workflow:{candidate_run_id}": unknown_state,
                                    "active_skill_stage_workflow_run_id": "",
                                },
                            )
                            deps.extra["_skill_stage_stop"] = unknown_state["failure"]
                            state["run_failed"] = True
                            state["should_stop"] = True
                            yield StreamEvent.runtime_update(
                                "failed",
                                unknown_state["failure"],
                                metadata={"phase": "skill_stage_outcome_unknown"},
                            )
                            yield StreamEvent.error_event(unknown_state["failure"])
                            return
                        from copy import deepcopy

                        adopted_state = deepcopy(candidate_state)
                        follow_ups = adopted_state.setdefault("follow_up_requests", [])
                        if not isinstance(follow_ups, list):
                            follow_ups = []
                            adopted_state["follow_up_requests"] = follow_ups
                        if str(user_message or "").strip():
                            follow_ups.append(str(user_message))
                        adopted_state["run_id"] = str(run_id or "")
                        adopted_state["status"] = "running"
                        adopted_state.pop("active_stage", None)
                        deps.extra["_skill_stage_state"] = adopted_state
                        deps.extra["_skill_stage_adopted_state"] = adopted_state
                        deps.extra["_skill_stage_continuation"] = True
                        deps.extra["_skill_stage_internal_turn"] = True
                        deps.extra["_skill_stage_context_message"] = build_stage_context_message(
                            adopted_state
                        )
                        deps.extra.pop("_skill_stage_candidate_state", None)
                        deps.extra.pop("_skill_stage_candidate_run_id", None)
                        deps.extra.pop("_skill_stage_candidate_context_message", None)
                        session_manager_for_adoption = self._resolve_session_manager(session_key, deps)
                        await session_manager_for_adoption.update_extra(
                            session_key,
                            {
                                f"skill_stage_workflow:{run_id}": adopted_state,
                                "active_skill_stage_workflow_run_id": str(run_id or ""),
                            },
                        )
                        candidate_adopted = True
                        candidate_direct_continuation = (
                            conversation_turn_plan.action is ConversationTurnAction.RESPOND
                        )
                        if conversation_turn_plan.action is ConversationTurnAction.USE_TOOLS:
                            # CONTINUE_ACTIVE establishes that this new user turn belongs
                            # to the saved task. Ask the coordinator once more to select
                            # the next concrete Skill, with the saved results now active.
                            stage_planner_index = (
                                filter_implicit_only_capabilities(
                                    planning_capability_index,
                                    active_capability_id=candidate_active_capability_id
                                    or active_capability_context,
                                )
                                if selected_capability_scope is None
                                else planning_capability_index
                            )
                            conversation_turn_plan = await self._plan_conversation_turn_with_model(
                                agent=coordinator_agent or self.agent,
                                deps=deps,
                                user_message=str(adopted_state.get("original_request") or user_message),
                                recent_history=message_history,
                                capability_index=stage_planner_index,
                                stage_continuation=True,
                            )
                            if conversation_turn_plan is None:
                                capability_selector_failed = True
                            elif conversation_turn_plan.route is not ConversationTurnRoute.START_NEW:
                                candidate_direct_continuation = True
                                conversation_turn_plan = ConversationTurnPlan(
                                    route=ConversationTurnRoute.CONTINUE_ACTIVE,
                                    action=ConversationTurnAction.RESPOND,
                                    reason="Coordinator completed the saved workflow from retained evidence.",
                                )
                    if conversation_turn_plan is None:
                        capability_selector_failed = True
                        capability_selector_intent_plan = ToolIntentPlan(
                            action=ToolIntentAction.DIRECT_ANSWER,
                            selector_outcome=CapabilitySelectorOutcome.ORDINARY_CONVERSATION,
                            unavailable_runtime_capability=False,
                            reason="conversation_turn_plan_invalid",
                        )
                    elif candidate_direct_continuation:
                        model_user_message = build_stage_context_message(
                            deps.extra["_skill_stage_state"],
                            planned_input=str(user_message or ""),
                        )
                        tool_request_message = str(user_message or "")
                        used_follow_up_context = False
                        capability_selector_intent_plan = ToolIntentPlan(
                            action=ToolIntentAction.DIRECT_ANSWER,
                            selector_outcome=CapabilitySelectorOutcome.AUTHORIZED_CONTEXT,
                            reason="Validated continuation of the persisted task context.",
                        )
                        selector_outcome = CapabilitySelectorOutcome.AUTHORIZED_CONTEXT.value
                    elif conversation_turn_plan.route is ConversationTurnRoute.CONTINUE_ACTIVE:
                        trace_bound_active_workflow = (
                            active_workflow_intent_plan is not None
                            and bool(active_trace_id)
                            and isinstance(strict_active_workflow_context, dict)
                            and str(
                                strict_active_workflow_context.get(
                                    "internal_request_trace_id", ""
                                )
                                or ""
                            ).strip()
                            == active_trace_id
                            and _workflow_context_matches_provider_instances(
                                strict_active_workflow_context,
                                active_workflow_intent_plan,
                            )
                        )
                        if not context_bound_active_workflow and not trace_bound_active_workflow:
                            capability_selector_failed = True
                            capability_selector_intent_plan = ToolIntentPlan(
                                action=ToolIntentAction.DIRECT_ANSWER,
                                selector_outcome=CapabilitySelectorOutcome.ORDINARY_CONVERSATION,
                                unavailable_runtime_capability=False,
                                reason="active_workflow_scope_unavailable",
                            )
                        else:
                            if not choice_continuation_fast_path:
                                contextual_request, contextualized = (
                                    self._build_active_capability_continuation_request(
                                        user_message=user_message,
                                        recent_history=message_history,
                                    )
                                )
                                if contextualized:
                                    tool_request_message = contextual_request
                                    model_user_message = contextual_request
                                    used_follow_up_context = True
                                    if isinstance(deps.extra, dict):
                                        deps.extra["current_follow_up_context"] = (
                                            contextual_request
                                        )
                                _log_step(
                                    "active_capability_continuation_resolved",
                                    reason="typed_planner_continuation",
                                    active_provider_skill=(
                                        transcript_active_provider_skill or ""
                                    ),
                                    active_skill=transcript_active_skill or "",
                                    used_follow_up_context=used_follow_up_context,
                                )
                            if choice_continuation_fast_path:
                                active_action = ToolIntentAction.DIRECT_ANSWER
                                active_outcome = (
                                    CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY
                                )
                            else:
                                active_action = (
                                    ToolIntentAction.USE_TOOLS
                                    if conversation_turn_plan.action
                                    is ConversationTurnAction.USE_TOOLS
                                    else ToolIntentAction.DIRECT_ANSWER
                                )
                                # A trace-bound continuation keeps its Skill tools available;
                                # RESPOND still permits a text-only turn without forcing a call.
                                active_outcome = (
                                    CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY
                                    if active_action is ToolIntentAction.USE_TOOLS
                                    or trace_bound_active_workflow
                                    else CapabilitySelectorOutcome.AUTHORIZED_CONTEXT
                                )
                            capability_selector_intent_plan = active_workflow_intent_plan.model_copy(
                                update={
                                    "action": active_action,
                                    "selector_outcome": active_outcome,
                                    "reason": conversation_turn_plan.reason
                                    or "Main-model active workflow plan.",
                                }
                            )
                            workflow_context_for_execution = (
                                dict(strict_active_workflow_context)
                                if isinstance(strict_active_workflow_context, dict)
                                else None
                            )
                            selector_outcome = active_outcome.value
                    else:
                        # A new or ordinary route must not execute an old workflow's
                        # synthetic continuation prompt.
                        tool_request_message = user_message
                        model_user_message = user_message
                        used_follow_up_context = False
                        if (
                            isinstance(deps.extra, dict)
                            and deps.extra.get("_skill_stage_continuation")
                            and conversation_turn_plan.route is ConversationTurnRoute.ORDINARY
                        ):
                            stage_state = deps.extra.get("_skill_stage_state")
                            if isinstance(stage_state, dict):
                                model_user_message = build_stage_context_message(stage_state)
                                tool_request_message = str(user_message or "")
                        if isinstance(deps.extra, dict):
                            deps.extra.pop("current_follow_up_context", None)
                        selector_payload = {
                            "outcome": (
                                CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY.value
                                if conversation_turn_plan.action
                                is ConversationTurnAction.USE_TOOLS
                                else CapabilitySelectorOutcome.ORDINARY_CONVERSATION.value
                            ),
                            "targets": list(conversation_turn_plan.target_capability_ids),
                            "reason": conversation_turn_plan.reason,
                        }
                        if conversation_turn_plan.route is ConversationTurnRoute.START_NEW:
                            selector_payload["outcome"] = (
                                CapabilitySelectorOutcome.AUTHORIZED_CAPABILITY.value
                                if conversation_turn_plan.action
                                is ConversationTurnAction.USE_TOOLS
                                else CapabilitySelectorOutcome.AUTHORIZED_CONTEXT.value
                            )
                        planner_validation_index = (
                            filter_implicit_only_capabilities(
                                planning_capability_index,
                                active_capability_id=active_capability_context,
                            )
                            if selected_capability_scope is None
                            else planning_capability_index
                        )
                        capability_selector_intent_plan = self._coerce_capability_selector_payload(
                            payload=selector_payload,
                            capability_index=planner_validation_index,
                        )
                        if capability_selector_intent_plan is None:
                            capability_selector_failed = True
                            capability_selector_intent_plan = ToolIntentPlan(
                                action=ToolIntentAction.DIRECT_ANSWER,
                                selector_outcome=CapabilitySelectorOutcome.ORDINARY_CONVERSATION,
                                unavailable_runtime_capability=False,
                                reason="conversation_turn_plan_target_invalid",
                            )
                        elif (
                            context_scoped_intent_plan is not None
                            and current_context_scope
                            and turn_context_capability_id
                            in conversation_turn_plan.target_capability_ids
                        ):
                            workflow_context_for_execution = {
                                "context_scope": dict(current_context_scope)
                            }
                        selector_outcome = (
                            capability_selector_intent_plan.selector_outcome.value
                            if capability_selector_intent_plan.selector_outcome is not None
                            else ""
                        )
                    yield StreamEvent.runtime_update(
                        "reasoning",
                        (
                            "Selected option resolved. Continuing the active workflow."
                            if choice_continuation_fast_path
                            else "Conversation turn planning completed."
                        ),
                        metadata={
                            "phase": (
                                "exact_choice_continuation"
                                if choice_continuation_fast_path
                                else "conversation_turn_planned"
                            ),
                            "elapsed": round(time.monotonic() - start_time, 1),
                            "selector_outcome": (
                                capability_selector_intent_plan.selector_outcome.value
                                if capability_selector_intent_plan is not None
                                and capability_selector_intent_plan.selector_outcome is not None
                                else ""
                            ),
                            "planning_failed": capability_selector_failed,
                            "planning_elapsed_ms": selector_elapsed_ms,
                            "planner_skipped": choice_continuation_fast_path,
                        },
                    )
                metadata_candidates = {
                    "reason": (
                        "explicit_selected_capability"
                        if capability_selector_intent_plan is not None
                        and capability_selector_intent_plan.reason
                        == "explicit_selected_capability"
                        else "llm_capability_selector"
                    ),
                    "confidence": 0.0 if capability_selector_failed else 1.0,
                    "preferred_provider_instances": (
                        list(capability_selector_intent_plan.target_provider_instances)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    "preferred_provider_types": (
                        list(capability_selector_intent_plan.target_provider_types)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    "preferred_provider_skill_names": (
                        list(capability_selector_intent_plan.target_provider_skill_names)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    "preferred_group_ids": (
                        list(capability_selector_intent_plan.target_group_ids)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    "preferred_capability_classes": (
                        list(capability_selector_intent_plan.target_capability_classes)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    "preferred_tool_names": (
                        list(capability_selector_intent_plan.target_tool_names)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    "preferred_skill_names": (
                        list(capability_selector_intent_plan.target_skill_names)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                }
                _log_step(
                    "capability_selector_resolved",
                    enabled=capability_selector_intent_plan is not None,
                    action=(
                        capability_selector_intent_plan.action.value
                        if capability_selector_intent_plan is not None
                        else ""
                    ),
                    unavailable_runtime_capability=bool(
                        capability_selector_intent_plan
                        and capability_selector_intent_plan.unavailable_runtime_capability
                    ),
                    target_provider_instances=(
                        list(capability_selector_intent_plan.target_provider_instances)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    target_provider_types=(
                        list(capability_selector_intent_plan.target_provider_types)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    target_provider_skill_names=(
                        list(capability_selector_intent_plan.target_provider_skill_names)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    target_skill_names=(
                        list(capability_selector_intent_plan.target_skill_names)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    target_tool_names=(
                        list(capability_selector_intent_plan.target_tool_names)
                        if capability_selector_intent_plan is not None
                        else []
                    ),
                    selector_failed=capability_selector_failed,
                    selector_elapsed_ms=selector_elapsed_ms,
                )
            ranking_trace = {
                "status": "capability_selector",
                "reason": str(metadata_candidates.get("reason", "") or "capability_selector"),
                "confidence": float(metadata_candidates.get("confidence", 0.0) or 0.0),
                "preferred_provider_instances": list(
                    metadata_candidates.get("preferred_provider_instances", []) or []
                ),
                "preferred_provider_types": list(
                    metadata_candidates.get("preferred_provider_types", []) or []
                ),
                "preferred_provider_skill_names": list(
                    metadata_candidates.get("preferred_provider_skill_names", []) or []
                ),
                "preferred_group_ids": list(
                    metadata_candidates.get("preferred_group_ids", []) or []
                ),
                "preferred_capability_classes": list(
                    metadata_candidates.get("preferred_capability_classes", []) or []
                ),
                "preferred_tool_names": list(
                    metadata_candidates.get("preferred_tool_names", []) or []
                ),
            }
            if isinstance(deps.extra, dict):
                deps.extra["tool_metadata_candidates"] = dict(metadata_candidates)
                deps.extra["tool_ranking_trace"] = dict(ranking_trace)
            _log_step(
                "capability_selector_recorded",
                confidence=float(metadata_candidates.get("confidence", 0.0) or 0.0),
                preferred_provider_instances=list(
                    metadata_candidates.get("preferred_provider_instances", []) or []
                ),
                preferred_provider_types=list(
                    metadata_candidates.get("preferred_provider_types", []) or []
                ),
                preferred_provider_skill_names=list(
                    metadata_candidates.get("preferred_provider_skill_names", []) or []
                ),
                preferred_group_ids=list(
                    metadata_candidates.get("preferred_group_ids", []) or []
                ),
                preferred_capability_classes=list(
                    metadata_candidates.get("preferred_capability_classes", []) or []
                ),
                preferred_tool_names=list(
                    metadata_candidates.get("preferred_tool_names", []) or []
                ),
            )
            metadata_tool_intent_plan = capability_selector_intent_plan
            metadata_tool_intent_plan, provider_instance_selection_trace = (
                apply_provider_instance_selection_policy(
                    deps=deps,
                    intent_plan=metadata_tool_intent_plan,
                )
            )
            if provider_instance_selection_trace.get("enabled"):
                metadata_candidates["preferred_provider_instances"] = list(
                    metadata_tool_intent_plan.target_provider_instances
                    if metadata_tool_intent_plan is not None
                    else []
                )
                metadata_candidates["preferred_provider_types"] = list(
                    metadata_tool_intent_plan.target_provider_types
                    if metadata_tool_intent_plan is not None
                    else []
                )
                _log_step(
                    "provider_instance_selection_applied",
                    selected_provider_instances=list(
                        provider_instance_selection_trace.get(
                            "selected_provider_instances", []
                        )
                        or []
                    ),
                    target_provider_types=list(
                        provider_instance_selection_trace.get("target_provider_types", [])
                        or []
                    ),
                )
                persisted_provider_instances = (
                    await persist_provider_instance_targets_from_intent_plan(
                        deps=deps,
                        intent_plan=metadata_tool_intent_plan,
                    )
                )
                if persisted_provider_instances:
                    _log_step(
                        "provider_instance_selection_persisted",
                        selected_provider_instances=persisted_provider_instances,
                    )
            if metadata_tool_intent_plan is not None:
                _log_step(
                    "capability_selector_plan_resolved",
                    action=metadata_tool_intent_plan.action.value,
                    target_provider_instances=list(
                        metadata_tool_intent_plan.target_provider_instances
                    ),
                    target_provider_types=list(metadata_tool_intent_plan.target_provider_types),
                    target_provider_skill_names=list(
                        metadata_tool_intent_plan.target_provider_skill_names
                    ),
                    target_skill_names=list(metadata_tool_intent_plan.target_skill_names),
                    target_capability_classes=list(metadata_tool_intent_plan.target_capability_classes),
                    target_tool_names=list(metadata_tool_intent_plan.target_tool_names),
                )
            tool_intent_plan = metadata_tool_intent_plan
            explicit_capability_match = bool(
                tool_intent_plan is not None
                and any(
                    [
                        list(tool_intent_plan.target_provider_instances or []),
                        list(tool_intent_plan.target_provider_types or []),
                        list(tool_intent_plan.target_provider_skill_names or []),
                        list(tool_intent_plan.target_skill_names or []),
                        list(tool_intent_plan.target_group_ids or []),
                        list(tool_intent_plan.target_capability_classes or []),
                        list(tool_intent_plan.target_tool_names or []),
                    ]
                )
            )
            artifact_goal = resolve_artifact_goal_from_intent_plan(tool_intent_plan)
            if isinstance(deps.extra, dict):
                if artifact_goal is not None:
                    deps.extra["artifact_goal"] = dict(artifact_goal)
                else:
                    deps.extra.pop("artifact_goal", None)
            _log_step(
                "artifact_goal_resolved",
                artifact_kind=str((artifact_goal or {}).get("kind", "") or ""),
                artifact_label=str((artifact_goal or {}).get("label", "") or ""),
                source="runtime_intent_plan",
            )
            if isinstance(deps.extra, dict):
                if tool_intent_plan is not None:
                    deps.extra["tool_intent_plan"] = tool_intent_plan.model_dump(mode="python")
                else:
                    deps.extra.pop("tool_intent_plan", None)
            _log_step(
                "routing_guidance_built",
                enabled=tool_intent_plan is not None,
                action=(
                    tool_intent_plan.action.value
                    if tool_intent_plan is not None
                    else ""
                ),
                target_provider_instances=list(tool_intent_plan.target_provider_instances or [])
                if tool_intent_plan is not None
                else [],
                target_provider_types=list(tool_intent_plan.target_provider_types or [])
                if tool_intent_plan is not None
                else [],
                target_provider_skill_names=list(
                    tool_intent_plan.target_provider_skill_names or []
                )
                if tool_intent_plan is not None
                else [],
                target_skill_names=list(tool_intent_plan.target_skill_names or [])
                if tool_intent_plan is not None
                else [],
                target_group_ids=list(tool_intent_plan.target_group_ids or [])
                if tool_intent_plan is not None
                else [],
                target_capability_classes=list(tool_intent_plan.target_capability_classes or [])
                if tool_intent_plan is not None
                else [],
                target_tool_names=list(tool_intent_plan.target_tool_names or [])
                if tool_intent_plan is not None
                else [],
                missing_inputs=list(tool_intent_plan.missing_inputs or [])
                if tool_intent_plan is not None
                else [],
            )
            if tool_intent_plan is not None:
                tool_gate_decision = self._normalize_tool_gate_decision(
                    self._build_tool_gate_decision_from_intent_plan(
                        tool_intent_plan,
                        available_tools=available_tools,
                    )
                )
            else:
                tool_gate_decision = self._normalize_tool_gate_decision(
                    ToolGateDecision(
                        needs_tool=False,
                        reason=(
                            "LLM-first runtime routing is active. The main model decides this "
                            "turn after capability pruning."
                        ),
                        policy=ToolPolicyMode.ANSWER_DIRECT,
                    )
                )
            available_tools, tool_projection_trace = project_minimal_toolset(
                allowed_tools=available_tools,
                intent_plan=tool_intent_plan,
            )
            runtime_visible_tools = list(available_tools)
            provider_instance_pruning_trace: dict[str, Any] = {}
            runtime_visible_tools, provider_instance_pruning_trace = (
                prune_auto_selected_provider_instance_tools(
                    available_tools=runtime_visible_tools,
                    deps=deps,
                    intent_plan=tool_intent_plan,
                )
            )
            if provider_instance_pruning_trace.get("enabled"):
                _log_step(
                    "provider_instance_tools_pruned",
                    removed_tools=list(
                        provider_instance_pruning_trace.get("removed_tools", []) or []
                    ),
                    target_provider_types=list(
                        provider_instance_pruning_trace.get("target_provider_types", []) or []
                    ),
                    auto_selected_provider_types=list(
                        provider_instance_pruning_trace.get(
                            "auto_selected_provider_types", []
                        )
                        or []
                    ),
                )
            runtime_allowed_tool_names = [
                str(tool.get("name", "") or "").strip()
                for tool in runtime_visible_tools
                if isinstance(tool, dict) and str(tool.get("name", "") or "").strip()
            ]
            available_tools = runtime_visible_tools
            if isinstance(deps.extra, dict):
                deps.extra["tool_projection_trace"] = dict(tool_projection_trace)
                deps.extra["tools_snapshot"] = list(available_tools)
                deps.extra["tools_snapshot_authoritative"] = True
                deps.extra["runtime_allowed_tool_names"] = list(runtime_allowed_tool_names)
                deps.extra["provider_instance_pruning_trace"] = dict(
                    provider_instance_pruning_trace
                )
                deps.extra["tool_groups_snapshot"] = self._build_filtered_group_map(
                    tool_groups_snapshot,
                    available_tools,
                )
            _log_step(
                "tool_projection_applied",
                before_count=int(tool_projection_trace.get("before_count", 0) or 0),
                after_count=int(tool_projection_trace.get("after_count", 0) or 0),
                runtime_visible_count=len(available_tools),
                reason=str(tool_projection_trace.get("reason", "") or ""),
                coordination_tools=list(tool_projection_trace.get("coordination_tools", []) or []),
            )
            target_md_skill = None
            # ── SKILL.md resolution ──────────────────────────────────────
            # SKILL.md loading follows the selected routing plan as-is. Runtime
            # does not force tool execution from transcript evidence alone.
            #
            # Webhook-selected skills are an authenticated routing decision, so
            # they take precedence over the model-selected routing plan.
            if preselected_md_skill_plan is not None:
                _log_step(
                    "target_md_skill_preselected",
                    reason=preselected_md_skill_plan.reason,
                    target_provider_instances=list(
                        preselected_md_skill_plan.target_provider_instances
                    ),
                    target_provider_types=list(preselected_md_skill_plan.target_provider_types),
                    target_provider_skill_names=list(
                        preselected_md_skill_plan.target_provider_skill_names
                    ),
                    target_skill_names=list(preselected_md_skill_plan.target_skill_names),
                )
            routed_skill_resolution_plan = (
                tool_intent_plan if should_resolve_target_md_skill(tool_intent_plan) else None
            )
            skill_resolution_plan = (
                preselected_md_skill_plan
                or routed_skill_resolution_plan
            )
            if should_resolve_target_md_skill(skill_resolution_plan):
                target_md_skill = resolve_selected_md_skill_target(
                    agent=runtime_agent or self.agent,
                    deps=deps,
                    intent_plan=skill_resolution_plan,
                    max_file_bytes=int(
                        getattr(self.prompt_builder.config, "md_skills_max_file_bytes", 262144)
                        or 262144
                    ),
                )
            if isinstance(deps.extra, dict):
                original_request = str(
                    deps.extra.get("_skill_stage_original_request") or user_message or ""
                )
                stage_input = str(
                    getattr(conversation_turn_plan, "stage_input", "") or ""
                ).strip()
                if not stage_input:
                    stage_input = original_request
                deps.extra["_skill_stage_planned_input"] = stage_input
                binding_target = None
                stage_skill_id = ""
                if isinstance(target_md_skill, dict):
                    stage_skill_id = str(
                        target_md_skill.get("qualified_name")
                        or target_md_skill.get("provider_skill_name")
                        or ""
                    ).strip()
                    provider_type = str(target_md_skill.get("provider") or "").strip().lower()
                    instance_name = str(
                        target_md_skill.get("instance_name")
                        or target_md_skill.get("provider_instance_name")
                        or ""
                    ).strip()
                    if provider_type and instance_name and stage_skill_id:
                        from app.atlasclaw.core.model_bindings import BindingTarget

                        binding_target = BindingTarget(
                            kind="provider_skill",
                            provider_type=provider_type,
                            instance_name=instance_name,
                            skill_id=stage_skill_id,
                        )
                    elif stage_skill_id:
                        from app.atlasclaw.core.model_bindings import BindingTarget

                        binding_target = BindingTarget(kind="standalone_skill", skill_id=stage_skill_id)
                elif tool_intent_plan is not None and self.model_binding_resolver is not None:
                    skill_registry = getattr(self.model_binding_resolver, "skill_registry", None)
                    (
                        stage_skill_id,
                        executable_provider_type,
                        executable_instance_name,
                    ) = _resolve_registered_executable_skill_id(
                        intent_plan=tool_intent_plan,
                        capability_index=planning_capability_index,
                        skill_registry=skill_registry,
                    )
                    if stage_skill_id:
                        from app.atlasclaw.core.model_bindings import BindingTarget

                        if executable_provider_type and executable_instance_name:
                            binding_target = BindingTarget(
                                kind="provider_skill",
                                provider_type=executable_provider_type,
                                instance_name=executable_instance_name,
                                skill_id=stage_skill_id,
                            )
                        else:
                            binding_target = BindingTarget(
                                kind="standalone_skill",
                                skill_id=stage_skill_id,
                            )
                if binding_target is None and (
                    tool_intent_plan is not None
                    and len(tool_intent_plan.target_provider_types) == 1
                    and len(tool_intent_plan.target_provider_instances) == 1
                ):
                    provider_type = str(
                        tool_intent_plan.target_provider_types[0] or ""
                    ).strip().lower()
                    instance_provider_type, instance_name = _split_provider_instance_ref(
                        tool_intent_plan.target_provider_instances[0]
                    )
                    if instance_provider_type:
                        provider_type = instance_provider_type.strip().lower()
                    from app.atlasclaw.core.model_bindings import BindingTarget

                    binding_target = BindingTarget(
                        kind="provider",
                        provider_type=provider_type,
                        instance_name=instance_name,
                    )
                if binding_target is not None and self.model_binding_resolver is not None:
                    # The coordinator finishes planning on A before B's model is acquired.
                    if release_slot is not None:
                        release_slot()
                        release_slot = None
                    runtime_agent, selected_token_id, release_slot = (
                        await self._resolve_runtime_agent(
                            session_key,
                            deps,
                            binding_target=binding_target,
                        )
                    )
                    execution_selection = deps.extra.get("_current_binding_selection")
                    if isinstance(target_md_skill, dict):
                        target_md_skill["model_binding_source"] = str(
                            getattr(execution_selection, "source", "") or ""
                        )
                    if isinstance(deps.extra, dict):
                        deps.extra["_current_binding_selection"] = execution_selection
                        deps.extra["_current_binding_target"] = binding_target
                        if binding_target.kind in {"provider", "provider_skill"}:
                            from app.atlasclaw.core.model_bindings import ProviderAdmission

                            authz = deps.extra.get("_authorization_context")
                            user_id = str(
                                getattr(getattr(authz, "user", None), "user_id", "")
                                or getattr(getattr(deps, "user_info", None), "user_id", "")
                                or ""
                            ).strip()
                            run_id_value = str(deps.extra.get("run_id") or "").strip()
                            admissions = deps.extra.setdefault("_provider_admissions", {})
                            if not any(
                                isinstance(item, ProviderAdmission)
                                and item.provider_type.strip().lower()
                                == binding_target.provider_type.strip().lower()
                                and item.instance_name.strip() == binding_target.instance_name.strip()
                                and item.user_id == user_id
                                and item.run_id == run_id_value
                                for item in admissions.values()
                            ):
                                admission = ProviderAdmission(
                                    provider_type=binding_target.provider_type,
                                    instance_name=binding_target.instance_name,
                                    user_id=user_id,
                                    run_id=run_id_value,
                                )
                                admissions[
                                    f"{binding_target.provider_type}.{binding_target.instance_name}"
                                ] = admission
                    auto_continue = bool(
                        conversation_turn_plan is not None
                        and conversation_turn_plan.route is ConversationTurnRoute.START_NEW
                        and conversation_turn_plan.action is ConversationTurnAction.USE_TOOLS
                        and bool(stage_skill_id)
                        and preselected_md_skill_plan is None
                        and selected_capability_scope is None
                        and not authenticated_webhook_authority
                        and not object_action_turn
                        and (
                            bool(getattr(execution_selection, "policy_id", None))
                            or bool(deps.extra.get("_skill_stage_continuation"))
                        )
                    )
                    descriptor = {
                        "target_skill_id": stage_skill_id or (
                            f"provider:{binding_target.provider_type}.{binding_target.instance_name}"
                            if binding_target.kind == "provider"
                            else ""
                        ),
                        "planned_input": stage_input,
                        "continue_after_success": auto_continue,
                        "binding_policy_id": getattr(execution_selection, "policy_id", None),
                    }
                    selection_token = getattr(execution_selection, "token", None)
                    authz = deps.extra.get("_authorization_context")
                    user_id = str(
                        getattr(getattr(authz, "user", None), "user_id", "")
                        or getattr(getattr(deps, "user_info", None), "user_id", "")
                        or ""
                    ).strip()
                    stage_state = deps.extra.get("_skill_stage_state")
                    completed_stages = (
                        stage_state.get("completed_stages", [])
                        if isinstance(stage_state, dict)
                        else []
                    )
                    parent_stage = (
                        completed_stages[-1]
                        if isinstance(completed_stages, list)
                        and completed_stages
                        and isinstance(completed_stages[-1], dict)
                        else {}
                    )
                    parent_metadata = parent_stage.get("metadata")
                    parent_stage_id = str(
                        (parent_metadata.get("stage_id") if isinstance(parent_metadata, dict) else "")
                        or parent_stage.get("identity")
                        or ""
                    )
                    stage_metadata = {
                        "run_id": str(run_id or ""),
                        "stage_id": stage_identity(stage_skill_id, stage_input)
                        if stage_skill_id else "",
                        "parent_stage_id": parent_stage_id,
                        "user_id": user_id,
                        "provider_type": str(binding_target.provider_type or ""),
                        "instance_name": str(binding_target.instance_name or ""),
                        "skill_id": stage_skill_id,
                        "policy_id": getattr(execution_selection, "policy_id", None),
                        "policy_revision": int(
                            getattr(execution_selection, "revision", 0) or 0
                        ),
                        "selection_source": str(
                            getattr(execution_selection, "source", "") or ""
                        ),
                        "selection_reason": str(
                            getattr(execution_selection, "reason", "") or ""
                        ),
                        "model_ref": str(getattr(selection_token, "token_id", "") or ""),
                        "model_id": str(getattr(selection_token, "model", "") or ""),
                        "model_provider": str(getattr(selection_token, "provider", "") or ""),
                        "started_at": datetime.now(timezone.utc).isoformat(),
                    }
                    descriptor["metadata"] = stage_metadata
                    deps.extra["_skill_stage_descriptor"] = descriptor
                    yield StreamEvent.runtime_update(
                        "model_binding_resolved",
                        "Resolved the configured model for the selected capability.",
                        metadata={**stage_metadata, "state": "model_binding_resolved"},
                    )
                    stage_continuation = bool(deps.extra.get("_skill_stage_continuation"))
                    if stage_skill_id and isinstance(stage_state, dict):
                        stage_state["status"] = "running"
                        stage_state["active_stage"] = {
                            "identity": stage_identity(stage_skill_id, stage_input),
                            "target_skill_id": stage_skill_id,
                            "planned_input": stage_input,
                            "status": "started",
                            "metadata": dict(stage_metadata),
                        }
                        update_extra = getattr(session_manager, "update_extra", None)
                        if callable(update_extra):
                            await update_extra(
                                session_key,
                                {f"skill_stage_workflow:{run_id}": stage_state},
                            )
                        yield StreamEvent.runtime_update(
                            "skill_execution_started",
                            f"Started Skill {stage_skill_id}.",
                            metadata={
                                **stage_metadata,
                                "state": "skill_execution_started",
                            },
                        )
                    if stage_skill_id and isinstance(tool_intent_plan, ToolIntentPlan):
                        deps.extra["_skill_stage_retry_snapshot"] = {
                            "tool_intent_plan": tool_intent_plan.model_dump(mode="python"),
                            "conversation_turn_plan": (
                                conversation_turn_plan.model_dump(mode="python")
                                if conversation_turn_plan is not None else None
                            ),
                            "stage_input": stage_input,
                        }
                    if (
                        stage_continuation
                        and stage_skill_id
                        and isinstance(stage_state, dict)
                        and completed_stage_for(stage_state, stage_skill_id, stage_input) is not None
                    ):
                        deps.extra["_skill_stage_stop"] = "already_completed"
                        state["run_failed"] = True
                        state["should_stop"] = True
                        message = "The coordinator selected a Skill stage that already completed with the same planned input; no tools were repeated."
                        yield StreamEvent.runtime_update(
                            "failed",
                            message,
                            metadata={"phase": "skill_stage_deduplicated", "target_skill_id": stage_skill_id},
                        )
                        yield StreamEvent.error_event(message)
                        return
                    if stage_skill_id and isinstance(stage_state, dict):
                        stage_context = build_stage_context_message(
                            stage_state,
                            planned_input=stage_input,
                        )
                        deps.extra["_skill_stage_context_message"] = stage_context
                        model_user_message = stage_context
                        tool_request_message = stage_input
                        used_follow_up_context = False
                elif isinstance(deps.extra, dict):
                    deps.extra.pop("_skill_stage_descriptor", None)
                    deps.extra.pop("_current_binding_selection", None)
                    if deps.extra.get("_chat_image_inputs"):
                        if release_slot is not None:
                            release_slot()
                            release_slot = None
                        runtime_agent, selected_token_id, release_slot = (
                            await self._resolve_runtime_agent(session_key, deps)
                        )
                stage_state = deps.extra.get("_skill_stage_state")
                if stage_skill_id and isinstance(stage_state, dict):
                    stage_context = build_stage_context_message(
                        stage_state,
                        planned_input=stage_input,
                    )
                    deps.extra["_skill_stage_context_message"] = stage_context
                    model_user_message = stage_context
                    tool_request_message = stage_input
                    used_follow_up_context = False
                if self.model_binding_resolver is not None:
                    runtime_context_window_info = self._resolve_runtime_context_window_info(
                        selected_token_id,
                        deps,
                    )
                    # Downstream context budgeting uses the model selected for this
                    # Skill stage. Keep the existing coordinator guard above as the
                    # only context-window admission check.
                    runtime_context_window = runtime_context_window_info.tokens
            target_md_skill = enrich_target_md_skill_with_workflow_context(
                target_md_skill=target_md_skill,
                workflow_trace=workflow_context_for_execution,
            )
            if isinstance(deps.extra, dict):
                if isinstance(target_md_skill, dict):
                    deps.extra["target_md_skill"] = dict(target_md_skill)
                else:
                    deps.extra.pop("target_md_skill", None)
                # Store active trace ID so tool execution can inject it as env var
                if isinstance(workflow_context_for_execution, dict):
                    _active_trace = workflow_context_for_execution.get(
                        "internal_request_trace_id"
                    )
                    if _active_trace:
                        deps.extra["active_internal_request_trace_id"] = _active_trace
                    else:
                        deps.extra.pop("active_internal_request_trace_id", None)
                else:
                    deps.extra.pop("active_internal_request_trace_id", None)
            available_tools, standard_skill_runtime_trace, target_md_skill = (
                inject_standard_skill_runtime_tools(
                    available_tools=available_tools,
                    deps=deps,
                    target_md_skill=target_md_skill,
                    execution_allowed=not (
                        tool_intent_plan is not None
                        and tool_intent_plan.selector_outcome
                        is CapabilitySelectorOutcome.AUTHORIZED_CONTEXT
                    ),
                )
            )
            if choice_continuation_fast_path:
                available_tools, removed_choice_tools = project_explicit_read_only_tools(
                    available_tools
                )
                _log_step(
                    "exact_choice_read_only_projection_applied",
                    visible_tools=[
                        str(tool.get("name", "") or "").strip()
                        for tool in available_tools
                        if isinstance(tool, dict)
                        and str(tool.get("name", "") or "").strip()
                    ],
                    removed_tool_count=len(removed_choice_tools),
                )
            runtime_allowed_tool_names = [
                str(tool.get("name", "") or "").strip()
                for tool in available_tools
                if isinstance(tool, dict) and str(tool.get("name", "") or "").strip()
            ]
            if isinstance(deps.extra, dict):
                deps.extra["tools_snapshot"] = list(available_tools)
                deps.extra["tools_snapshot_authoritative"] = True
                deps.extra["runtime_allowed_tool_names"] = list(runtime_allowed_tool_names)
                deps.extra["standard_skill_runtime_trace"] = dict(
                    standard_skill_runtime_trace
                )
                deps.extra["tool_groups_snapshot"] = self._build_filtered_group_map(
                    tool_groups_snapshot,
                    available_tools,
                )
            _log_step(
                "standard_skill_runtime_injected",
                enabled=bool(standard_skill_runtime_trace.get("enabled")),
                reason=str(standard_skill_runtime_trace.get("reason", "") or ""),
                tool_names=list(standard_skill_runtime_trace.get("tool_names", []) or []),
                runtime_visible_count=len(available_tools),
            )
            _log_step(
                "target_md_skill_resolved",
                enabled=bool(target_md_skill),
                provider_skill_name=(
                    str(target_md_skill.get("provider_skill_name", "") or "")
                    if isinstance(target_md_skill, dict)
                    else ""
                ),
                qualified_name=(
                    ""
                    if isinstance(target_md_skill, dict)
                    and str(target_md_skill.get("provider_skill_name", "") or "").strip()
                    else (
                        str(target_md_skill.get("qualified_name", "") or "")
                        if isinstance(target_md_skill, dict)
                        else ""
                    )
                ),
                loaded_instructions=bool(
                    isinstance(target_md_skill, dict)
                    and str(target_md_skill.get("instructions", "") or "").strip()
                ),
                workflow_context_entries=len(
                    (
                        target_md_skill.get("workflow_context", {}).get(
                            "recent_tool_metadata", []
                        )
                        if isinstance(target_md_skill, dict)
                        else []
                    )
                ),
            )
            if (
                turn_action_requires_tool_execution(tool_intent_plan)
                and not bool(standard_skill_runtime_trace.get("enabled"))
                and toolset_has_only_coordination_support_tools(available_tools)
            ):
                available_tools = []
                tool_intent_plan = ToolIntentPlan(
                    action=ToolIntentAction.DIRECT_ANSWER,
                    unavailable_runtime_capability=True,
                    reason=(
                        "No executable provider, skill, or tool is available; "
                        "coordination-only helpers are not enough to perform this request."
                    ),
                )
                tool_gate_decision = self._build_tool_gate_decision_from_intent_plan(
                    tool_intent_plan,
                    available_tools=available_tools,
                )
                runtime_allowed_tool_names = []
                if isinstance(deps.extra, dict):
                    deps.extra["tools_snapshot"] = []
                    deps.extra["tools_snapshot_authoritative"] = True
                    deps.extra["runtime_allowed_tool_names"] = []
                    deps.extra["tool_groups_snapshot"] = {}
                _log_step(
                    "coordination_only_toolset_dropped",
                    reason="no_executable_runtime_capability",
                )
            tool_match_result = CapabilityMatcher(available_tools=available_tools).match(
                tool_gate_decision.suggested_tool_classes
            )
            logger.warning(
                "tool_intent decision: session=%s action=%s policy=%s needs_external=%s needs_live_data=%s suggested=%s candidates=%s",
                session_key,
                tool_intent_plan.action.value if tool_intent_plan is not None else "llm_first",
                tool_gate_decision.policy.value,
                bool(tool_gate_decision.needs_external_system),
                bool(tool_gate_decision.needs_live_data),
                list(tool_gate_decision.suggested_tool_classes),
                [
                    str(getattr(candidate, "name", "") or "").strip()
                    for candidate in tool_match_result.tool_candidates
                    if str(getattr(candidate, "name", "") or "").strip()
                ],
            )
            _log_step(
                "tool_gate_decided",
                action=tool_intent_plan.action.value if tool_intent_plan is not None else "llm_first",
                policy=tool_gate_decision.policy.value,
                needs_tool=bool(tool_gate_decision.needs_tool),
                needs_external=bool(tool_gate_decision.needs_external_system),
                needs_live_data=bool(tool_gate_decision.needs_live_data),
                suggested_classes=list(tool_gate_decision.suggested_tool_classes),
                candidate_count=len(tool_match_result.tool_candidates),
                missing_capabilities=list(tool_match_result.missing_capabilities),
            )
            tool_execution_required = turn_action_requires_tool_execution(tool_intent_plan)
            reasoning_retry_limit = self.REASONING_ONLY_MAX_RETRIES
            if tool_execution_required:
                reasoning_retry_limit = min(reasoning_retry_limit, 1)
            self._inject_tool_policy(
                deps=deps,
                intent_plan=tool_intent_plan,
                available_tools=available_tools,
            )
            _log_step(
                "tool_policy_injected",
                tool_execution_required=tool_execution_required,
                reasoning_retry_limit=reasoning_retry_limit,
            )
            prompt_mode = select_execution_prompt_mode(
                intent_action=tool_intent_plan.action.value if tool_intent_plan is not None else "",
                is_follow_up=used_follow_up_context,
                projected_tool_count=len(available_tools),
                has_target_md_skill=bool(target_md_skill),
            )
            explicit_tool_execution_target = select_explicit_tool_execution_target(
                intent_plan=tool_intent_plan,
                is_follow_up=used_follow_up_context,
                projected_tools=available_tools,
                has_target_md_skill=bool(target_md_skill),
            )
            if isinstance(explicit_tool_execution_target, dict):
                explicit_tool_execution_target = dict(explicit_tool_execution_target)
            _log_step(
                "execution_prompt_mode_selected",
                mode="explicit_tool_execution" if explicit_tool_execution_target else prompt_mode.value,
                projected_tool_count=len(available_tools),
                used_follow_up_context=used_follow_up_context,
                explicit_tool_name=(
                    str(explicit_tool_execution_target.get("name", "") or "").strip()
                    if isinstance(explicit_tool_execution_target, dict)
                    else ""
                ),
            )
            await self.runtime_events.trigger_tool_gate_evaluated(
                session_key=session_key,
                run_id=run_id,
                decision=tool_gate_decision,
            )
            await self.runtime_events.trigger_tool_matcher_resolved(
                session_key=session_key,
                run_id=run_id,
                decision=tool_gate_decision,
                match_result=tool_match_result,
            )

            if tool_execution_required and not available_tools:
                failure_message = (
                    "This turn requires real tool execution, but no executable tools remained "
                    "after policy and metadata filtering."
                )
                yield StreamEvent.runtime_update(
                    "failed",
                    failure_message,
                    metadata={"phase": "gate", "elapsed": round(time.monotonic() - start_time, 1)},
                )
                yield StreamEvent.error_event(failure_message)
                state["run_failed"] = True
                state["should_stop"] = True
                return

            if explicit_tool_execution_target is not None:
                prompt_builder_config = getattr(self.prompt_builder, "config", None)
                system_prompt = build_explicit_tool_execution_prompt(
                    tool=explicit_tool_execution_target,
                    response_language=getattr(prompt_builder_config, "response_language", None),
                    ui_locale=collect_ui_locale(deps),
                )
            else:
                system_prompt = build_system_prompt(
                    self.prompt_builder,
                    session=session,
                    deps=deps,
                    agent=runtime_agent or self.agent,
                    context_window_tokens=runtime_context_window,
                    prompt_mode=prompt_mode,
                )
                consume_prompt_warnings = getattr(self.prompt_builder, "consume_warnings", None)
                if callable(consume_prompt_warnings):
                    for warning_message in consume_prompt_warnings():
                        if not self._should_surface_prompt_warning(warning_message):
                            logger.debug("Suppressing prompt-context warning: %s", warning_message)
                            continue
                        yield StreamEvent.runtime_update(
                            "warning",
                            warning_message,
                            metadata={
                                "phase": "prompt_context",
                                "elapsed": round(time.monotonic() - start_time, 1),
                            },
                        )

            if self.hooks:
                prompt_ctx = await self.hooks.trigger(
                    "before_prompt_build",
                    {
                        "session_key": session_key,
                        "user_message": user_message,
                        "system_prompt": system_prompt,
                    },
                )
                system_prompt = prompt_ctx.get("system_prompt", system_prompt)

            active_memory_allowed_for_turn = (
                explicit_tool_execution_target is None
                and not tool_execution_required
                and not bool(getattr(tool_gate_decision, "needs_tool", False))
            )
            if active_memory_allowed_for_turn:
                # Active memory is intentionally injected only after tool
                # routing has declined to act. That keeps user preferences from
                # changing skill/provider/tool selection while still allowing
                # response UX adaptation for direct answers.
                active_memory = getattr(self, "active_memory", None)
                if active_memory is not None:
                    try:
                        active_memory_result = await active_memory.recall(
                            deps=deps,
                            session_key=session_key,
                            user_message=user_message,
                        )
                    except Exception as exc:
                        logger.warning("active memory recall failed open: %s", exc)
                        active_memory_result = None
                    if active_memory_result is not None and isinstance(deps.extra, dict):
                        deps.extra["active_memory"] = {
                            "status": str(getattr(active_memory_result, "status", "") or ""),
                            "elapsed_ms": int(getattr(active_memory_result, "elapsed_ms", 0) or 0),
                            "result_count": int(getattr(active_memory_result, "result_count", 0) or 0),
                        }
                    active_context = (
                        str(getattr(active_memory_result, "context", "") or "").strip()
                        if active_memory_result is not None
                        else ""
                    )
                    if active_context:
                        system_prompt = f"{active_context}\n\n{system_prompt}"
                        _log_step(
                            "active_memory_injected",
                            status=str(getattr(active_memory_result, "status", "") or ""),
                            result_count=int(getattr(active_memory_result, "result_count", 0) or 0),
                            elapsed_ms=int(getattr(active_memory_result, "elapsed_ms", 0) or 0),
                        )
                    elif active_memory_result is not None:
                        _log_step(
                            "active_memory_skipped",
                            status=str(getattr(active_memory_result, "status", "") or ""),
                            elapsed_ms=int(getattr(active_memory_result, "elapsed_ms", 0) or 0),
                        )
            elif explicit_tool_execution_target is None and isinstance(deps.extra, dict):
                deps.extra["active_memory"] = {
                    "status": "tool_selection_skipped",
                    "elapsed_ms": 0,
                    "result_count": 0,
                }
                _log_step("active_memory_skipped", status="tool_selection_skipped", elapsed_ms=0)

            if message_history and self.compaction.should_compact(
                message_history,
                session,
                context_window_override=runtime_context_window,
            ):
                if self.hooks:
                    await self.hooks.trigger(
                        "before_compaction",
                        {
                            "session_key": session_key,
                            "message_count": len(message_history),
                        },
                    )
                yield StreamEvent.compaction_start()
                compressed_history = await self.compaction.compact(message_history, session)
                message_history = self.history.normalize_messages(compressed_history)
                context_history_for_hooks = list(message_history)
                await session_manager.mark_compacted(session_key)
                compaction_applied = True
                yield StreamEvent.compaction_end()
                if self.hooks:
                    await self.hooks.trigger(
                        "after_compaction",
                        {
                            "session_key": session_key,
                            "message_count": len(message_history),
                        },
                    )

            # -- hook:before_agent_start --
            if self.hooks:
                start_ctx = await self.hooks.trigger(
                    "before_agent_start",
                    {
                        "session_key": session_key,
                        "user_message": user_message,
                    },
                )
                user_message = start_ctx.get("user_message", user_message)
            session_message_history = list(message_history)
            runtime_message_history = self._build_runtime_message_history_for_turn(
                session_message_history=session_message_history,
                used_follow_up_context=used_follow_up_context,
                intent_plan=tool_intent_plan,
            )
            runtime_base_history_len = len(runtime_message_history)
            persist_run_output_start_index = len(session_message_history)
            if runtime_base_history_len != len(session_message_history):
                _log_step(
                    "runtime_message_history_trimmed",
                    session_history_count=len(session_message_history),
                    runtime_history_count=runtime_base_history_len,
                    used_follow_up_context=used_follow_up_context,
                    action=getattr(tool_intent_plan, "action", None).value if tool_intent_plan else "",
                )
        finally:
            resolved_runtime_message_history = (
                list(runtime_message_history)
                if runtime_message_history is not None
                else list(message_history)
            )
            resolved_session_message_history = (
                list(session_message_history)
                if session_message_history is not None
                else list(message_history)
            )
            state.update({
                "session_key": session_key,
                "user_message": user_message,
                "deps": deps,
                "max_tool_calls": max_tool_calls,
                "timeout_seconds": timeout_seconds,
                "_token_failover_attempt": _token_failover_attempt,
                "_emit_lifecycle_bounds": _emit_lifecycle_bounds,
                "start_time": start_time,
                "tool_calls_count": tool_calls_count,
                "compaction_applied": compaction_applied,
                "thinking_emitter": thinking_emitter,
                "persist_override_messages": persist_override_messages,
                "persist_override_base_len": persist_override_base_len,
                "runtime_agent": runtime_agent,
                "selected_token_id": selected_token_id,
                "release_slot": release_slot,
                "extra": extra,
                "run_id": run_id,
                "run_failed": run_failed,
                "message_history": message_history,
                "runtime_message_history": resolved_runtime_message_history,
                "session_message_history": resolved_session_message_history,
                "runtime_base_history_len": runtime_base_history_len if runtime_base_history_len is not None else len(resolved_runtime_message_history),
                "persist_run_output_start_index": persist_run_output_start_index if persist_run_output_start_index is not None else len(message_history),
                "system_prompt": system_prompt,
                "final_assistant": final_assistant,
                "context_history_for_hooks": context_history_for_hooks,
                "tool_call_summaries": tool_call_summaries,
                "session_title": session_title,
                "buffered_assistant_events": buffered_assistant_events,
                "assistant_output_streamed": assistant_output_streamed,
                "tool_request_message": tool_request_message,
                "model_user_message": model_user_message,
                "tool_intent_plan": tool_intent_plan,
                "tool_gate_decision": tool_gate_decision,
                "tool_match_result": tool_match_result,
                "current_model_attempt": current_model_attempt,
                "current_attempt_started_at": current_attempt_started_at,
                "current_attempt_has_text": current_attempt_has_text,
                "current_attempt_has_tool": current_attempt_has_tool,
                "reasoning_retry_count": reasoning_retry_count,
                "run_output_start_index": run_output_start_index,
                "tool_execution_required": tool_execution_required,
                "conversation_turn_plan": conversation_turn_plan,
                "buffer_direct_answer_output": (not tool_execution_required and not bool(available_tools)),
                "reasoning_retry_limit": reasoning_retry_limit,
                "model_stream_timed_out": model_stream_timed_out,
                "model_timeout_error_message": model_timeout_error_message,
                "runtime_context_window_info": runtime_context_window_info,
                "runtime_context_guard": runtime_context_guard,
                "runtime_context_window": runtime_context_window,
                "session_manager": session_manager,
                "session": session,
                "transcript": transcript,
                "all_available_tools": all_available_tools,
                "tool_groups_snapshot": tool_groups_snapshot,
                "available_tools": available_tools,
                "toolset_filter_trace": toolset_filter_trace,
                "tool_projection_trace": tool_projection_trace,
                "used_toolset_fallback": used_toolset_fallback,
                "metadata_candidates": metadata_candidates,
                "ranking_trace": ranking_trace,
                "artifact_goal": artifact_goal,
                "prompt_mode": prompt_mode,
                "selector_elapsed_ms": selector_elapsed_ms,
                "selector_outcome": selector_outcome,
                "selector_attempted": selector_attempted,
                "selector_failed": capability_selector_failed,
            })

    @staticmethod
    def _build_runtime_message_history_for_turn(
        *,
        session_message_history: list[dict[str, Any]],
        used_follow_up_context: bool,
        intent_plan: ToolIntentPlan | None,
    ) -> list[dict[str, Any]]:
        if not session_message_history:
            return []
        return list(session_message_history)
