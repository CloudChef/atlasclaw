# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Service operations for per-user encrypted provider configurations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.atlasclaw.core.encryption import decrypt_json, encrypt_json
from app.atlasclaw.db.models import UserProviderConfigModel


class UserProviderConfigService:
    """Persist per-user provider credentials encrypted at rest in the database."""

    @staticmethod
    async def list_for_user(
        session: AsyncSession,
        user_id: str,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Return decrypted entries in the user_setting.json ``providers`` shape."""
        rows = await session.scalars(
            select(UserProviderConfigModel).where(UserProviderConfigModel.user_id == user_id)
        )
        providers: dict[str, dict[str, dict[str, Any]]] = {}
        for row in rows:
            providers.setdefault(row.provider_type, {})[row.instance_name] = {
                "configured": True,
                "config": decrypt_json(row.config),
                "updated_at": f"{row.updated_at.isoformat()}Z",
            }
        return providers

    @staticmethod
    async def upsert(
        session: AsyncSession,
        *,
        user_id: str,
        provider_type: str,
        instance_name: str,
        config: dict[str, Any],
    ) -> None:
        """Create or replace one user's encrypted provider-instance credentials."""
        item = await session.scalar(
            select(UserProviderConfigModel).where(
                UserProviderConfigModel.user_id == user_id,
                UserProviderConfigModel.provider_type == provider_type,
                UserProviderConfigModel.instance_name == instance_name,
            )
        )
        if item is None:
            session.add(
                UserProviderConfigModel(
                    user_id=user_id,
                    provider_type=provider_type,
                    instance_name=instance_name,
                    config=encrypt_json(config),
                )
            )
        else:
            item.config = encrypt_json(config)
        await session.flush()
