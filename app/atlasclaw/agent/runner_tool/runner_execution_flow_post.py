# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from urllib.parse import parse_qs, unquote, urlparse

from app.atlasclaw.agent.plaintext_tool_calls import looks_like_plaintext_tool_call_attempt
from app.atlasclaw.agent.runner_tool.runner_execution_payload import (
    build_conversation_planning_failure_answer,
    build_direct_answer_recovery_payload,
    build_lookup_dump_recovery_payload,
    build_no_runtime_capability_answer,
    provider_auth_diagnostic_user_message,
    select_no_runtime_provider_auth_diagnostic,
    select_provider_auth_diagnostic,
)
from app.atlasclaw.agent.runner_tool.runner_llm_routing import messages_satisfy_artifact_goal
from app.atlasclaw.agent.runner_tool.runner_tool_result_mode import has_hidden_lookup_result_content
from app.atlasclaw.agent.runner_tool.runner_tool_messages import overlay_synthetic_tool_messages
from app.atlasclaw.agent.runner_tool.runner_tool_projection import (
    turn_has_real_tool_execution,
    turn_action_requires_tool_execution,
)
from app.atlasclaw.agent.stream import StreamEvent

logger = logging.getLogger(__name__)

_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def _ensure_complete_final_model_response(messages: Any) -> None:
    """Reject a final model response marked as truncated or filtered."""
    if not isinstance(messages, (list, tuple)):
        return
    for message in reversed(messages):
        if message is None:
            continue
        kind = message.get("kind") if isinstance(message, dict) else getattr(message, "kind", None)
        is_assistant_dict = isinstance(message, dict) and message.get("role") in {"assistant", "model"}
        if kind == "response" or is_assistant_dict or type(message).__name__ == "ModelResponse":
            reason = message.get("finish_reason") if isinstance(message, dict) else getattr(message, "finish_reason", None)
            value = getattr(reason, "value", reason)
            if str(value or "").lower() in {"length", "content_filter", "error"}:
                raise RuntimeError(f"Model response is incomplete (finish_reason={value})")
            return


