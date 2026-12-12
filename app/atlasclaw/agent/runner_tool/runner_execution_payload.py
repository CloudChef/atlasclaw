# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import re
from typing import Any, Optional

from app.atlasclaw.agent.prompt_sections import build_response_language
from app.atlasclaw.agent.runner_prompt_context import collect_ui_locale
from app.atlasclaw.agent.runner_tool.runner_agent_override import resolve_override_tools
from app.atlasclaw.core.deps import SkillDeps


def _provider_auth_diagnostic_message(diagnostic: dict[str, Any] | None) -> str:
    if not isinstance(diagnostic, dict):
        return ""
    if bool(diagnostic.get("missing_user_token")):
        return (
            "Provider authentication diagnostic: the requested provider service is currently "
            "unavailable because the user's personal provider access credential "
            "is not configured. Tell the user to configure it in personal account settings, "
            "then retry."
        )
    if bool(diagnostic.get("user_token_configured")):
        return (
            "Provider authentication diagnostic: the requested provider service is currently "
            "unavailable because the user's personal provider access credential "
            "was rejected or may be invalid or expired. Tell the user to update it in personal "
            "account settings, then retry."
        )
    if bool(diagnostic.get("contact_admin")):
        return (
            "Provider authentication diagnostic: the requested provider service is currently "
            "unavailable because the provider instance is not configured or authorized for "
            "runtime access. Tell the user to contact an administrator, then retry."
        )
    return ""


def provider_auth_diagnostic_user_message(diagnostic: dict[str, Any] | None) -> str:
    """Return a concise user-facing provider authentication message."""
    if not isinstance(diagnostic, dict):
        return ""
    if bool(diagnostic.get("missing_user_token")):
        return (
            "The requested provider service is unavailable because your personal provider "
            "access credential is not configured. Configure it in personal "
            "account settings, then retry."
        )
    if bool(diagnostic.get("user_token_configured")):
        return (
            "The requested provider service is unavailable because your personal provider "
            "access credential was rejected, invalid, or expired. Update it "
            "in personal account settings, then retry."
        )
    if bool(diagnostic.get("contact_admin")):
        return (
            "The requested provider service is unavailable because the provider instance is "
            "not configured or authorized for runtime access. Contact an administrator, then retry."
        )
    return ""


def _provider_auth_system_instruction(diagnostic: dict[str, Any] | None) -> str:
    if not isinstance(diagnostic, dict):
        return (
            "If the tool failure indicates missing, rejected, invalid, or expired provider "
            "authentication or access credentials, first say the service the user is trying "
            "to use is currently unavailable. Do not expose backend setup details, internal "
            "field names, low-level credential mechanics, or configuration file paths. If a "
            "user-owned personal provider access credential is not configured or may be "
            "invalid/expired, ask the user to configure or update it in personal account "
            "settings. For provider instance or server-side configuration problems, "
            "or when the credential owner is unclear, tell the user to contact an "
            "administrator. Do not ask diagnostic questions about backend setup, and do not "
            "ask the user to paste access credentials into chat."
        )
    if bool(diagnostic.get("missing_user_token")):
        return (
            "The provider authentication diagnostic for this turn is authoritative: the "
            "user's personal provider access credential is not configured. "
            "Tell the user the requested service is currently unavailable and ask them to "
            "configure the provider access credential or token in personal account settings, "
            "then retry. Do not mention contacting an administrator."
        )
    if bool(diagnostic.get("user_token_configured")):
        return (
            "The provider authentication diagnostic for this turn is authoritative: the "
            "user's personal provider access credential was rejected or may "
            "be invalid or expired. Tell the user the requested service is currently "
            "unavailable and ask them to update the provider access credential or token in "
            "personal account settings, then retry. Do not mention contacting an administrator."
        )
    if bool(diagnostic.get("contact_admin")):
        return (
            "The provider authentication diagnostic for this turn is authoritative: the "
            "provider instance is not configured or authorized for runtime access. Tell the "
            "user the requested service is currently unavailable and ask them to contact an "
            "administrator. Do not mention personal credential setup."
        )
    return ""


