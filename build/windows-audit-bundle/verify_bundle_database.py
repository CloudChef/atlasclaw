#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verify configured bundle schemas through Core without changing provider state."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path


async def verify(config_path: Path, provider_type: str) -> None:
    """Require every explicitly configured instance to have a ready schema."""
    from app.atlasclaw.core.config import ConfigManager
    from app.atlasclaw.core.provider_storage import (
        ProviderDatabase, load_provider_schema, resolve_storage_namespace_aliases,
    )
    from app.atlasclaw.db.database import DatabaseConfig, init_database

    config = ConfigManager(str(config_path)).load()
    values = config.model_dump(mode="python")
    instances = values.get("service_providers", {}).get(provider_type, {})
    if not isinstance(instances, dict) or not instances:
        raise RuntimeError(f"No configured instances for {provider_type}")
    schema = load_provider_schema(Path(config.providers_root) / provider_type)
    manager = await init_database(DatabaseConfig.from_config(values))
    try:
        for name, settings in instances.items():
            aliases = resolve_storage_namespace_aliases(
                schema, settings if isinstance(settings, dict) else {},
                workspace=Path(config.workspace.path), provider_type=provider_type,
            )
            database = ProviderDatabase(
                manager, schema, provider_type, str(name), "__bundle_verifier__",
                namespace_aliases=aliases,
            )
            await database.initialize(verify_only=True)
            print(f"verified {provider_type}/{name} schema v{schema.schema_version}")
    finally:
        await manager.close()


def main() -> None:
    """Run as an installed helper or from the standalone packaging directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--provider", default="audit-report")
    parser.add_argument("--app-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    sys.path.insert(0, str(args.app_root.resolve()))
    config = args.config.resolve()
    os.environ["ATLASCLAW_CONFIG"] = str(config)
    asyncio.run(verify(config, args.provider))


if __name__ == "__main__":
    main()