class RunnerExecutionFlowPostMixin:
    """Finalize runner output, evidence checks, and recovery responses."""

    @staticmethod
    def _remove_hidden_single_choice_pairs(
        *,
        messages: list[dict[str, Any]],
        hidden_pairs: list[Any],
    ) -> list[dict[str, Any]]:
        """Remove exact internal single-choice prompt/reply pairs before persistence."""
        visible_messages = list(messages)
        for hidden_pair in hidden_pairs:
            if not isinstance(hidden_pair, dict):
                continue
            assistant_text = str(hidden_pair.get("assistant", "") or "")
            user_text = str(hidden_pair.get("user", "") or "")
            for index in range(len(visible_messages) - 1, 0, -1):
                current = visible_messages[index]
                previous = visible_messages[index - 1]
                if not isinstance(current, dict) or not isinstance(previous, dict):
                    continue
                if (
                    str(current.get("role", "") or "").strip().lower() == "user"
                    and str(current.get("content", "") or "") == user_text
                    and str(previous.get("role", "") or "").strip().lower()
                    == "assistant"
                    and str(previous.get("content", "") or "") == assistant_text
                ):
                    del visible_messages[index - 1 : index + 1]
                    break
        return visible_messages

    @staticmethod
    def _strip_workspace_download_link_paths(answer: str, download_keys: list[str] | set[str]) -> str:
        """Replace generated-file markdown links with filename-only text."""
        if not answer or not download_keys:
            return answer

        normalized_keys = {
            str(key or "").strip().replace("\\", "/")
            for key in download_keys
            if str(key or "").strip()
        }
        if not normalized_keys:
            return answer
        download_names = {Path(key).name for key in normalized_keys if Path(key).name}

        def _target_matches_download(raw_target: str) -> str:
            target = str(raw_target or "").strip().strip("<>").replace("\\", "/")
            if not target:
                return ""
            parsed = urlparse(target)
            if parsed.query:
                params = parse_qs(parsed.query)
                for key in ("path", "file", "filename"):
                    for item in params.get(key, []):
                        item_name = Path(unquote(item).replace("\\", "/")).name
                        if item_name in download_names:
                            return item_name
            if parsed.scheme:
                if parsed.scheme.lower() in {"http", "https", "mailto"}:
                    return ""
                if target.lower().startswith("workspace://"):
                    target = target.split("://", 1)[1]
                else:
                    target = target.split(":", 1)[1]
            if target.startswith("./"):
                target = target[2:]
            target = unquote(target).strip()
            if not target:
                return ""
            target_name = Path(target).name
            if target in normalized_keys or target_name in download_names:
                return target_name
            return ""

        def _replace(match: re.Match[str]) -> str:
            filename = _target_matches_download(match.group(2))
            return filename or match.group(0)

        return _MARKDOWN_LINK_RE.sub(_replace, answer)

    def _schedule_background_post_success_task(self, task: asyncio.Task[Any]) -> None:
        background_tasks = getattr(self, "_background_post_success_tasks", None)
        if background_tasks is None:
            background_tasks = set()
            setattr(self, "_background_post_success_tasks", background_tasks)
        background_tasks.add(task)
        task.add_done_callback(self._on_background_post_success_done)

    def _on_background_post_success_done(self, task: asyncio.Task[Any]) -> None:
        background_tasks = getattr(self, "_background_post_success_tasks", None)
        if isinstance(background_tasks, set):
            background_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.warning("Background post-success side effect failed: %s", exc)

    async def _await_background_post_success_tasks(self) -> None:
        background_tasks = list(getattr(self, "_background_post_success_tasks", set()) or [])
        if not background_tasks:
            return
        await asyncio.gather(*background_tasks, return_exceptions=True)

    def _schedule_post_success_side_effects(
        self,
        *,
        state: dict[str, Any],
        _log_step: Any,
        session_key: str,
        run_id: str,
        session_manager: Any,
        persist_messages: list[dict[str, Any]],
        final_assistant: str,
        final_messages: list[dict[str, Any]],
        session: Any,
        user_message: str,
        system_prompt: str,
        tool_call_summaries: list[dict[str, Any]],
    ) -> None:
        persist_user_metadata = self._persist_user_message_metadata_from_deps(state.get("deps"))

        async def _run_post_success_side_effects() -> None:
            _log_step("post_success_background_side_effects_start")
            llm_completed_task = asyncio.create_task(
                self.runtime_events.trigger_llm_completed(
                    session_key=session_key,
                    run_id=run_id,
                    assistant_message=final_assistant,
                )
            )
            persist_transcript_task = asyncio.create_task(
                session_manager.persist_transcript(session_key, persist_messages)
            )
            llm_completed_result, persist_result = await asyncio.gather(
                llm_completed_task,
                persist_transcript_task,
                return_exceptions=True,
            )
            if isinstance(llm_completed_result, Exception):
                logger.exception("post_success_llm_completed failed")
                _log_step("post_success_llm_completed_error", error=str(llm_completed_result))
            else:
                _log_step("post_success_llm_completed_done")
            if isinstance(persist_result, Exception):
                logger.exception("post_success_persist_transcript failed")
                _log_step("post_success_persist_transcript_error", error=str(persist_result))
            else:
                _log_step("post_success_persist_transcript_done")

            if persist_user_metadata.get("visible_user_turn") is False:
                _log_step("post_success_finalize_title_skipped", reason="hidden_user_turn")
            else:
                _log_step("post_success_finalize_title_start")
                try:
                    await self._maybe_finalize_title(
                        session_manager=session_manager,
                        session_key=session_key,
                        session=session,
                        final_messages=final_messages,
                        user_message=user_message,
                    )
                    _log_step("post_success_finalize_title_done")
                    state["session_title"] = str(getattr(session, "title", "") or "")
                except Exception as exc:
                    logger.exception("post_success_finalize_title failed")
                    _log_step("post_success_finalize_title_error", error=str(exc))

            _log_step("post_success_run_context_ready_start")
            try:
                await self.runtime_events.trigger_run_context_ready(
                    session_key=session_key,
                    run_id=run_id,
                    user_message=user_message,
                    system_prompt=system_prompt,
                    message_history=state.get("context_history_for_hooks") or [],
                    assistant_message=final_assistant,
                    tool_calls=tool_call_summaries,
                    run_status="completed",
                    session_title=state.get("session_title"),
                )
                _log_step("post_success_run_context_ready_done")
            except Exception as exc:
                logger.exception("post_success_run_context_ready failed")
                _log_step("post_success_run_context_ready_error", error=str(exc))

            auto_memory = getattr(self, "auto_memory", None)
            deps = state.get("deps")
            if auto_memory is not None and deps is not None:
                # Auto memory runs after a successful final answer as a
                # best-effort side effect. It is permission-gated inside the
                # service and must never change or delay the user-visible reply.
                _log_step("post_success_auto_memory_start")
                try:
                    from app.atlasclaw.agent.model_usage import usage_action
                    with usage_action("memory"):
                        result = await auto_memory.write_after_success(
                            deps=deps,
                            session_key=session_key,
                            run_id=run_id,
                            user_message=user_message,
                            assistant_message=final_assistant,
                            final_messages=final_messages,
                            run_single=getattr(self, "run_single", None),
                            agent=state.get("runtime_agent") or getattr(self, "agent", None),
                        )
                    diagnostics = getattr(result, "diagnostics", {}) or {}
                    if not isinstance(diagnostics, dict):
                        diagnostics = {}
                    _log_step(
                        "post_success_auto_memory_done",
                        status=str(getattr(result, "status", "") or ""),
                        long_term_count=int(getattr(result, "long_term_count", 0) or 0),
                        skip_reason=str(diagnostics.get("skip_reason", "") or ""),
                        model_skip_reason=str(diagnostics.get("model_skip_reason", "") or ""),
                        json_parse_status=str(diagnostics.get("json_parse_status", "") or ""),
                        distiller_attempted=bool(diagnostics.get("distiller_attempted", False)),
                    )
                    trigger_auto_memory_completed = getattr(
                        self.runtime_events,
                        "trigger_memory_auto_write_completed",
                        None,
                    )
                    if callable(trigger_auto_memory_completed):
                        try:
                            await trigger_auto_memory_completed(
                                session_key=session_key,
                                run_id=run_id,
                                status=str(getattr(result, "status", "") or ""),
                                long_term_count=int(getattr(result, "long_term_count", 0) or 0),
                                diagnostics=diagnostics,
                            )
                        except Exception as exc:
                            logger.warning("post_success_auto_memory audit failed open: %s", exc)
                            _log_step("post_success_auto_memory_audit_error", error=str(exc))
                except Exception as exc:
                    logger.warning("post_success_auto_memory failed open: %s", exc)
                    _log_step("post_success_auto_memory_error", error=str(exc))

        self._schedule_background_post_success_task(
            asyncio.create_task(_run_post_success_side_effects())
        )

    def _build_missing_tool_evidence_failure_reasons(
        self,
        *,
        state: dict[str, Any],
        missing_required_tools: list[str],
        final_messages: list[dict[str, Any]],
        start_index: int,
        planned_tool_names: list[str],
    ) -> list[str]:
        reasons: list[str] = []
        if missing_required_tools:
            reasons.append(
                "Tools without usable results: " + ", ".join(
                    str(name).strip() for name in missing_required_tools if str(name).strip()
                )
            )

        repeated_tool_failure = state.get("repeated_tool_failure")
        if isinstance(repeated_tool_failure, dict):
            tool_name = str(repeated_tool_failure.get("tool_name", "") or "").strip()
            error_text = str(repeated_tool_failure.get("error", "") or "").strip()
            if tool_name and error_text:
                reasons.append(f"Repeated tool failure for {tool_name}: {error_text}")

        repeated_tool_no_progress = state.get("repeated_tool_no_progress")
        if isinstance(repeated_tool_no_progress, dict):
            tool_name = str(repeated_tool_no_progress.get("tool_name", "") or "").strip()
            if tool_name:
                reasons.append(
                    f"Repeated tool execution for {tool_name} did not add new evidence."
                )

        repeated_tool_loop = state.get("repeated_tool_loop")
        if isinstance(repeated_tool_loop, dict):
            tool_name = str(repeated_tool_loop.get("tool_name", "") or "").strip()
            if tool_name:
                reasons.append(
                    f"Runtime stopped a repeated tool loop for {tool_name} before evidence converged."
                )

        safe_start = max(0, min(int(start_index), len(final_messages)))
        seen_error_signatures: set[str] = set()
        extract_tool_error = getattr(self, "_extract_tool_error_signature", None)
        for message in final_messages[safe_start:]:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", "") or "").strip().lower()
            payload_items: list[tuple[str, Any]] = []
            if role in {"tool", "toolresult", "tool_result"}:
                payload_items.append(
                    (
                        str(message.get("tool_name", "") or message.get("name", "")).strip() or "tool",
                        message
                        if message.get("is_error") is True
                        else message.get("content"),
                    )
                )
            for result in message.get("tool_results", []) or []:
                if isinstance(result, dict):
                    payload_items.append(
                        (
                            str(result.get("tool_name", "") or result.get("name", "")).strip() or "tool",
                            result
                            if result.get("is_error") is True
                            else result.get("content", result),
                        )
                    )
            for tool_name, payload in payload_items:
                signature = extract_tool_error(payload) if callable(extract_tool_error) else ""
                if isinstance(payload, dict):
                    error_kind = str(payload.get("error_kind", "") or "").strip().lower()
                    if error_kind in {"authentication", "authorization"}:
                        detail = str(
                            payload.get("error") or payload.get("output") or ""
                        ).strip()
                        signature = f"{error_kind} failure: {detail}"[:240]
                if (
                    not signature
                    and isinstance(payload, dict)
                    and payload.get("is_error") is True
                ):
                    explicit_error = payload.get("error") or payload.get("content")
                    if isinstance(explicit_error, str):
                        signature = explicit_error.strip()[:240]
                    elif explicit_error:
                        signature = json.dumps(
                            explicit_error,
                            ensure_ascii=False,
                            sort_keys=True,
                        )[:240]
                payload_reports_failure = getattr(
                    self,
                    "_tool_payload_reports_failure",
                    None,
                )
                explicit_failure = isinstance(payload, dict) and (
                    payload.get("success") is False
                    or payload.get("is_error") is True
                    or str(
                        payload.get("status", "")
                        or payload.get("outcome", "")
                    ).strip().lower()
                    in {"error", "failed", "failure"}
                )
                if callable(payload_reports_failure):
                    explicit_failure = bool(payload_reports_failure(payload))
                if not signature and explicit_failure and isinstance(payload, dict):
                    explicit_error = (
                        payload.get("message")
                        or payload.get("output")
                        or payload.get("status")
                        or payload.get("outcome")
                    )
                    if isinstance(explicit_error, str):
                        signature = explicit_error.strip()[:240]
                if not signature or signature in seen_error_signatures:
                    continue
                seen_error_signatures.add(signature)
                reasons.append(f"{tool_name} error: {signature}")

        terminal_no_evidence = getattr(self, "_tool_results_are_terminal_no_evidence", None)
        if (
            not reasons
            and planned_tool_names
            and callable(terminal_no_evidence)
            and terminal_no_evidence(
                messages=final_messages,
                start_index=start_index,
                target_tool_names=planned_tool_names,
            )
        ):
            reasons.append("The latest tool results ended in no-results responses.")

        return reasons

    def _collect_recent_tool_result_records(
        self,
        *,
        final_messages: list[dict[str, Any]],
        start_index: int,
        max_items: int = 3,
        max_chars_per_item: int = 5000,
        max_lines_per_item: int = 80,
    ) -> list[dict[str, Any]]:
        tool_results: list[dict[str, Any]] = []
        extract_records = getattr(self, "_extract_tool_result_records_from_messages", None)
        if not callable(extract_records):
            return tool_results
        for record in extract_records(
            messages=final_messages,
            start_index=start_index,
            max_items=max_items,
            max_chars_per_item=max_chars_per_item,
            max_lines_per_item=max_lines_per_item,
        ) or []:
            if not isinstance(record, dict):
                continue
            content = str(record.get("text", "") or "").strip()
            if not content:
                continue
            tool_results.append(
                {
                    "tool_name": str(record.get("tool_name", "") or "tool").strip() or "tool",
                    "content": content,
                }
            )
        return tool_results

    @staticmethod
    def _looks_like_plaintext_tool_call_attempt(text: str) -> bool:
        return looks_like_plaintext_tool_call_attempt(text)

    async def _generate_direct_answer_recovery_answer(
        self,
        *,
        user_message: str,
        invalid_output: str,
        workflow_system_prompt: str,
        deps: Any,
        agent: Any,
        message_history: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        payload = build_direct_answer_recovery_payload(
            user_message=user_message,
            invalid_output=invalid_output,
            workflow_system_prompt=workflow_system_prompt,
        )
        run_single = getattr(self, "run_single", None)
        if not callable(run_single):
            return ""
        raw_output = await run_single(
            payload["user_prompt"],
            deps,
            system_prompt=payload["system_prompt"],
            agent=agent,
            allowed_tool_names=[],
            message_history=message_history,
        )
        normalized = str(raw_output or "").strip()
        if not normalized or normalized.startswith("[Error:"):
            return ""
        if self._looks_like_plaintext_tool_call_attempt(normalized):
            return ""
        return normalized

    @staticmethod
    def _looks_like_raw_lookup_dump(text: str) -> bool:
        normalized = str(text or "").strip()
        if not normalized:
            return False
        lowered = normalized.lower()
        if re.search(r"(?im)^-\s*source:\s*\S+", normalized) and re.search(
            r"(?m)^###\s+\S+", normalized
        ):
            return True
        if '"_internal"' in normalized or '"returncode"' in normalized or '"success"' in normalized:
            return True
        try:
            parsed = json.loads(normalized)
        except Exception:
            blocks = [block.strip() for block in normalized.split("\n\n") if block.strip()]
            if not blocks:
                return False
            try:
                return all(
                    RunnerExecutionFlowPostMixin._parsed_lookup_payload_seems_internal(
                        json.loads(block)
                    )
                    for block in blocks
                )
            except Exception:
                return False
        return RunnerExecutionFlowPostMixin._parsed_lookup_payload_seems_internal(parsed)

    @staticmethod
    def _parsed_lookup_payload_seems_internal(payload: Any) -> bool:
        if isinstance(payload, dict):
            keys = {str(key).strip() for key in payload.keys()}
            if {"_internal", "success"} <= keys:
                return True
            if "_internal" in keys or "returncode" in keys:
                return True
            return False

        if isinstance(payload, list) and payload:
            if not all(isinstance(item, dict) for item in payload):
                return False
            allowed_keys = {"index", "id", "name", "code"}
            return all(
                set(str(key).strip() for key in item.keys()).issubset(allowed_keys)
                and "name" in item
                for item in payload
            )

        return False

    @staticmethod
    def _has_silent_lookup_results(
        *,
        messages: list[dict[str, Any]],
        start_index: int,
    ) -> bool:
        safe_start = max(0, min(int(start_index), len(messages)))
        for message in messages[safe_start:]:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", "") or "").strip().lower()
            if role in {"tool", "toolresult", "tool_result"}:
                if has_hidden_lookup_result_content(message.get("content")):
                    return True
            for result in message.get("tool_results", []) or []:
                if not isinstance(result, dict):
                    continue
                if has_hidden_lookup_result_content(result.get("content", result)):
                    return True
        return False

    @staticmethod
    def _has_markdown_vault_tool_results(
        *,
        messages: list[dict[str, Any]],
        start_index: int,
    ) -> bool:
        safe_start = max(0, min(int(start_index), len(messages)))
        for message in messages[safe_start:]:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", "") or "").strip().lower()
            if role in {"tool", "toolresult", "tool_result"}:
                tool_name = str(
                    message.get("tool_name", "") or message.get("name", "") or ""
                ).strip()
                if tool_name.startswith("markdown_vault_"):
                    return True
            for result in message.get("tool_results", []) or []:
                if not isinstance(result, dict):
                    continue
                tool_name = str(
                    result.get("tool_name", "") or result.get("name", "") or ""
                ).strip()
                if tool_name.startswith("markdown_vault_"):
                    return True
        return False

    def _extract_lookup_workflow_notes(
        self,
        *,
        final_messages: list[dict[str, Any]],
        start_index: int,
        invalid_output: str,
        max_items: int = 3,
    ) -> list[str]:
        safe_start = max(0, min(int(start_index), len(final_messages)))
        invalid_normalized = str(invalid_output or "").strip()
        notes: list[str] = []
        seen: set[str] = set()
        for message in final_messages[safe_start:]:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", "") or "").strip().lower()
            if role != "assistant":
                continue
            content = str(message.get("content", "") or "").strip()
            if not content or content == invalid_normalized:
                continue
            if self._looks_like_raw_lookup_dump(content):
                continue
            if self._looks_like_plaintext_tool_call_attempt(content):
                continue
            signature = content[:240]
            if signature in seen:
                continue
            seen.add(signature)
            notes.append(content)
            if len(notes) >= max(1, int(max_items)):
                break
        return notes

    async def _generate_lookup_dump_recovery_answer(
        self,
        *,
        user_message: str,
        invalid_output: str,
        final_messages: list[dict[str, Any]],
        start_index: int,
        deps: Any,
        agent: Any,
        message_history: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        tool_results = self._collect_recent_tool_result_records(
            final_messages=final_messages,
            start_index=start_index,
            max_items=3,
        )
        workflow_notes = self._extract_lookup_workflow_notes(
            final_messages=final_messages,
            start_index=start_index,
            invalid_output=invalid_output,
        )
        payload = build_lookup_dump_recovery_payload(
            user_message=user_message,
            invalid_output=invalid_output,
            tool_results=tool_results,
            workflow_notes=workflow_notes,
        )
        run_single = getattr(self, "run_single", None)
        if not callable(run_single):
            return ""
        raw_output = await run_single(
            payload["user_prompt"],
            deps,
            system_prompt=payload["system_prompt"],
            agent=agent,
            allowed_tool_names=[],
            message_history=message_history,
        )
        normalized = str(raw_output or "").strip()
        if not normalized or normalized.startswith("[Error:"):
            return ""
        if self._looks_like_raw_lookup_dump(normalized):
            return ""
        return normalized

    async def _process_agent_run_outcome(
        self,
        *,
        agent_run: Any,
        state: dict[str, Any],
        _log_step: Any,
    ) -> AsyncIterator[StreamEvent]:
        """Resolve final assistant output, persist transcript, and emit terminal events."""
        start_time = float(state.get("start_time") or 0.0)
        session_key = state.get("session_key")
        session_manager = state.get("session_manager")
        session = state.get("session")
        run_id = state.get("run_id")
        user_message = state.get("user_message")
        system_prompt = state.get("system_prompt")
        deps = state.get("deps")
        extra = getattr(deps, "extra", {})
        omit_internal_user = bool(
            isinstance(extra, dict)
            and extra.get("_skill_stage_internal_turn") is True
            and not str(user_message or "").strip()
        )
        persist_user_metadata = (
            {}
            if omit_internal_user
            else self._persist_user_message_metadata_from_deps(deps)
        )
        if (
            not omit_internal_user
            and str(user_message or "").strip()
            and isinstance(extra, dict)
            and extra.get("_skill_stage_internal_turn") is True
        ):
            persist_user_metadata.pop("visible_user_turn", None)
        try:
            raw_final_messages = agent_run.all_messages()
        except Exception:
            raw_final_messages = list(state.get("message_history") or []) + [
                {"role": "user", "content": user_message}
            ]
        _ensure_complete_final_model_response(raw_final_messages)
        runtime_final_messages = self.history.normalize_messages(raw_final_messages)
        final_messages = self._merge_runtime_messages_with_session_prefix(
            session_message_history=state.get("session_message_history") or [],
            runtime_messages=runtime_final_messages,
            runtime_base_history_len=int(state.get("runtime_base_history_len") or 0),
            current_turn_user_message=(
                state.get("model_user_message") or state.get("user_message")
            ),
        )
        tool_result_start_index = int(
            state.get("persist_run_output_start_index") or state.get("run_output_start_index") or 0
        )
        final_messages = overlay_synthetic_tool_messages(
            messages=final_messages,
            synthetic_tool_messages=list(state.get("synthetic_tool_messages") or []),
            start_index=tool_result_start_index,
        )
        fresher_messages = state.get("latest_agent_messages") or state.get("message_history")
        extract_records = getattr(self, "_extract_tool_result_records_from_messages", None)
        if isinstance(fresher_messages, list) and callable(extract_records):
            fresher_messages = overlay_synthetic_tool_messages(
                messages=list(fresher_messages),
                synthetic_tool_messages=list(state.get("synthetic_tool_messages") or []),
                start_index=tool_result_start_index,
            )
            final_tool_record_count = len(
                extract_records(
                    messages=final_messages,
                    start_index=tool_result_start_index,
                    max_items=1000,
                )
            )
            fresher_tool_record_count = len(
                extract_records(
                    messages=fresher_messages,
                    start_index=tool_result_start_index,
                    max_items=1000,
                )
            )
            if fresher_tool_record_count > final_tool_record_count:
                final_messages = fresher_messages
        persist_override_messages = state.get("persist_override_messages")
        persist_override_base_len = int(state.get("persist_override_base_len") or 0)
        if persist_override_messages is not None:
            if len(final_messages) > persist_override_base_len > 0:
                final_messages = persist_override_messages + final_messages[persist_override_base_len:]
            else:
                final_messages = persist_override_messages
            state["run_output_start_index"] = len(persist_override_messages)
            final_messages = overlay_synthetic_tool_messages(
                messages=final_messages,
                synthetic_tool_messages=list(state.get("synthetic_tool_messages") or []),
                start_index=int(state.get("run_output_start_index") or 0),
            )

        final_messages = self._remove_hidden_single_choice_pairs(
            messages=final_messages,
            hidden_pairs=list(state.get("hidden_single_choice_pairs") or []),
        )
        state["latest_agent_messages"] = list(final_messages)

        run_output_start_index = int(state.get("run_output_start_index") or 0)
        persist_run_output_start_index = int(
            state.get("persist_run_output_start_index") or run_output_start_index
        )
        final_assistant = self._extract_latest_assistant_from_messages(
            messages=final_messages,
            start_index=persist_run_output_start_index,
        )

        buffered_assistant_events = state.get("buffered_assistant_events") or []
        tool_intent_plan = state.get("tool_intent_plan")
        tool_execution_required = bool(state.get("tool_execution_required")) or turn_action_requires_tool_execution(
            tool_intent_plan
        )
        tool_call_summaries = state.get("tool_call_summaries") or []
        if buffered_assistant_events and tool_call_summaries:
            buffered_assistant_events.clear()
        elif buffered_assistant_events and not final_assistant:
            if not tool_call_summaries:
                while buffered_assistant_events:
                    event = buffered_assistant_events.pop(0)
                    if event.type == "assistant":
                        final_assistant += event.content
                        state["assistant_output_streamed"] = True
                    yield event
                state.get("thinking_emitter").assistant_emitted = bool(final_assistant)
        elif buffered_assistant_events:
            buffered_assistant_events.clear()

        if final_messages:
            inferred_tool_calls = self._collect_tool_call_summaries_from_messages(
                messages=final_messages,
                start_index=persist_run_output_start_index,
            )
            if inferred_tool_calls:
                existing_signatures: set[tuple[str, str]] = set()
                for item in tool_call_summaries:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name", "") or "").strip()
                    if not name:
                        continue
                    args = item.get("args")
                    args_signature = str(sorted(args.items())) if isinstance(args, dict) else ""
                    existing_signatures.add((name, args_signature))
                for item in inferred_tool_calls:
                    name = str(item.get("name", "") or "").strip()
                    if not name:
                        continue
                    args = item.get("args")
                    args_signature = str(sorted(args.items())) if isinstance(args, dict) else ""
                    signature = (name, args_signature)
                    if signature in existing_signatures:
                        continue
                    existing_signatures.add(signature)
                    tool_call_summaries.append(item)

        model_stream_timed_out = bool(state.get("model_stream_timed_out"))
        model_timeout_error_message = str(state.get("model_timeout_error_message") or "")
        current_model_attempt = int(state.get("current_model_attempt") or 0)

        current_turn_has_real_tool_execution = turn_has_real_tool_execution(
            tool_call_summaries=tool_call_summaries,
            final_messages=final_messages,
            start_index=persist_run_output_start_index,
            executed_tool_names=state.get("executed_tool_names"),
        )
        tool_required_has_real_execution = (
            current_turn_has_real_tool_execution if tool_execution_required else True
        )
        artifact_goal = state.get("artifact_goal")
        workspace_path = str(getattr(session_manager, "workspace_path", "") or "").strip()
        user_id = str(getattr(getattr(deps, "user_info", None), "user_id", "") or "").strip()
        artifact_completion_missing = bool(artifact_goal) and not messages_satisfy_artifact_goal(
            messages=final_messages,
            start_index=persist_run_output_start_index,
            target_tool_names=[
                str(item.get("name", "") or "").strip()
                for item in tool_call_summaries
                if isinstance(item, dict) and str(item.get("name", "") or "").strip()
            ],
            artifact_goal=artifact_goal,
            workspace_path=workspace_path,
            user_id=user_id,
        )
        has_workspace_download_evidence = bool(state.get("workspace_download_reference_keys"))
        artifact_download_ready = (
            bool(artifact_goal)
            and has_workspace_download_evidence
            and not artifact_completion_missing
        )
        preferred_tool_only_answer = ""
        final_user_output = str(
            state.get("final_user_output_override") or ""
        ).strip()
        stored_tool_only_answer = str(
            state.get("tool_only_answer_override") or ""
        ).strip()
        if final_user_output:
            preferred_tool_only_answer = final_user_output
            if bool(state.get("force_tool_only_finalize")):
                final_assistant = preferred_tool_only_answer
        elif stored_tool_only_answer and not self._looks_like_raw_tool_payload_dump(
            stored_tool_only_answer
        ):
            preferred_tool_only_answer = stored_tool_only_answer
            if bool(state.get("force_tool_only_finalize")):
                final_assistant = preferred_tool_only_answer
        if tool_required_has_real_execution and not artifact_download_ready:
            candidate_tool_only_answer = self._build_tool_only_markdown_answer_from_messages(
                messages=final_messages,
                start_index=persist_run_output_start_index,
            )
            if (
                candidate_tool_only_answer
                and not preferred_tool_only_answer
                and not artifact_completion_missing
            ):
                preferred_tool_only_answer = candidate_tool_only_answer
                if bool(state.get("force_tool_only_finalize")):
                    final_assistant = preferred_tool_only_answer
        missing_required_tools = self._missing_required_tool_names(
            decision=state.get("tool_gate_decision"),
            match_result=state.get("tool_match_result"),
            intent_plan=tool_intent_plan,
            tool_call_summaries=tool_call_summaries,
            available_tools=state.get("available_tools"),
            final_messages=final_messages,
            run_output_start_index=persist_run_output_start_index,
        )
        planned_tool_names = [
            str(item.get("name", "") or "").strip()
            for item in tool_call_summaries
            if isinstance(item, dict) and str(item.get("name", "") or "").strip()
        ]
        failure_reasons_for_auth = self._build_missing_tool_evidence_failure_reasons(
            state=state,
            missing_required_tools=missing_required_tools,
            final_messages=final_messages,
            start_index=persist_run_output_start_index,
            planned_tool_names=planned_tool_names,
        )
        provider_auth_diagnostic = select_provider_auth_diagnostic(
            extra=getattr(deps, "extra", {}),
            attempted_tools=tool_call_summaries,
            failure_reasons=failure_reasons_for_auth,
            tool_results=[],
        )
        provider_auth_failure_needs_block = provider_auth_diagnostic is not None

        should_fail_for_missing_evidence = (
            artifact_completion_missing or provider_auth_failure_needs_block
        )
        should_block_assistant_emit = should_fail_for_missing_evidence

        if model_stream_timed_out and not final_assistant.strip():
            failure_message = (
                model_timeout_error_message
                or "The model stream timed out before producing a usable response."
            )
            safe_messages = self._sanitize_turn_messages_for_persistence(
                messages=final_messages,
                start_index=persist_run_output_start_index,
                final_assistant="",
                clear_tool_planning_text=tool_execution_required,
                persist_user_message=user_message,
                persist_user_metadata=persist_user_metadata,
                omit_user_prompts=omit_internal_user,
            )
            await session_manager.persist_transcript(session_key, safe_messages)
            await self.runtime_events.trigger_run_context_ready(
                session_key=session_key,
                run_id=run_id,
                user_message=user_message,
                system_prompt=system_prompt,
                message_history=state.get("context_history_for_hooks") or [],
                assistant_message="",
                tool_calls=tool_call_summaries,
                run_status="failed",
                error=failure_message,
                session_title=state.get("session_title"),
            )
            state["run_failed"] = True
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
                    "phase": "final",
                    "attempt": current_model_attempt,
                    "elapsed": round(time.monotonic() - start_time, 1),
                },
            )
            yield StreamEvent.error_event(failure_message)
            buffered_assistant_events.clear()
            state["should_stop"] = True
            return

        assistant_output_streamed = bool(state.get("assistant_output_streamed"))
        allow_agent_result_fallback = not current_turn_has_real_tool_execution
        if not assistant_output_streamed and not should_block_assistant_emit:
            if (
                allow_agent_result_fallback
                and not final_assistant
                and hasattr(agent_run, "result")
                and agent_run.result
            ):
                result = agent_run.result
                if hasattr(result, "response") and result.response:
                    response = result.response
                    if hasattr(response, "parts"):
                        for part in response.parts:
                            part_kind = getattr(part, "part_kind", "")
                            if part_kind != "thinking" and hasattr(part, "content") and part.content:
                                content = str(part.content)
                                if content:
                                    final_assistant = content
                                    break
                    elif hasattr(response, "content") and response.content:
                        final_assistant = str(response.content)
                if not final_assistant and hasattr(result, "data") and result.data:
                    final_assistant = str(result.data)

            if not final_assistant:
                final_assistant = self._extract_latest_assistant_from_messages(
                    messages=final_messages,
                    start_index=persist_run_output_start_index,
                )

        if state.get("direct_text_streaming") and (
            self._looks_like_plaintext_tool_call_attempt(final_assistant)
            or self._looks_like_raw_lookup_dump(final_assistant)
            or self._looks_like_raw_tool_payload_dump(final_assistant)
        ):
            raise RuntimeError("Tool-free streaming returned an invalid final answer")

        if state.get("selector_failed") and state.get("all_available_tools"):
            final_assistant = build_conversation_planning_failure_answer()
            _log_step("conversation_planning_failure_answer_applied")
        elif (
            tool_intent_plan is not None
            and bool(tool_intent_plan.unavailable_runtime_capability)
            and not state.get("available_tools")
        ):
            provider_auth_diagnostic = select_no_runtime_provider_auth_diagnostic(
                extra=getattr(deps, "extra", {}),
                intent_plan=tool_intent_plan,
            )
            final_assistant = build_no_runtime_capability_answer(provider_auth_diagnostic)
            _log_step("no_runtime_capability_answer_applied")

        tool_policy = (getattr(deps, "extra", {}) or {}).get("tool_policy", {})
        authorized_workflow_recovery = (
            isinstance(tool_policy, dict)
            and str(tool_policy.get("mode", "") or "").strip() == "context_only"
        )
        if (
            not tool_execution_required
            and not state.get("available_tools")
            and final_assistant
            and self._looks_like_plaintext_tool_call_attempt(final_assistant)
        ):
            yield StreamEvent.runtime_update(
                "warning",
                "Discarding invalid tool-style draft and regenerating a direct answer.",
                metadata={
                    "phase": "direct_answer_recovery",
                    "attempt": current_model_attempt,
                    "elapsed": round(time.monotonic() - start_time, 1),
                },
            )
            yield StreamEvent.runtime_update(
                "reasoning",
                "Recovering a normal answer without tools.",
                metadata={
                    "phase": "direct_answer_recovery",
                    "attempt": current_model_attempt,
                    "elapsed": round(time.monotonic() - start_time, 1),
                },
            )
            _log_step("direct_answer_recovery_start")
            try:
                recovered_answer = await self._generate_direct_answer_recovery_answer(
                    user_message=user_message,
                    invalid_output=final_assistant,
                    workflow_system_prompt=system_prompt if authorized_workflow_recovery else "",
                    deps=deps,
                    agent=state.get("runtime_agent") or getattr(self, "agent", None),
                    message_history=(
                        state.get("runtime_message_history", state.get("message_history")) or []
                    ),
                )
            except Exception as exc:  # pragma: no cover - defensive logging
                logger.warning("direct_answer_recovery failed: %s", exc)
                _log_step("direct_answer_recovery_error", error=str(exc))
            else:
                if recovered_answer.strip():
                    final_assistant = recovered_answer.strip()
                _log_step(
                    "direct_answer_recovery_done",
                    answered=bool(final_assistant.strip()),
                )

        if (
            final_assistant
            and final_assistant != final_user_output
            and self._looks_like_raw_lookup_dump(final_assistant)
            and not self._looks_like_raw_tool_payload_dump(final_assistant)
            and (
                self._has_silent_lookup_results(
                    messages=final_messages,
                    start_index=persist_run_output_start_index,
                )
                or self._has_markdown_vault_tool_results(
                    messages=final_messages,
                    start_index=persist_run_output_start_index,
                )
            )
        ):
            yield StreamEvent.runtime_update(
                "warning",
                "Discarding a raw lookup dump and regenerating a user-facing workflow response.",
                metadata={
                    "phase": "lookup_dump_recovery",
                    "attempt": current_model_attempt,
                    "elapsed": round(time.monotonic() - start_time, 1),
                },
            )
            yield StreamEvent.runtime_update(
                "reasoning",
                "Rewriting the lookup result into the next natural-language workflow step.",
                metadata={
                    "phase": "lookup_dump_recovery",
                    "attempt": current_model_attempt,
                    "elapsed": round(time.monotonic() - start_time, 1),
                },
            )
            _log_step("lookup_dump_recovery_start")
            try:
                recovered_lookup_answer = await self._generate_lookup_dump_recovery_answer(
                    user_message=user_message,
                    invalid_output=final_assistant,
                    final_messages=final_messages,
                    start_index=persist_run_output_start_index,
                    deps=deps,
                    agent=state.get("runtime_agent") or getattr(self, "agent", None),
                    message_history=(
                        state.get("runtime_message_history", state.get("message_history")) or []
                    ),
                )
            except Exception as exc:  # pragma: no cover - defensive logging
                logger.warning("lookup_dump_recovery failed: %s", exc)
                _log_step("lookup_dump_recovery_error", error=str(exc))
            else:
                if recovered_lookup_answer.strip():
                    final_assistant = recovered_lookup_answer.strip()
                _log_step(
                    "lookup_dump_recovery_done",
                    answered=bool(final_assistant.strip()),
                )
        if (
            final_assistant
            and final_assistant != final_user_output
            and self._looks_like_raw_tool_payload_dump(final_assistant)
        ):
            _log_step("raw_provider_payload_final_answer_blocked")
            final_assistant = ""

        plaintext_tool_markup_attempt = bool(
            state.get("available_tools")
            and final_assistant
            and self._looks_like_plaintext_tool_call_attempt(final_assistant)
            and not any(
                isinstance(message, dict)
                and (
                    str(message.get("role", "") or "").strip().lower() in {"tool", "toolresult", "tool_result"}
                    or (
                        isinstance(message.get("tool_results"), list)
                        and bool(message.get("tool_results"))
                    )
                )
                for message in final_messages[persist_run_output_start_index:]
            )
        )
        if plaintext_tool_markup_attempt:
            preferred_tools = [
                str(item.get("name", "") or "").strip()
                for item in tool_call_summaries
                if isinstance(item, dict) and str(item.get("name", "") or "").strip()
            ]
            yield StreamEvent.runtime_update(
                "warning",
                "Model returned plaintext tool-call markup instead of a real tool call.",
                metadata={
                    "phase": "plaintext_tool_call_blocked",
                    "attempt": current_model_attempt,
                    "elapsed": round(time.monotonic() - start_time, 1),
                    "preferred_tools": preferred_tools,
                },
            )
            final_assistant = ""
            should_fail_for_missing_evidence = True
            should_block_assistant_emit = True

        provider_auth_message = provider_auth_diagnostic_user_message(provider_auth_diagnostic)
        if provider_auth_message and final_assistant:
            final_assistant = provider_auth_message

        if final_assistant:
            final_assistant = self._strip_workspace_download_link_paths(
                final_assistant,
                state.get("workspace_download_reference_keys") or [],
            )
        if (
            tool_execution_required
            and not final_assistant.strip()
            and (
                not tool_required_has_real_execution
                or bool(missing_required_tools)
            )
        ):
            should_fail_for_missing_evidence = True
            should_block_assistant_emit = True
        persist_messages = self._sanitize_turn_messages_for_persistence(
            messages=final_messages,
            start_index=persist_run_output_start_index,
            final_assistant=final_assistant,
            clear_tool_planning_text=tool_execution_required,
            persist_user_message=user_message,
            persist_user_metadata=persist_user_metadata,
            omit_user_prompts=omit_internal_user,
        )
        if isinstance(getattr(deps, "extra", None), dict) and isinstance(
            deps.extra.get("_skill_stage_descriptor"), dict
        ):
            stage_segment = persist_messages[persist_run_output_start_index:]
            deps.extra["_skill_stage_latest_messages"] = [
                dict(message)
                for message in stage_segment
                if isinstance(message, dict)
                and str(message.get("role", "") or "").strip().lower()
                in {"assistant", "tool", "toolresult", "tool_result"}
            ]
            deps.extra["_skill_stage_final_output"] = final_assistant

        if not assistant_output_streamed and final_assistant and not should_block_assistant_emit:
            state.get("thinking_emitter").assistant_emitted = True
            assistant_output_streamed = True
            yield StreamEvent.assistant_delta(final_assistant)

        if should_fail_for_missing_evidence:
            repeated_tool_failure = state.get("repeated_tool_failure")
            failure_message = (
                "This turn required real tool execution, but the model did not execute any real tool calls."
            )
            if missing_required_tools:
                build_required_message = getattr(self, "_build_tool_evidence_required_message", None)
                if callable(build_required_message):
                    failure_message = build_required_message(
                        match_result=state.get("tool_match_result"),
                        missing_required_tools=missing_required_tools,
                    )
                else:
                    failure_message = (
                        "This request needs tool execution, but required tools did not "
                        f"succeed: {', '.join(missing_required_tools)}."
                    )
            if isinstance(repeated_tool_failure, dict):
                repeated_tool_name = str(repeated_tool_failure.get("tool_name", "") or "").strip()
                repeated_error = str(repeated_tool_failure.get("error", "") or "").strip()
                if repeated_tool_name and repeated_error:
                    failure_message = (
                        f"Tool execution repeated the same failure for {repeated_tool_name}: "
                        f"{repeated_error}"
                    )
            if artifact_completion_missing:
                artifact_label = str(
                    (artifact_goal or {}).get("label", "") or (artifact_goal or {}).get("kind", "")
                ).strip() or "requested artifact"
                artifact_failure_reasons = self._build_missing_tool_evidence_failure_reasons(
                    state=state,
                    missing_required_tools=[],
                    final_messages=final_messages,
                    start_index=persist_run_output_start_index,
                    planned_tool_names=planned_tool_names,
                )
                artifact_failure_reason = ""
                for reason in artifact_failure_reasons:
                    artifact_failure_reason = str(reason or "").strip()
                    if not artifact_failure_reason:
                        continue
                    if ": " in artifact_failure_reason:
                        artifact_failure_reason = artifact_failure_reason.split(": ", 1)[1].strip()
                    break
                if artifact_failure_reason:
                    failure_message = (
                        f"The requested {artifact_label} was not created: {artifact_failure_reason}"
                    )
                else:
                    failure_message = (
                        "The runtime gathered intermediate data, but it did not actually "
                        f"produce the requested {artifact_label}."
                    )
            if provider_auth_message:
                failure_message = provider_auth_message
            recovery_answer = ""
            answer_phase = "unsupported_tool_request"
            missing_tool_execution_needs_answer = (
                tool_execution_required
                and not tool_required_has_real_execution
            )
            if missing_tool_execution_needs_answer:
                yield StreamEvent.runtime_update(
                    "reasoning",
                    "Generating response for unsupported tool request.",
                    metadata={
                        "phase": "unsupported_tool_request",
                        "attempt": current_model_attempt,
                        "elapsed": round(time.monotonic() - start_time, 1),
                    },
                )
                _log_step(
                    "unsupported_tool_request_answer_start",
                    missing_required_tools=list(missing_required_tools),
                    available_tool_count=len(state.get("available_tools") or []),
                )
                try:
                    required_tool_names = [
                        str(name or "").strip()
                        for name in missing_required_tools
                        if str(name or "").strip()
                    ]
                    required_tool_name_set = set(required_tool_names)
                    relevant_tools = []
                    for tool in list(state.get("available_tools") or []):
                        if not isinstance(tool, dict):
                            continue
                        tool_name = str(tool.get("name", "") or "").strip()
                        if required_tool_name_set and tool_name not in required_tool_name_set:
                            continue
                        schema = {}
                        for schema_key in ("parameters_schema", "parameters", "input_schema", "schema"):
                            candidate = tool.get(schema_key)
                            if isinstance(candidate, dict):
                                schema = candidate
                                break
                        relevant_tools.append(
                            {
                                "name": tool_name,
                                "parameters_schema": schema,
                            }
                        )
                    facts = {
                        "user_request": str(user_message or "").strip(),
                        "required_tools_without_successful_execution": required_tool_names,
                        "available_tool_count": len(
                            [tool for tool in state.get("available_tools") or [] if isinstance(tool, dict)]
                        ),
                        "relevant_tools": relevant_tools,
                        "matching_tool_available": bool(relevant_tools),
                    }
                    run_single = getattr(self, "run_single", None)
                    if callable(run_single):
                        raw_output = await run_single(
                            (
                                "Structured facts for the unsupported tool request:\n"
                                f"{json.dumps(facts, ensure_ascii=False, indent=2)}\n\n"
                                "Return only the final user-facing answer."
                            ),
                            deps,
                            system_prompt=(
                                "You are the assistant. The runtime could not execute the "
                                "tool-backed operation requested in this turn. Write a concise "
                                "final answer. Use only the structured "
                                "facts. State clearly that no action was executed. Follow "
                                "the structured availability facts without exposing internal status "
                                "names. If matching_tool_available is true, explain that the matching "
                                "tool was available but the operation was not completed. If runtime "
                                "tools exist but none is relevant, explain that no matching operation "
                                "is available. If no runtime tools exist, explain that no executable "
                                "tool is available. If enum values in a tool schema show supported "
                                "options, mention them. Do not claim a tool ran or that any external "
                                "object changed state."
                            ),
                            agent=state.get("runtime_agent") or getattr(self, "agent", None),
                            allowed_tool_names=[],
                            message_history=(
                                state.get("runtime_message_history", state.get("message_history")) or []
                            ),
                        )
                        recovery_answer = str(raw_output or "").strip()
                        looks_like_tool_call = self._looks_like_plaintext_tool_call_attempt(
                            recovery_answer
                        )
                        if recovery_answer.startswith("[Error:") or looks_like_tool_call:
                            recovery_answer = ""
                except Exception as exc:  # pragma: no cover - defensive logging
                    logger.warning("unsupported_tool_request_answer failed: %s", exc)
                    _log_step("unsupported_tool_request_answer_error", error=str(exc))
                    recovery_answer = ""
                else:
                    _log_step(
                        "unsupported_tool_request_answer_done",
                        answered=bool(recovery_answer.strip()),
                    )
                answer_phase = "unsupported_tool_request"
            if recovery_answer.strip():
                final_assistant = recovery_answer.strip()
                final_assistant = self._strip_workspace_download_link_paths(
                    final_assistant,
                    state.get("workspace_download_reference_keys") or [],
                )
                persist_messages = self._sanitize_turn_messages_for_persistence(
                    messages=final_messages,
                    start_index=persist_run_output_start_index,
                    final_assistant=final_assistant,
                    clear_tool_planning_text=tool_execution_required,
                    persist_user_message=user_message,
                    persist_user_metadata=persist_user_metadata,
                    omit_user_prompts=omit_internal_user,
                )
                if not assistant_output_streamed:
                    thinking_emitter = state.get("thinking_emitter")
                    if thinking_emitter is not None:
                        thinking_emitter.assistant_emitted = True
                    assistant_output_streamed = True
                    yield StreamEvent.assistant_delta(final_assistant)
                yield StreamEvent.runtime_update(
                    "answered",
                    "Final answer ready.",
                    metadata={
                        "phase": answer_phase,
                        "attempt": current_model_attempt,
                        "elapsed": round(time.monotonic() - start_time, 1),
                    },
                )
                state["answer_committed"] = True
                self._schedule_post_success_side_effects(
                    state=state,
                    _log_step=_log_step,
                    session_key=session_key,
                    run_id=run_id,
                    session_manager=session_manager,
                    persist_messages=persist_messages,
                    final_assistant=final_assistant,
                    final_messages=final_messages,
                    session=session,
                    user_message=user_message,
                    system_prompt=system_prompt,
                    tool_call_summaries=tool_call_summaries,
                )
            else:
                safe_messages = self._sanitize_turn_messages_for_persistence(
                    messages=final_messages,
                    start_index=persist_run_output_start_index,
                    final_assistant="",
                    clear_tool_planning_text=tool_execution_required,
                    persist_user_message=user_message,
                    persist_user_metadata=persist_user_metadata,
                    omit_user_prompts=omit_internal_user,
                )
                await session_manager.persist_transcript(session_key, safe_messages)
                await self.runtime_events.trigger_run_context_ready(
                    session_key=session_key,
                    run_id=run_id,
                    user_message=user_message,
                    system_prompt=system_prompt,
                    message_history=state.get("context_history_for_hooks") or [],
                    assistant_message="",
                    tool_calls=tool_call_summaries,
                    run_status="failed",
                    error=failure_message,
                    session_title=state.get("session_title"),
                )
                state["run_failed"] = True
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
                        "phase": "final",
                        "attempt": current_model_attempt,
                        "elapsed": round(time.monotonic() - start_time, 1),
                    },
                )
                yield StreamEvent.error_event(failure_message)
                buffered_assistant_events.clear()
                final_assistant = ""

        else:
            if not final_assistant.strip():
                if artifact_download_ready:
                    artifact_label = str(
                        (artifact_goal or {}).get("label", "")
                        or (artifact_goal or {}).get("kind", "")
                    ).strip() or "requested artifact"
                    download_names = [
                        Path(str(key)).name
                        for key in (state.get("workspace_download_reference_keys") or [])
                        if str(key).strip()
                    ]
                    if download_names:
                        final_assistant = (
                            f"The {artifact_label} is ready for download: "
                            f"{', '.join(download_names[:3])}."
                        )
                    else:
                        final_assistant = f"The {artifact_label} is ready for download."
                    final_assistant = self._strip_workspace_download_link_paths(
                        final_assistant,
                        state.get("workspace_download_reference_keys") or [],
                    )
                    persist_messages = self._sanitize_turn_messages_for_persistence(
                        messages=final_messages,
                        start_index=persist_run_output_start_index,
                        final_assistant=final_assistant,
                        clear_tool_planning_text=tool_execution_required,
                        persist_user_message=user_message,
                        persist_user_metadata=persist_user_metadata,
                        omit_user_prompts=omit_internal_user,
                    )
                    if not assistant_output_streamed:
                        state.get("thinking_emitter").assistant_emitted = True
                        assistant_output_streamed = True
                        yield StreamEvent.assistant_delta(final_assistant)
                elif tool_required_has_real_execution:
                    tool_only_answer = preferred_tool_only_answer or self._build_tool_only_markdown_answer_from_messages(
                        messages=final_messages,
                        start_index=persist_run_output_start_index,
                    )
                    if tool_only_answer and not artifact_completion_missing:
                        final_assistant = tool_only_answer
                        final_assistant = self._strip_workspace_download_link_paths(
                            final_assistant,
                            state.get("workspace_download_reference_keys") or [],
                        )
                        if (
                            final_assistant != final_user_output
                            and self._looks_like_raw_tool_payload_dump(final_assistant)
                        ):
                            _log_step("raw_provider_payload_tool_only_answer_blocked")
                            final_assistant = ""
                        else:
                            persist_messages = self._sanitize_turn_messages_for_persistence(
                                messages=final_messages,
                                start_index=persist_run_output_start_index,
                                final_assistant=final_assistant,
                                clear_tool_planning_text=tool_execution_required,
                                persist_user_message=user_message,
                                persist_user_metadata=persist_user_metadata,
                                omit_user_prompts=omit_internal_user,
                            )
                            if not assistant_output_streamed:
                                state.get("thinking_emitter").assistant_emitted = True
                                assistant_output_streamed = True
                                yield StreamEvent.assistant_delta(final_assistant)
            if not final_assistant.strip():
                state["run_failed"] = True
                failure_message = (
                    model_timeout_error_message
                    if model_stream_timed_out and model_timeout_error_message
                    else "The run ended without a usable final answer."
                )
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
                safe_messages = self._sanitize_turn_messages_for_persistence(
                    messages=final_messages,
                    start_index=persist_run_output_start_index,
                    final_assistant="",
                    clear_tool_planning_text=tool_execution_required,
                    persist_user_message=user_message,
                    persist_user_metadata=persist_user_metadata,
                    omit_user_prompts=omit_internal_user,
                )
                await session_manager.persist_transcript(session_key, safe_messages)
                await self.runtime_events.trigger_run_context_ready(
                    session_key=session_key,
                    run_id=run_id,
                    user_message=user_message,
                    system_prompt=system_prompt,
                    message_history=state.get("context_history_for_hooks") or [],
                    assistant_message="",
                    tool_calls=tool_call_summaries,
                    run_status="failed",
                    error=failure_message,
                    session_title=state.get("session_title"),
                )
                yield StreamEvent.runtime_update(
                    "failed",
                    failure_message,
                    metadata={
                        "phase": "final",
                        "attempt": current_model_attempt,
                        "elapsed": round(time.monotonic() - start_time, 1),
                    },
                )
                yield StreamEvent.error_event(failure_message)
                buffered_assistant_events.clear()
                final_assistant = ""
            else:
                if state.get("direct_text_streaming"):
                    yield StreamEvent.assistant_replace(final_assistant)
                answered_elapsed = round(time.monotonic() - start_time, 1)
                yield StreamEvent.runtime_update(
                    "answered",
                    "Final answer ready.",
                    metadata={
                        "phase": "final",
                        "attempt": current_model_attempt,
                        "elapsed": answered_elapsed,
                    },
                )
                state["answer_committed"] = True
                self._schedule_post_success_side_effects(
                    state=state,
                    _log_step=_log_step,
                    session_key=session_key,
                    run_id=run_id,
                    session_manager=session_manager,
                    persist_messages=persist_messages,
                    final_assistant=final_assistant,
                    final_messages=final_messages,
                    session=session,
                    user_message=user_message,
                    system_prompt=system_prompt,
                    tool_call_summaries=tool_call_summaries,
                )

        state["assistant_output_streamed"] = assistant_output_streamed
        state["final_assistant"] = final_assistant
        state["tool_call_summaries"] = tool_call_summaries
        state["buffered_assistant_events"] = buffered_assistant_events
        state["message_history"] = persist_messages