def _looks_like_provider_auth_failure(value: Any) -> bool:
    text = str(value or "").strip().lower()
    if not text:
        return False
    has_http_auth_status = any(
        marker in text
        for marker in (
            "http 401",
            "status 401",
            "401 unauthorized",
        )
    )
    has_explicit_auth_failure = bool(
        re.search(
            r"\b(authentication|credentials?|access tokens?|provider tokens?|tokens?)\b"
            r".{0,48}\b(not configured|not available|missing|required|unavailable|rejected|invalid|expired|denied|failed)\b",
            text,
            flags=re.DOTALL,
        )
        or re.search(
            r"\b(not configured|missing|required|rejected|invalid|expired|denied|failed)\b"
            r".{0,32}\b(authentication|credentials?|access tokens?|provider tokens?|tokens?)\b",
            text,
            flags=re.DOTALL,
        )
        or re.search(
            r"\bprovider (instance|configuration)\b.{0,48}"
            r"\b(not configured|not available|missing|unavailable|unauthorized)\b",
            text,
            flags=re.DOTALL,
        )
    )
    return has_http_auth_status or has_explicit_auth_failure


def _sanitize_provider_auth_text(value: Any, diagnostic: dict[str, Any] | None) -> str:
    text = str(value or "").strip()
    diagnostic_message = _provider_auth_diagnostic_message(diagnostic)
    if diagnostic_message and _looks_like_provider_auth_failure(text):
        return diagnostic_message
    return text


