# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Provider-agnostic helpers for loading configured provider templates."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.atlasclaw.bootstrap.startup_helpers import (
    build_provider_instances_from_db,
    merge_provider_instances,
)
from app.atlasclaw.core.config import get_config, get_config_path
from app.atlasclaw.core.provider_activation import filter_unconfigured_opt_in_providers
from app.atlasclaw.db.database import get_db_manager


def _get_config_provider_instances() -> dict[str, dict[str, dict[str, Any]]]:
    """Return provider templates from atlasclaw.json."""
    return {
        provider_type: {
            instance_name: dict(instance_config)
            for instance_name, instance_config in instances.items()
            if isinstance(instance_config, dict)
        }
        for provider_type, instances in (get_config().service_providers or {}).items()
        if isinstance(instances, dict)
    }


def _filter_unconfigured_opt_in_providers(
    instances: dict[str, dict[str, dict[str, Any]]],
    config_instances: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Prevent DB-only rows from surfacing opted-in provider types in catalogs."""
    config = get_config()
    providers_root = Path(config.providers_root).expanduser()
    if not providers_root.is_absolute():
        config_path = get_config_path()
        providers_root = (config_path.parent if config_path else Path.cwd()) / providers_root
    return filter_unconfigured_opt_in_providers(
        instances, config_instances, providers_root
    )


async def get_provider_catalog_instances(
    session: Optional[AsyncSession] = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return the provider template catalog from configured runtime sources."""
    config_provider_instances = _get_config_provider_instances()

    if session is not None:
        db_provider_instances = await build_provider_instances_from_db(session)
        if not db_provider_instances:
            return config_provider_instances
        merged = merge_provider_instances(db_provider_instances, config_provider_instances)
        return _filter_unconfigured_opt_in_providers(merged, config_provider_instances)

    manager = get_db_manager()
    if not manager.is_initialized:
        return config_provider_instances

    async with manager.get_session() as db_session:
        db_provider_instances = await build_provider_instances_from_db(db_session)
    if not db_provider_instances:
        return config_provider_instances
    merged = merge_provider_instances(db_provider_instances, config_provider_instances)
    return _filter_unconfigured_opt_in_providers(merged, config_provider_instances)
