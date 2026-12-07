# -*- coding: utf-8 -*-
"""Explicit initializer for provider-declared schemas and additive upgrades."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Mapping

from sqlalchemy import Column, MetaData, String, Table, inspect, select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.atlasclaw.core.config import ConfigManager
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase,
    has_legacy_sources,
    load_provider_schema,
    resolve_storage_namespace_aliases,
    _instance_state_key,
)
from app.atlasclaw.db.database import DatabaseConfig, init_database


async def _initialize(config_path: str | None, provider_filter: str | None,
                      register_empty_instances: set[str] | None = None,
                      verify_only: bool = False) -> int:
    manager_config = ConfigManager(config_path).load()
    config_dict = manager_config.model_dump(mode="python")
    workspace_path = Path(manager_config.workspace.path)
    configured_provider_instances = config_dict.get("service_providers", {})
    provider_root = Path(manager_config.providers_root)
    if not provider_root.is_dir():
        raise FileNotFoundError(f"providers_root does not exist: {provider_root}")
    register_empty_instances = register_empty_instances or set()
    if verify_only and register_empty_instances:
        raise ValueError("--verify-only cannot be combined with --register-empty-instance")
    available_instances: set[str] = set()
    for root in (path for path in provider_root.iterdir() if path.is_dir()):
        if ((provider_filter and root.name != provider_filter)
                or not (root / "dbschema.json").is_file()):
            continue
        instances = configured_provider_instances.get(root.name, {})
        if isinstance(instances, dict) and instances:
            available_instances.update(str(name) for name in instances)
        else:
            available_instances.add("__initializer__")
    unknown_empty_instances = register_empty_instances - available_instances
    if unknown_empty_instances:
        raise RuntimeError(
            "Cannot register unknown or unselected configured instances as empty: "
            + ", ".join(sorted(unknown_empty_instances))
        )

    db_manager = await init_database(DatabaseConfig.from_config(config_dict))
    db_manager._provider_storage_explicit_init = True
    try:
        initialized = 0
        verified_shared_namespaces: set[tuple[str, str]] = set()
        for root in sorted(path for path in provider_root.iterdir() if path.is_dir()):
            if provider_filter and root.name != provider_filter:
                continue
            if not (root / "dbschema.json").is_file():
                continue
            schema = load_provider_schema(root)
            instances = configured_provider_instances.get(root.name, {})
            if not isinstance(instances, dict):
                instances = {}
            if not instances:
                instances = {"__initializer__": {}}
            verified_shared_namespaces.update(await _verified_shared_namespaces(
                db_manager, root.name, schema, instances, workspace_path,
            ))
            db_manager._provider_storage_verified_shared_namespaces = verified_shared_namespaces
            for instance_name, instance_config in instances.items():
                explicit_empty = str(instance_name) in register_empty_instances
                source_present = has_legacy_sources(
                    schema, {str(instance_name): instance_config}, workspace=workspace_path,
                    provider_type=root.name,
                )
                if explicit_empty and source_present:
                    raise RuntimeError(
                        f"Cannot register {root.name}/{instance_name} as empty while legacy sources exist"
                    )
                namespace_aliases = resolve_storage_namespace_aliases(
                    schema, instance_config if isinstance(instance_config, dict) else {},
                    workspace=workspace_path, provider_type=root.name,
                )
                database = ProviderDatabase(
                    db_manager, schema, root.name, str(instance_name), "__initializer__",
                    namespace_aliases=namespace_aliases,
                )
                if verify_only:
                    await database.initialize(verify_only=True)
                    print(f"verified {root.name}/{instance_name} schema v{schema.schema_version}")
                    initialized += 1
                    continue
                initialize_options = {
                    "allow_migration_required": True,
                    "gate_new_schema": source_present,
                }
                if explicit_empty:
                    initialize_options["register_empty_instance"] = True
                await database.initialize(**initialize_options)
                if explicit_empty:
                    await database.initialize(verify_only=True)
                print(f"initialized {root.name}/{instance_name} schema v{schema.schema_version}")
                initialized += 1
        if not initialized:
            raise RuntimeError("No provider database schemas were initialized")
        return 0
    finally:
        db_manager._provider_storage_explicit_init = False
        db_manager._provider_storage_verified_shared_namespaces = set()
        await db_manager.close()


async def _verified_shared_namespaces(db_manager: Any, provider_type: str, schema: Any,
                                     instances: Mapping[str, Any],
                                     workspace_path: Path) -> set[tuple[str, str]]:
    """Attest aliases that already have a configured, ready instance using them."""
    if not any(policy.namespace_alias for policy in schema.resources.values()):
        return set()
    state = Table(
        "atlasclaw_provider_schema_state", MetaData(),
        Column("provider_type", String(64)), Column("instance_namespace", String(64)),
        Column("status", String(32)),
    )
    async with db_manager.engine.connect() as connection:
        has_state = await connection.run_sync(
            lambda sync_connection: inspect(sync_connection).has_table(state.name)
        )
        if not has_state:
            return set()
        result = set()
        for instance_name, instance_config in instances.items():
            aliases = resolve_storage_namespace_aliases(
                schema, instance_config if isinstance(instance_config, dict) else {},
                workspace=workspace_path, provider_type=provider_type,
            )
            database = ProviderDatabase(
                db_manager, schema, provider_type, str(instance_name), "__initializer__",
                namespace_aliases=aliases,
            )
            shared_namespaces = {
                database.namespace_for(resource)
                for resource, policy in schema.resources.items()
                if policy.namespace_alias
            }
            if not shared_namespaces:
                continue
            status = (await connection.execute(select(state.c.status).where(
                state.c.provider_type == provider_type,
                state.c.instance_namespace == _instance_state_key(str(instance_name)),
            ))).scalar_one_or_none()
            if status == "ready":
                result.update((provider_type, namespace) for namespace in shared_namespaces)
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="AtlasClaw config path (defaults to ATLASCLAW_CONFIG)")
    parser.add_argument("--provider", help="Initialize only this provider type")
    parser.add_argument(
        "--register-empty-instance", action="append", default=[],
        help="Explicitly activate a named configured instance after confirming it has no legacy sources",
    )
    parser.add_argument(
        "--verify-only", action="store_true",
        help="Verify provider schemas and activation state without initializing or migrating them",
    )
    args = parser.parse_args()
    if args.verify_only and args.register_empty_instance:
        parser.error("--verify-only cannot be combined with --register-empty-instance")
    config_path = str(Path(args.config).resolve()) if args.config else None
    if config_path:
        os.environ["ATLASCLAW_CONFIG"] = config_path
    return asyncio.run(_initialize(
        config_path, args.provider, set(args.register_empty_instance), args.verify_only,
    ))


if __name__ == "__main__":
    raise SystemExit(main())
