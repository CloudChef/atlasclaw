# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., All rights reserved.
"""Authenticated model usage queries with per-key aggregation."""
from __future__ import annotations

from datetime import timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.atlasclaw.auth.guards import get_current_user, resolve_authorization_context
from app.atlasclaw.auth.models import UserInfo
from app.atlasclaw.db import get_db_session_dependency
from app.atlasclaw.db.models import ModelUsageModel

router = APIRouter(tags=["Model Usage"])


async def _is_workspace_admin(session: Any, user: UserInfo) -> bool:
    if "admin" in {str(r).strip().lower() for r in (user.roles or [])}:
        return True
    if isinstance(session, AsyncSession):
        try:
            authz = await resolve_authorization_context(session, user)
            return bool(authz.is_admin)
        except Exception:
            return False
    return False


@router.get("/model-usage")
async def list_model_usage(
    model: Optional[str] = None,
    token_id: Optional[str] = None,
    model_config_id: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: UserInfo = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session_dependency),
) -> dict:
    """Paginate immutable call snapshots and aggregate totals + per-key usage."""
    table = ModelUsageModel
    is_admin = await _is_workspace_admin(session, user)
    filters = [] if is_admin else [table.user_id == user.user_id]
    if model is not None:
        filters.append(table.model == model)
    if token_id is not None:
        filters.append(or_(table.token_id == token_id, table.key_label == token_id))
    if model_config_id is not None:
        filters.append(table.model_config_id == model_config_id)

    summary = (await session.execute(select(
        func.count().label("calls"),
        func.count(func.distinct(table.run_id)).label("requests"),
        func.coalesce(func.sum(table.input_tokens), 0).label("input_tokens"),
        func.coalesce(func.sum(table.output_tokens), 0).label("output_tokens"),
        func.coalesce(func.sum(table.total_tokens), 0).label("total_tokens"),
        func.coalesce(func.sum(table.cache_read_tokens), 0).label("cache_read_tokens"),
        func.coalesce(func.sum(case((table.source == "unavailable", 1), else_=0)), 0).label("unknown_calls"),
        func.coalesce(func.sum(case((table.source == "estimated", 1), else_=0)), 0).label("estimated_calls"),
        func.avg(table.duration_ms).label("average_duration_ms"),
    ).where(*filters))).mappings().one()
    summary_payload = {
        "calls": int(summary["calls"] or 0),
        "requests": int(summary["requests"] or 0),
        "input_tokens": int(summary["input_tokens"] or 0),
        "output_tokens": int(summary["output_tokens"] or 0),
        "total_tokens": int(summary["total_tokens"] or 0),
        "cache_read_tokens": int(summary.get("cache_read_tokens") or 0),
        "unknown_calls": int(summary["unknown_calls"] or 0),
        "estimated_calls": int(summary["estimated_calls"] or 0),
        "average_duration_ms": (
            float(summary["average_duration_ms"])
            if summary["average_duration_ms"] is not None
            else None
        ),
    }

    by_key: list[dict[str, Any]] = []
    if isinstance(session, AsyncSession):
        key_rows = (await session.execute(select(
            table.key_label,
            table.provider,
            table.model,
            table.token_id,
            func.count().label("calls"),
            func.coalesce(func.sum(case((table.status == "failed", 1), else_=0)), 0).label("failed_calls"),
            func.coalesce(func.sum(table.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(table.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(table.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(table.cache_read_tokens), 0).label("cache_read_tokens"),
        ).where(*filters).group_by(
            table.key_label, table.provider, table.model, table.token_id,
        ))).mappings().all()

        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for kr in key_rows:
            k_lbl = str(kr["key_label"] or "—")
            prov = str(kr["provider"] or "—")
            mdl = str(kr["model"] or "—")
            tid = str(kr["token_id"] or "")
            calls_n = int(kr["calls"] or 0)
            failed_n = int(kr["failed_calls"] or 0)
            completed_n = max(0, calls_n - failed_n)
            in_n = int(kr["input_tokens"] or 0)
            out_n = int(kr["output_tokens"] or 0)
            tot_n = int(kr["total_tokens"] or 0)
            cache_n = int(kr["cache_read_tokens"] or 0)

            entry = grouped.get((k_lbl, prov))
            if entry is None:
                entry = {
                    "key_label": k_lbl,
                    "provider": prov,
                    "token_ids": [],
                    "models": [],
                    "calls": 0,
                    "completed_calls": 0,
                    "failed_calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "total_tokens": 0,
                    "model_breakdown": [],
                }
                grouped[(k_lbl, prov)] = entry
            if tid and tid not in entry["token_ids"]:
                entry["token_ids"].append(tid)
            if mdl and mdl not in entry["models"]:
                entry["models"].append(mdl)
            entry["calls"] += calls_n
            entry["completed_calls"] += completed_n
            entry["failed_calls"] += failed_n
            entry["input_tokens"] += in_n
            entry["output_tokens"] += out_n
            entry["cache_read_tokens"] += cache_n
            entry["total_tokens"] += tot_n
            existing_mb = next((m for m in entry["model_breakdown"] if m["model"] == mdl), None)
            if existing_mb is None:
                entry["model_breakdown"].append({
                    "model": mdl,
                    "token_id": tid,
                    "calls": calls_n,
                    "completed_calls": completed_n,
                    "failed_calls": failed_n,
                    "input_tokens": in_n,
                    "output_tokens": out_n,
                    "cache_read_tokens": cache_n,
                    "total_tokens": tot_n,
                })
            else:
                existing_mb["calls"] += calls_n
                existing_mb["completed_calls"] += completed_n
                existing_mb["failed_calls"] += failed_n
                existing_mb["input_tokens"] += in_n
                existing_mb["output_tokens"] += out_n
                existing_mb["cache_read_tokens"] += cache_n
                existing_mb["total_tokens"] += tot_n

        for entry in grouped.values():
            entry["models"].sort()
            entry["token_ids"].sort()
            entry["model_breakdown"].sort(key=lambda m: (-m["total_tokens"], -m["calls"], m["model"]))
        by_key = sorted(
            grouped.values(),
            key=lambda e: (-e["total_tokens"], -e["calls"], e["key_label"]),
        )

    rows = (await session.scalars(select(table).where(*filters)
        .order_by(table.created_at.desc(), table.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    items = []
    for row in rows:
        item = {column.name: getattr(row, column.name) for column in table.__table__.columns}
        item["created_at"] = row.created_at.replace(tzinfo=timezone.utc).isoformat()
        items.append(item)
    return {
        "items": items,
        "total": summary_payload["calls"],
        "summary": summary_payload,
        "by_key": by_key,
    }