def select_provider_auth_diagnostic(
    *,
    extra: Any,
    attempted_tools: list[dict[str, Any]] | list[str] | None = None,
    failure_reasons: list[str] | None = None,
    tool_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Pick a request-scoped provider-auth diagnostic for failed tool output."""
    if not isinstance(extra, dict):
        return None
    diagnostics = extra.get("provider_auth_diagnostics")
    if not isinstance(diagnostics, dict) or not diagnostics:
        return None

    evidence_texts = [str(reason or "") for reason in (failure_reasons or [])]
    for result in tool_results or []:
        if isinstance(result, dict):
            evidence_texts.append(str(result.get("content", "") or ""))
    if not evidence_texts or not any(
        _looks_like_provider_auth_failure(text) for text in evidence_texts
    ):
        return None

    attempted_tool_names: set[str] = set()
    for item in attempted_tools or []:
        if isinstance(item, dict):
            tool_name = str(item.get("name", "") or item.get("tool_name", "")).strip()
        else:
            tool_name = str(item or "").strip()
        if tool_name:
            attempted_tool_names.add(tool_name)

    provider_types: set[str] = set()
    tools_snapshot = extra.get("tools_snapshot")
    if isinstance(tools_snapshot, list) and attempted_tool_names:
        for tool in tools_snapshot:
            if not isinstance(tool, dict):
                continue
            tool_name = str(tool.get("name", "") or "").strip()
            if tool_name not in attempted_tool_names:
                continue
            provider_type = str(tool.get("provider_type", "") or "").strip().lower()
            if provider_type:
                provider_types.add(provider_type)

    selected_instance_names = {
        str(extra.get("provider_instance_name", "") or "").strip().casefold()
    }
    selections = extra.get("provider_instance_selections")
    if isinstance(selections, dict):
        selected_instance_names.update(
            str(value or "").strip().casefold()
            for value in selections.values()
            if str(value or "").strip()
        )
    selected_instance_names.discard("")

    candidates: list[dict[str, Any]] = []
    for provider_type, instances in diagnostics.items():
        normalized_provider_type = str(provider_type or "").strip().lower()
        if provider_types and normalized_provider_type not in provider_types:
            continue
        if not isinstance(instances, dict):
            continue
        for instance_name, diagnostic in instances.items():
            normalized_instance_name = str(instance_name or "").strip()
            if (
                selected_instance_names
                and normalized_instance_name.casefold() not in selected_instance_names
            ):
                continue
            if isinstance(diagnostic, dict):
                candidates.append(
                    {
                        **diagnostic,
                        "provider_type": normalized_provider_type,
                        "instance_name": normalized_instance_name,
                    }
                )

    if not candidates:
        # Do not borrow diagnostics from unrelated providers; generic failure text
        # is safer than telling the user to fix the wrong credential.
        return None
    for diagnostic in candidates:
        if bool(diagnostic.get("missing_user_token")):
            return diagnostic
    for diagnostic in candidates:
        if bool(diagnostic.get("user_token_configured")):
            return diagnostic
    return candidates[0]


def _provider_auth_diagnostic_candidates(extra: Any) -> list[dict[str, Any]]:
    if not isinstance(extra, dict):
        return []
    diagnostics = extra.get("provider_auth_diagnostics")
    if not isinstance(diagnostics, dict) or not diagnostics:
        return []

    candidates: list[dict[str, Any]] = []
    for provider_type, instances in diagnostics.items():
        normalized_provider_type = str(provider_type or "").strip().lower()
        if not normalized_provider_type or not isinstance(instances, dict):
            continue
        for instance_name, diagnostic in instances.items():
            if not isinstance(diagnostic, dict):
                continue
            normalized_instance_name = str(
                diagnostic.get("instance_name") or instance_name or ""
            ).strip()
            if not normalized_instance_name:
                continue
            candidates.append(
                {
                    **diagnostic,
                    "provider_type": str(
                        diagnostic.get("provider_type") or normalized_provider_type
                    ).strip().lower(),
                    "instance_name": normalized_instance_name,
                }
            )
    return candidates


def _provider_auth_diagnostic_matches_plan(
    diagnostic: dict[str, Any],
    intent_plan: Any,
) -> bool:
    provider_type = str(diagnostic.get("provider_type", "") or "").strip().lower()
    instance_name = str(diagnostic.get("instance_name", "") or "").strip()
    if not provider_type or not instance_name:
        return False

    target_instances = {
        str(item or "").strip().lower()
        for item in getattr(intent_plan, "target_provider_instances", []) or []
        if str(item or "").strip()
    }
    target_types = {
        str(item or "").strip().lower()
        for item in getattr(intent_plan, "target_provider_types", []) or []
        if str(item or "").strip()
    }
    qualified_instance = f"{provider_type}.{instance_name}".lower()
    if target_instances:
        return qualified_instance in target_instances or instance_name.lower() in target_instances
    if target_types:
        return provider_type in target_types
    return False


def select_no_runtime_provider_auth_diagnostic(
    *,
    extra: Any,
    intent_plan: Any = None,
) -> dict[str, Any] | None:
    """Pick a provider-auth diagnostic when no runtime tool survived projection."""
    candidates = _provider_auth_diagnostic_candidates(extra)
    if not candidates:
        return None

    if intent_plan is not None:
        scoped = [
            diagnostic
            for diagnostic in candidates
            if _provider_auth_diagnostic_matches_plan(diagnostic, intent_plan)
        ]
        if scoped:
            candidates = scoped
        elif (
            getattr(intent_plan, "target_provider_instances", None)
            or getattr(intent_plan, "target_provider_types", None)
        ):
            return None
    elif len(candidates) != 1:
        return None

    if len(candidates) != 1:
        missing_user_token = [
            diagnostic for diagnostic in candidates if bool(diagnostic.get("missing_user_token"))
        ]
        if len(missing_user_token) == 1:
            return missing_user_token[0]
        configured_user_token = [
            diagnostic for diagnostic in candidates if bool(diagnostic.get("user_token_configured"))
        ]
        if len(configured_user_token) == 1:
            return configured_user_token[0]
        return None
    return candidates[0]


def build_finalize_payload(
    *,
    user_message: str,
    tool_results: list[dict[str, Any]],
    provider_auth_diagnostic: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build a minimal final-answer payload for a tool-backed turn."""
    evidence_lines: list[str] = []
    for item in tool_results or []:
        if not isinstance(item, dict):
            continue
        tool_name = str(item.get("tool_name", "") or "").strip() or "tool"
        content = _sanitize_provider_auth_text(item.get("content", ""), provider_auth_diagnostic)
        if not content:
            continue
        evidence_lines.append(f"- {tool_name}: {content}")

    if not evidence_lines:
        evidence_lines.append("- tool: no tool output available")

    provider_auth_instruction = _provider_auth_system_instruction(provider_auth_diagnostic)
    return {
        "system_prompt": (
            "You are the assistant. Produce a concise markdown answer using only the supplied tool evidence. "
            "Do not fabricate facts or mention hidden reasoning. "
            "If a Provider authentication diagnostic appears in the supplied evidence, follow that diagnostic exactly: "
            "when it says a personal provider access credential is not configured, rejected, invalid, or expired, "
            "do not also tell the user to contact an administrator; "
            "when it says to contact an administrator, do not also mention personal credential setup. "
            f"{provider_auth_instruction} "
            "Do not add wrapper headings like 'Answer' or 'Result' unless the user explicitly asked for them."
        ),
        "user_prompt": (
            f"User request:\n{str(user_message or '').strip()}\n\n"
            f"Tool evidence:\n{chr(10).join(evidence_lines)}\n\n"
            "Return concise markdown. Use bullets or short paragraphs when helpful. "
            "If there are source links in the evidence, keep them as markdown links.\n"
        ),
    }


def build_direct_answer_recovery_payload(
    *,
    user_message: str,
    invalid_output: str,
    workflow_system_prompt: str = "",
) -> dict[str, str]:
    """Build a recovery payload for direct-answer turns that emitted fake tool markup.

    An authorized context-only workflow must retain its generated workflow prompt during
    recovery. Otherwise the recovery model sees an intentionally empty tool list as proof
    that the provider capability is unavailable and returns a false capability error.
    """
    invalid_preview = str(invalid_output or "").strip() or "(empty draft)"
    active_workflow_prompt = str(workflow_system_prompt or "").strip()
    if active_workflow_prompt:
        system_prompt = (
            f"{active_workflow_prompt}\n\n"
            "## Direct Answer Recovery\n\n"
            "The current provider and skill workflow remains authorized and active. Tool execution "
            "is paused only for this recovery call. Do not claim that any provider, skill, or tool "
            "is missing or unavailable.\n"
            "Discard the invalid tool-style draft and respond with the next clarification, input "
            "summary, draft, or confirmation required by the active workflow. Do not emit tool-call "
            "markup, XML tags, pseudo tool invocations, or claim that an external action succeeded "
            "or failed. Return a concise markdown answer."
        )
    else:
        system_prompt = (
            "You are the assistant. No tools are available in this turn.\n"
            "Answer the user directly from model knowledge.\n"
            "Do not emit tool-call markup, XML tags, or pseudo tool invocations such as "
            "<tool_call>, <web_search>, or similar placeholders.\n"
            "Important terminology: `provider`, `skill`, and `tool` are runtime nouns. "
            "MUST NOT translate, paraphrase, or replace these three words.\n"
            "Do not mention hidden reasoning. Do not say you searched the web unless real tool "
            "evidence exists in this run.\n"
            "If the user asks for an action or fact that depends on an external provider, "
            "private system, or unavailable capability, say you cannot perform or verify it "
            "because no provider, skill, or tool is available.\n"
            "For that unavailable-capability answer, keep it "
            "to one concise sentence. It must explicitly include the runtime words "
            "`provider`, `skill`, and `tool`, and say AtlasClaw cannot perform or verify "
            "the requested operation.\n"
            "Phrase the missing access explicitly as no available/configured/authorized "
            "`provider`, `skill`, or `tool` (for example in English: `no available provider, "
            "skill, or tool is configured or authorized`; in Chinese: `当前没有可用的对应 "
            "provider、skill 或 tool（未配置或无权限）`).\n"
            "Do not expose internal evidence terms such as `same-run tool evidence`; the "
            "user-facing reason is simply that no provider, skill, or tool is available.\n"
            "Do not mention deployment modes, role identifiers, external-system categories, "
            "or out-of-band places where the user might perform the operation.\n"
            "Answer only the current user request; do not continue, summarize, or confirm a "
            "prior external-system workflow unless the current request explicitly asks for that.\n"
            "Never present unavailable external-system state, evidence, or side effects as "
            "real unless tool output from this turn explicitly proves them.\n"
            "Do not turn missing capability into an external-system fact: without explicit tool output "
            "from this turn, do not say records are absent, results are empty, an object does not exist, "
            "an operation succeeded or failed, or logs, timestamps, statuses, and verification evidence exist.\n"
            "Return a concise markdown answer."
        )
    return {
        "system_prompt": system_prompt,
        "user_prompt": (
            f"User request:\n{str(user_message or '').strip()}\n\n"
            f"Discard this invalid draft:\n{invalid_preview}\n\n"
            "Rewrite it as a normal user-facing answer with no tool markup."
        ),
    }


def build_no_runtime_capability_answer(
    provider_auth_diagnostic: dict[str, Any] | None = None,
) -> str:
    """Return the canonical fail-closed answer for unavailable runtime capability."""
    provider_auth_message = provider_auth_diagnostic_user_message(provider_auth_diagnostic)
    if provider_auth_message:
        return provider_auth_message
    return (
        "No provider, skill, or tool is available, so AtlasClaw cannot execute "
        "or verify this operation."
    )


def build_conversation_planning_failure_answer() -> str:
    """Return a neutral fail-closed answer when turn planning is invalid."""
    return (
        "AtlasClaw could not safely determine an execution path for this request. "
        "No external action was executed. Rephrase the request and try again."
    )


def build_lookup_dump_recovery_payload(
    *,
    user_message: str,
    invalid_output: str,
    tool_results: list[dict[str, Any]],
    workflow_notes: list[str] | None = None,
) -> dict[str, str]:
    """Build a recovery payload for hidden workflow-lookup dumps echoed by the model."""
    evidence_lines: list[str] = []
    for item in tool_results or []:
        if not isinstance(item, dict):
            continue
        tool_name = str(item.get("tool_name", "") or "").strip() or "tool"
        content = str(item.get("content", "") or "").strip()
        if not content:
            continue
        compact_content = content[:5000].rstrip()
        if len(content) > 5000:
            compact_content = f"{compact_content}\n...[truncated]"
        indented_content = compact_content.replace("\n", "\n  ")
        evidence_lines.append(f"- {tool_name}:\n  {indented_content}")
    if not evidence_lines:
        evidence_lines.append("- tool: no usable lookup evidence was captured")

    note_lines = [
        f"- {str(note).strip()}"
        for note in (workflow_notes or [])
        if str(note).strip()
    ]
    if not note_lines:
        note_lines.append("- none")

    invalid_preview = str(invalid_output or "").strip()[:1200] or "(empty draft)"
    return {
        "system_prompt": (
            "You are the assistant. The previous draft incorrectly echoed raw internal lookup metadata "
            "or knowledge-base evidence blocks.\n"
            "Use only the supplied tool evidence to answer or continue the workflow in natural language.\n"
            "Preserve decisions already made in the workflow notes instead of restarting from an earlier lookup step.\n"
            "Ask the next concise user-facing question or confirmation only when appropriate.\n"
            "Do not quote JSON, UUIDs, IDs, raw metadata dumps, or scaffolding phrases like 'Found N ...'.\n"
            "Do not start with a source heading, do not use the literal label 'Source:', and do not paste "
            "chunks shaped like '### ...' followed by '- Source: ...'.\n"
            "Answer the user's question directly first. Cite concise source paths only when they help the user.\n"
            "Do not call tools. Do not mention hidden reasoning."
        ),
        "user_prompt": (
            f"User request:\n{str(user_message or '').strip()}\n\n"
            f"Discard this invalid draft:\n{invalid_preview}\n\n"
            f"Workflow notes:\n{chr(10).join(note_lines)}\n\n"
            f"Tool evidence:\n{chr(10).join(evidence_lines)}\n\n"
            "Rewrite it as the next natural-language workflow response."
        ),
    }


class RunnerExecutionPayloadMixin:
    """Build prompt payloads and diagnostics for runner execution phases."""

    @staticmethod
    def _should_surface_prompt_warning(warning_message: Any) -> bool:
        normalized = str(warning_message or "").strip().lower()
        if not normalized:
            return False
        if normalized.startswith("missing bootstrap file:"):
            return False
        return True
    @classmethod
    def _build_llm_payload_profile(
        cls,
        *,
        system_prompt: str,
        user_message: str,
        message_history: list[dict],
    ) -> dict[str, Any]:
        system_text = str(system_prompt or "")
        user_text = str(user_message or "")
        history_rows = [cls._normalize_payload_message(row) for row in (message_history or [])]

        system_chars = len(system_text)
        user_chars = len(user_text)
        history_chars = sum(len(row) for row in history_rows)

        system_bytes = len(system_text.encode("utf-8", errors="ignore"))
        user_bytes = len(user_text.encode("utf-8", errors="ignore"))
        history_bytes = sum(len(row.encode("utf-8", errors="ignore")) for row in history_rows)

        total_chars = system_chars + user_chars + history_chars
        total_bytes = system_bytes + user_bytes + history_bytes
        estimated_tokens = cls._estimate_tokens_by_chars(total_chars)

        duplicate_message_count, duplicate_group_count = cls._count_duplicate_history_messages(
            history_rows
        )
        history_count = len(history_rows)
        duplicate_ratio = (
            round(float(duplicate_message_count) / float(history_count), 4)
            if history_count > 0
            else 0.0
        )
        max_history_message_chars = max((len(row) for row in history_rows), default=0)
        user_repeated_in_history = cls._has_user_message_duplicate_in_history(
            user_text,
            history_rows,
        )

        return {
            "system_prompt_chars": system_chars,
            "system_prompt_bytes": system_bytes,
            "history_message_count": history_count,
            "history_chars": history_chars,
            "history_bytes": history_bytes,
            "history_max_message_chars": max_history_message_chars,
            "history_duplicate_messages": duplicate_message_count,
            "history_duplicate_groups": duplicate_group_count,
            "history_duplicate_ratio": duplicate_ratio,
            "user_message_chars": user_chars,
            "user_message_bytes": user_bytes,
            "user_message_repeated_in_history": user_repeated_in_history,
            "total_chars": total_chars,
            "total_bytes": total_bytes,
            "estimated_tokens": estimated_tokens,
        }
    @staticmethod
    def _normalize_payload_message(message: Any) -> str:
        if not isinstance(message, dict):
            return str(message or "")
        role = str(message.get("role", "") or "").strip()
        content = message.get("content", "")
        if isinstance(content, (dict, list)):
            content_text = json.dumps(content, ensure_ascii=False, sort_keys=True)
        else:
            content_text = str(content or "")
        name = str(message.get("name", "") or "").strip()
        if name:
            return f"{role}:{name}:{content_text}"
        return f"{role}:{content_text}"
    @staticmethod
    def _estimate_tokens_by_chars(char_count: int) -> int:
        if char_count <= 0:
            return 0
        # Rough multilingual estimate for runtime observability.
        return max(1, int((char_count + 3) / 4))
    @staticmethod
    def _count_duplicate_history_messages(history_rows: list[str]) -> tuple[int, int]:
        if not history_rows:
            return 0, 0
        counts: dict[str, int] = {}
        for row in history_rows:
            normalized = " ".join(str(row or "").split()).strip()
            if not normalized:
                continue
            digest = hashlib.sha1(normalized.encode("utf-8", errors="ignore")).hexdigest()
            counts[digest] = counts.get(digest, 0) + 1
        duplicate_messages = sum(max(0, count - 1) for count in counts.values() if count > 1)
        duplicate_groups = sum(1 for count in counts.values() if count > 1)
        return duplicate_messages, duplicate_groups
    @staticmethod
    def _has_user_message_duplicate_in_history(user_message: str, history_rows: list[str]) -> bool:
        normalized_user = " ".join(str(user_message or "").split()).strip()
        if not normalized_user:
            return False
        user_entry = f"user:{normalized_user}"
        for row in history_rows:
            normalized_row = " ".join(str(row or "").split()).strip()
            if normalized_row == user_entry:
                return True
        return False
    @staticmethod
    def _merge_runtime_messages_with_session_prefix(
        *,
        session_message_history: list[dict],
        runtime_messages: list[dict],
        runtime_base_history_len: int,
        current_turn_user_message: str | None = None,
    ) -> list[dict]:
        """Merge trimmed runtime history back onto the persisted session prefix.

        Runtime model loops may intentionally see a smaller history slice than the
        persisted session transcript. For persistence, hooks, and final answer
        extraction we reconstruct the full turn-visible transcript by keeping the
        session prefix and appending only the new suffix produced in the runtime
        loop.

        PydanticAI may merge model messages or expand one persisted tool row into
        several normalized tool-result rows. The current-turn user message is the
        stable boundary across both transformations. Its latest matching occurrence
        is used so repeated text from separate fresh turns remains distinct.
        """
        session_prefix = list(session_message_history or [])
        normalized_runtime = list(runtime_messages or [])

        if not normalized_runtime:
            return session_prefix

        # --- Determine safe cut index ------------------------------------------------
        # The naive cut at ``runtime_base_history_len`` works when the roundtrip
        # dict→model→dict is count-stable.  When it isn't (pydantic-ai merges),
        # the user message from this turn may end up *before* that index.  We
        # detect this by checking if normalized_runtime[runtime_base_history_len-1:]
        # contains a user message that should be part of the new suffix.
        nominal_cut = max(0, min(int(runtime_base_history_len or 0), len(normalized_runtime)))

        if nominal_cut <= 0:
            return session_prefix + normalized_runtime

        current_user_content = str(current_turn_user_message or "").strip()
        if current_user_content:
            matching_current_user_indexes = [
                index
                for index, message in enumerate(normalized_runtime)
                if isinstance(message, dict)
                and str(message.get("role", "") or "").strip().lower() == "user"
                and str(message.get("content", "") or "").strip()
                == current_user_content
            ]
            if matching_current_user_indexes:
                current_turn_start = matching_current_user_indexes[-1]
                return session_prefix + normalized_runtime[current_turn_start:]

        # If the normalized prefix expanded, the fresh user message moves forward
        # from the nominal cut. Prefer that boundary before considering shrinkage.
        for index in range(nominal_cut, len(normalized_runtime)):
            candidate = normalized_runtime[index]
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("role", "") or "").strip().lower() != "user":
                continue
            return session_prefix + normalized_runtime[index:]

        # If the normalized prefix shrank, the fresh user message may move a few
        # rows behind the nominal cut. Preserve it regardless of repeated content.
        adjusted_cut = nominal_cut
        search_start = max(0, nominal_cut - 3)  # don't search too far back
        for idx in range(nominal_cut - 1, search_start - 1, -1):
            candidate = normalized_runtime[idx]
            if not isinstance(candidate, dict):
                continue
            if candidate.get("role") != "user":
                continue
            adjusted_cut = idx
            break

        return session_prefix + normalized_runtime[adjusted_cut:]
    async def run_single(
        self,
        user_message: str,
        deps: SkillDeps,
        *,
        system_prompt: Optional[str] = None,
        agent: Optional[Any] = None,
        allowed_tool_names: Optional[list[str]] = None,
        message_history: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        """Run a recovery call with the shared language policy and conversation context."""
        runtime_agent = agent or getattr(self, "agent", None)
        if runtime_agent is None:
            return "[Error: no runtime agent available]"
        prompt_config = getattr(getattr(self, "prompt_builder", None), "config", None)
        language_policy = build_response_language(
            response_language=getattr(prompt_config, "response_language", None),
            ui_locale=collect_ui_locale(deps),
        )
        if language_policy not in (system_prompt or ""):
            system_prompt = "\n\n".join(part for part in (system_prompt, language_policy) if part)
        override_factory = getattr(runtime_agent, "override", None)
        override_cm = nullcontext()
        override_tools = resolve_override_tools(
            agent=runtime_agent,
            allowed_tool_names=allowed_tool_names,
        )
        if callable(override_factory) and system_prompt:
            override_candidates = []
            if override_tools is not None:
                override_candidates.append({"instructions": system_prompt, "tools": override_tools})
                override_candidates.append({"system_prompt": system_prompt, "tools": override_tools})
            else:
                override_candidates.append({"instructions": system_prompt})
                override_candidates.append({"system_prompt": system_prompt})
            for override_kwargs in override_candidates:
                try:
                    override_cm = override_factory(**override_kwargs)
                    break
                except TypeError:
                    continue
        elif callable(override_factory) and override_tools is not None:
            try:
                override_cm = override_factory(tools=override_tools)
            except TypeError:
                override_cm = nullcontext()
        try:
            run_kwargs: dict[str, Any] = {"deps": deps}
            if message_history:
                run_kwargs["message_history"] = self.history.to_model_message_history(
                    message_history, image_inputs=deps.extra.get("_chat_image_inputs"),
                )
            from app.atlasclaw.core.chat_documents import compose_model_prompt
            from app.atlasclaw.agent.runner_tool.runner_execution_runtime import _usage_limits_for_deps

            model_prompt = compose_model_prompt(
                user_message, deps.extra, run_kwargs.get("message_history"),
            )
            usage_limits = _usage_limits_for_deps(deps)
            if usage_limits is not None:
                run_kwargs["usage_limits"] = usage_limits
            if hasattr(override_cm, "__aenter__"):
                async with override_cm:
                    result = await runtime_agent.run(model_prompt, **run_kwargs)
            else:
                with override_cm:
                    result = await runtime_agent.run(model_prompt, **run_kwargs)
            return result.output if hasattr(result, "output") else str(result)
        except Exception as e:
            return f"[Error: {str(e)}]"
