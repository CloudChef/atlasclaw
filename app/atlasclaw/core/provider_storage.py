# -*- coding: utf-8 -*-
"""Core-owned async storage for provider-declared relational resources."""
from __future__ import annotations

import hashlib
import base64
import hmac
import importlib.util
import json
import re
import secrets
import asyncio
import contextvars
import time
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Mapping, Optional, Sequence

from sqlalchemy import ForeignKeyConstraint, Index, Integer, MetaData, String, Table, Text, UniqueConstraint, and_, delete, exists, func, insert, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.schema import CreateColumn
from sqlalchemy.sql.schema import Column

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SCOPES = {"owner", "tenant", "shared", "global"}
_OPS = {"eq", "in", "contains", "is_null", "any_of"}
_INITIALIZER_LOCK = asyncio.Lock()
_READY_SCHEMAS: weakref.WeakKeyDictionary[Any, set[tuple[str, str, str]]] = weakref.WeakKeyDictionary()


_PG_CONFLICT_SQLSTATES = frozenset({"40P01", "40001", "55P03"})


def _pg_advisory_lock_key(provider_type: str) -> int:
    """Derive a deterministic signed 64-bit PostgreSQL advisory lock key."""
    digest = hashlib.sha256(f"atlasclaw_provider_schema:{provider_type}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@asynccontextmanager
async def _provider_initializer_connection(
    engine: Any,
    provider_type: str,
    *,
    acquire_lock: bool,
):
    """Open an initializer transaction and serialize network-DB schema changes across workers."""
    dialect_name = str(getattr(getattr(engine, "dialect", None), "name", ""))

    if acquire_lock and dialect_name == "postgresql":
        lock_id = _pg_advisory_lock_key(provider_type)
        async with engine.begin() as connection:
            await connection.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"),
                {"lock_id": lock_id},
            )
            yield connection
        return

    if not acquire_lock or dialect_name not in {"mysql", "mariadb"}:
        async with engine.begin() as connection:
            yield connection
        return

    lock_name = "atlasclaw_provider_schema_" + hashlib.sha256(
        provider_type.encode("utf-8")
    ).hexdigest()[:32]
    async with engine.connect() as connection:
        try:
            result = await connection.execute(
                text("SELECT GET_LOCK(:lock_name, :timeout_seconds)"),
                {"lock_name": lock_name, "timeout_seconds": 30},
            )
            if result.scalar_one_or_none() != 1:
                raise ProviderStorageError("Could not acquire provider schema initialization lock")
            # GET_LOCK survives transaction boundaries. Commit its implicit
            # read transaction, then keep the advisory lock through DDL commit.
            await connection.commit()
        except BaseException:
            await connection.invalidate()
            raise
        try:
            async with connection.begin():
                yield connection
        finally:
            try:
                result = await connection.execute(
                    text("SELECT RELEASE_LOCK(:lock_name)"), {"lock_name": lock_name}
                )
                if result.scalar_one_or_none() != 1:
                    raise ProviderStorageError("Could not release provider schema initialization lock")
                await connection.commit()
            except BaseException:
                await connection.invalidate()
                raise


# Anonymous mode has no JWT secret; sign capabilities with a per-process random key.
_EPHEMERAL_CAPABILITY_KEY = secrets.token_bytes(32)


def _http_capability_key() -> bytes:
    """Use Core's shared JWT signing secret so workers verify the same capability."""
    from app.atlasclaw.auth.config import AuthConfig
    from app.atlasclaw.core.config import get_config

    raw_auth = getattr(get_config(), "auth", None)
    auth = raw_auth if isinstance(raw_auth, AuthConfig) else AuthConfig(**(raw_auth or {}))
    secret = auth.jwt.expanded().secret_key
    return secret.encode("utf-8") if secret else _EPHEMERAL_CAPABILITY_KEY


class ProviderSchemaError(ValueError):
    """Raised when a provider database declaration is invalid."""


class ProviderStorageError(RuntimeError):
    """Raised when a provider storage operation cannot be completed."""


class ProviderStorageConflict(ProviderStorageError):
    """Raised when transient database write contention rolled back a transaction."""


def _is_provider_storage_conflict(error: BaseException, dialect: str) -> bool:
    """Recognize only known SQLite busy, MySQL, and PostgreSQL deadlock/lock-timeout errors."""
    if not isinstance(error, OperationalError):
        return False
    original = error.orig
    args = getattr(original, "args", ())
    code = args[0] if args else None
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if dialect == "sqlite":
        sqlite_code = getattr(original, "sqlite_errorcode", code)
        if isinstance(sqlite_code, int):
            return sqlite_code & 0xFF in {5, 6}
        message = str(original).casefold()
        return "database is locked" in message or "database is busy" in message
    if dialect in {"mysql", "mariadb"}:
        return code in {1205, 1213} or sqlstate == "40001"
    if dialect == "postgresql":
        return sqlstate in _PG_CONFLICT_SQLSTATES
    return False


def _is_mysql_primary_key_duplicate(error: IntegrityError) -> bool:
    """Recognize only MySQL/MariaDB's duplicate-PK signal, not other integrity errors."""
    original = error.orig
    args = getattr(original, "args", ())
    error_code = args[0] if args else None
    message = str(args[1] if len(args) > 1 else original).lower()
    return error_code == 1062 and re.search(
        r"for key ['`](?:[^'`]*\.)?primary['`]", message
    ) is not None


def _is_mysql_named_unique_duplicate(error: IntegrityError, constraint_name: str) -> bool:
    """Recognize a duplicate for one exact MySQL/MariaDB unique key."""
    original = error.orig
    args = getattr(original, "args", ())
    error_code = args[0] if args else None
    message = str(args[1] if len(args) > 1 else original).lower()
    expected = re.escape(constraint_name.lower())
    return error_code == 1062 and re.search(
        rf"for key ['`](?:[^'`]*\.)?{expected}['`]", message
    ) is not None


@dataclass(frozen=True)
class ResourcePolicy:
    name: str
    table: str
    scope: str
    operations: Mapping[str, str]
    owner_field: Optional[str] = None
    tenant_field: Optional[str] = None
    parent: Optional[Mapping[str, str]] = None
    shared_acl: Optional[Mapping[str, str]] = None
    filters: tuple[str, ...] = ("eq", "in", "contains", "is_null")
    sortable: tuple[str, ...] = ()
    namespace_alias: Optional[str] = None
    association_filters: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    manager_operation: Optional[str] = None
    manager_operations: tuple[str, ...] = ()
    read_manager_operations: tuple[str, ...] = ()
    management_operations: tuple[str, ...] = ()
    management_fields: tuple[str, ...] = ()
    management_delete_operations: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderSchema:
    provider_type: str
    format_version: int
    schema_version: int
    models: Path
    resources: Mapping[str, ResourcePolicy]
    tables: Mapping[str, Table]
    migrations: tuple[Mapping[str, Any], ...] = ()
    legacy_mappings: tuple[Mapping[str, Any], ...] = ()
    legacy_sources: tuple[Mapping[str, Any], ...] = ()
    fingerprint: str = ""


def load_provider_schema(provider_root: str | Path) -> ProviderSchema:
    """Load and validate ``dbschema.json`` and the provider ``TABLES`` module."""
    root = Path(provider_root).resolve()
    manifest_path = root / "dbschema.json"
    if not manifest_path.is_file():
        raise ProviderSchemaError(f"Missing dbschema.json: {root}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProviderSchemaError(f"Invalid dbschema.json: {manifest_path}") from exc
    if raw.get("format_version") != 1 or int(raw.get("schema_version", 0)) < 1:
        raise ProviderSchemaError("Unsupported provider database schema version")
    provider_type = str(raw.get("provider_type", "")).strip().lower()
    if not _IDENTIFIER.fullmatch(provider_type):
        raise ProviderSchemaError("Invalid provider_type")
    model_name = str(raw.get("models", "")).strip().replace("\\", "/")
    model_path = (root / model_name).resolve()
    if not model_name or Path(model_name).is_absolute() or ".." in Path(model_name).parts:
        raise ProviderSchemaError("models must be a relative provider-local path")
    try:
        model_path.relative_to(root)
    except ValueError as exc:
        raise ProviderSchemaError("models path escapes provider root") from exc
    if not model_path.is_file():
        raise ProviderSchemaError(f"Missing provider models module: {model_path}")
    spec = importlib.util.spec_from_file_location(f"atlasclaw_provider_{provider_type}_models", model_path)
    if spec is None or spec.loader is None:
        raise ProviderSchemaError("Unable to load provider models module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tables = getattr(module, "TABLES", None)
    if not isinstance(tables, Mapping):
        raise ProviderSchemaError("Provider models must export TABLES mapping")
    resources: dict[str, ResourcePolicy] = {}
    for item in raw.get("resources", []):
        if not isinstance(item, Mapping):
            raise ProviderSchemaError("Resource declarations must be objects")
        name, table_name = str(item.get("name", "")), str(item.get("table", ""))
        if not re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", name) or not re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", table_name):
            raise ProviderSchemaError(f"Invalid resource/table name: {name}")
        if name in resources or table_name in {p.table for p in resources.values()}:
            raise ProviderSchemaError(f"Duplicate provider resource: {name}")
        scope = str(item.get("scope", ""))
        if scope not in _SCOPES:
            raise ProviderSchemaError(f"Invalid scope for {name}")
        declared_filters = tuple(str(x) for x in item.get("filters", ()))
        if any(x not in _OPS for x in declared_filters):
            raise ProviderSchemaError(f"Unsupported filter operator for {name}")
        operations = item.get("operations", {})
        if not isinstance(operations, Mapping):
            raise ProviderSchemaError(f"Invalid operations for {name}")
        resources[name] = ResourcePolicy(name, table_name, scope, dict(operations),
            item.get("owner_field"), item.get("tenant_field"), item.get("parent"),
            item.get("shared_acl"), declared_filters or tuple(_OPS),
            tuple(str(x) for x in item.get("sortable", ())), item.get("namespace_alias"),
            dict(item.get("association_filters", {})), item.get("manager_operation"),
            tuple(str(x) for x in item.get("manager_operations", ())),
            tuple(str(x) for x in item.get("read_manager_operations", ())),
            tuple(str(x) for x in item.get("management_operations", ())),
            tuple(str(x) for x in item.get("management_fields", ())),
            tuple(str(x) for x in item.get("management_delete_operations", ())))
    for name, policy in resources.items():
        table = tables.get(name)
        if table is None:
            table = tables.get(policy.table)
        if not isinstance(table, Table):
            raise ProviderSchemaError(f"TABLES missing resource: {name}")
        if policy.table in {"users", "roles"}:
            raise ProviderSchemaError("Provider resources cannot declare Core identity tables")
        if policy.owner_field and policy.owner_field not in table.c:
            raise ProviderSchemaError(f"owner_field missing from TABLES resource: {name}")
        if policy.tenant_field and policy.tenant_field not in table.c:
            raise ProviderSchemaError(f"tenant_field missing from TABLES resource: {name}")
        if policy.parent and not isinstance(policy.parent, Mapping):
            raise ProviderSchemaError(f"Invalid parent declaration for {name}")
        if (set(policy.management_fields) - set(table.c.keys())
                or any(not field for field in policy.management_operations)
                or set(policy.management_delete_operations) - set(policy.management_operations)
                or bool(policy.management_fields) != bool(policy.management_operations)):
            raise ProviderSchemaError(f"Invalid management metadata projection for {name}")
        if policy.shared_acl and not isinstance(policy.shared_acl, Mapping):
            raise ProviderSchemaError(f"Invalid shared ACL declaration for {name}")
        unknown_operations = set(policy.operations) - {"read", "create", "update", "delete"}
        if unknown_operations or any(not str(value).strip() for value in policy.operations.values()):
            raise ProviderSchemaError(f"Invalid operation policy for {name}")
        if policy.scope == "owner" and not policy.owner_field and not policy.parent:
            raise ProviderSchemaError(f"Owner-scoped resource requires owner_field: {name}")
        for association_name, relation in policy.association_filters.items():
            if not isinstance(relation, Mapping) or relation.get("resource") not in resources:
                raise ProviderSchemaError(f"Invalid association filter resource: {name}.{association_name}")
    for name, policy in resources.items():
        if policy.shared_acl:
            acl = policy.shared_acl
            grant_name = str(acl.get("grant_resource") or "")
            grant_policy = resources.get(grant_name)
            if not grant_policy:
                raise ProviderSchemaError(f"Shared ACL grant_resource is not declared: {name}")
            grant_table = tables.get(grant_name) if tables.get(grant_name) is not None else tables.get(grant_policy.table)
            policy_table = tables.get(name) if tables.get(name) is not None else tables.get(policy.table)
            if (str(acl.get("parent_field") or "id") not in policy_table.c
                    or str(acl.get("grant_parent_field") or "document_id") not in grant_table.c
                    or str(acl.get("role_field") or "role_id") not in grant_table.c
                    or not str(acl.get("all_roles_value") or "*")):
                raise ProviderSchemaError(f"Invalid shared ACL fields: {name}")
        if policy.parent:
            parent_name = str(policy.parent.get("resource") or "")
            if parent_name not in resources:
                raise ProviderSchemaError(f"Undeclared parent resource for {name}")
            parent_policy = resources[parent_name]
            if "via_resource" in policy.parent:
                via_name = str(policy.parent.get("via_resource") or "")
                if via_name not in resources:
                    raise ProviderSchemaError(f"Undeclared through-parent resource for {name}")
            elif str(policy.parent.get("field") or "") not in (tables.get(name) if tables.get(name) is not None else tables[policy.table]).c:
                raise ProviderSchemaError(f"Invalid parent field for {name}")

    def visit_parent(resource_name: str, visiting: set[str], visited: set[str]) -> None:
        if resource_name in visiting:
            raise ProviderSchemaError("Provider parent-resource cycle detected")
        if resource_name in visited:
            return
        visiting.add(resource_name)
        parent = resources[resource_name].parent
        if parent:
            visit_parent(str(parent["resource"]), visiting, visited)
        visiting.remove(resource_name)
        visited.add(resource_name)

    visited: set[str] = set()
    for resource_name in resources:
        visit_parent(resource_name, set(), visited)
    canonical_manifest = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    canonical_models = model_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    fingerprint = hashlib.sha256(
        canonical_manifest.encode("utf-8") + b"\0" + canonical_models.encode("utf-8")
    ).hexdigest()
    return ProviderSchema(provider_type, 1, int(raw["schema_version"]), model_path,
                          resources, {n: (tables.get(n) if tables.get(n) is not None else tables[p.table]) for n, p in resources.items()},
                          tuple(raw.get("migrations", ())), tuple(raw.get("legacy_mappings", ())),
                          tuple(raw.get("legacy_sources", ())), fingerprint)


def has_legacy_sources(schema: ProviderSchema, instances: Mapping[str, Mapping[str, Any]], *,
                       workspace: str | Path | None = None, provider_type: str = "") -> bool:
    """Check declared configured source roots for non-empty legacy files."""
    import os

    for config in instances.values():
        if not isinstance(config, Mapping):
            continue
        for source in schema.legacy_sources:
            key = str(source.get("config_key") or "")
            configured_root = str(config.get(key) or "").strip() if key else ""
            host_root = str(source.get("host_root") or "")
            if configured_root:
                root = Path(os.path.expandvars(os.path.expanduser(configured_root)))
                if not root.is_absolute():
                    root = (Path(workspace).resolve() if workspace else Path.cwd()) / root
            elif workspace and host_root in {"shared_data_dir", "provider_data_dir"}:
                root = Path(workspace).resolve() / ".provider-data" / provider_type
                if host_root == "shared_data_dir":
                    root /= "_shared"
            else:
                continue
            filename = str(source.get("file") or "")
            pattern = str(source.get("glob") or "")
            candidates = [root / filename] if filename else list(root.glob(pattern)) if pattern else []
            if any(path.is_file() and path.stat().st_size > 0 for path in candidates):
                return True
    return False


def resolve_storage_namespace_aliases(schema: ProviderSchema, config: Mapping[str, Any], *,
                                      workspace: str | Path, provider_type: str) -> dict[str, str]:
    """Resolve declared namespace groups from trusted configured storage roots.

    Paths are never stored or exposed as namespace values. Equal resolved roots
    map to the same opaque stable digest; different roots remain isolated.
    """
    import os

    aliases = {policy.namespace_alias for policy in schema.resources.values() if policy.namespace_alias}
    explicit = config.get("storage_namespace_aliases", {})
    result = dict(explicit) if isinstance(explicit, Mapping) else {}
    for alias in aliases - result.keys():
        descriptor = next((item for item in schema.legacy_sources
                           if item.get("namespace_alias") == alias), None)
        if descriptor is None:
            continue
        config_key = str(descriptor.get("config_key") or "")
        configured_root = str(config.get(config_key) or "").strip() if config_key else ""
        if configured_root:
            root = Path(os.path.expandvars(os.path.expanduser(configured_root)))
            if not root.is_absolute():
                root = Path(workspace).resolve() / root
        elif descriptor.get("host_root") == "shared_data_dir":
            root = Path(workspace).resolve() / ".provider-data" / provider_type / "_shared"
        elif descriptor.get("host_root") == "provider_data_dir":
            root = Path(workspace).resolve() / ".provider-data" / provider_type
        else:
            continue
        canonical_root = os.path.normcase(str(root.resolve(strict=False)))
        result[str(alias)] = hashlib.sha256(
            f"{provider_type}\0{alias}\0{canonical_root}".encode("utf-8")
        ).hexdigest()[:32]
    return {str(key): str(value) for key, value in result.items()}


class ProviderDatabase:
    """Scoped async CRUD facade backed by the Core ``DatabaseManager``."""

    def __init__(self, manager: Any, schema: ProviderSchema, provider_type: str,
                 instance: str, user_id: str, tenant_id: str = "default",
                 role_ids: Sequence[str] = (), allowed_operations: Sequence[str] = (),
                 service: bool = False, is_admin: bool = False,
                 namespace_aliases: Mapping[str, str] | None = None) -> None:
        self.manager, self.schema = manager, schema
        self.provider_type, self.instance = provider_type, instance
        self.user_id, self.tenant_id = str(user_id), str(tenant_id)
        self.role_ids, self.allowed_operations, self.service = tuple(role_ids), tuple(allowed_operations), service
        self.is_admin = bool(is_admin)
        self.namespace_aliases = dict(namespace_aliases or {})
        self._tables: dict[str, Table] = {}
        self._session_var: contextvars.ContextVar[Any] = contextvars.ContextVar(f"provider_db_session_{id(self)}", default=None)

    def namespace_for(self, resource: str) -> str:
        """Return the trusted internal namespace for a declared resource."""
        policy = self.schema.resources.get(resource)
        if policy is None:
            raise ProviderStorageError(f"Unknown provider resource: {resource}")
        alias = policy.namespace_alias
        trusted_group = self.namespace_aliases.get(alias, "") if alias else ""
        return _safe_namespace(trusted_group or (self.instance if alias else self.instance))

    def issue_http_capability(self, resource: str, actions: Sequence[str], *, ttl_seconds: int = 60) -> str:
        """Issue a short-lived, actor-bound credential for a provider's HTTP client."""
        policy = self.schema.resources.get(resource)
        if policy is None:
            raise ProviderStorageError(f"Unknown provider resource: {resource}")
        if not self.user_id:
            raise PermissionError("A Core user identity is required")
        valid = {"read", "create", "update", "delete"}
        requested = tuple(sorted(set(actions)))
        if not requested or set(requested) - valid:
            raise ValueError("Invalid capability actions")
        for action in requested:
            self._require_operation(policy, action)
        payload = {"purpose": "provider-storage", "user": self.user_id, "provider": self.provider_type,
                   "instance": self.instance, "resource": resource, "actions": requested,
                   "exp": int(time.time()) + min(max(int(ttl_seconds), 1), 120)}
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        signature = hmac.new(_http_capability_key(), body.encode(), hashlib.sha256).hexdigest()
        return f"{body}.{signature}"


    async def initialize(self, *, allow_migration_required: bool = False, read_only: bool = False,
                         require_migration: bool = False, gate_new_schema: bool = False,
                         verify_only: bool = False, register_empty_instance: bool = False) -> None:
        if register_empty_instance and (require_migration or gate_new_schema):
            raise ProviderStorageError(
                "Cannot register an empty instance while legacy migration is required"
            )
        if not self.manager.is_initialized:
            raise ProviderStorageError("Database is not initialized")
        db_config = getattr(self.manager, "_config", None)
        verify_only = verify_only or (
            getattr(db_config, "db_type", "sqlite") != "sqlite"
            and not getattr(self.manager, "_provider_storage_explicit_init", False)
        )
        current_engine = self.manager.engine
        dialect_name = str(getattr(getattr(current_engine, "dialect", None), "name", ""))
        ident_limit = _identifier_limit(dialect_name)
        target_schema = getattr(db_config, "schema_name", None) if dialect_name == "postgresql" else None
        metadata = MetaData()
        # A fixed hash avoids overlong/colliding identifiers for hyphenated
        # provider IDs and instance names. Scope columns preserve shared rows.
        provider_hash = hashlib.sha256(self.provider_type.encode()).hexdigest()[:10]
        prefix = f"ac_{provider_hash}_"
        fk_specs: dict[str, list[tuple[list[str], str, list[str]]]] = {}
        source_fk_constraints: list[tuple[Table, ForeignKeyConstraint, list[Any]]] = []
        # Table.to_metadata copies ForeignKeys with their original logical table
        # names. Temporarily detach them synchronously (no await/yield in this
        # block), clone the columns, then restore the provider declaration before
        # this method can share control with another task.
        for name, source in self.schema.tables.items():
            fk_specs[name] = []
            for constraint in [item for item in source.constraints if isinstance(item, ForeignKeyConstraint)]:
                target_table = None
                target_columns = []
                for foreign_key in constraint.elements:
                    source_target, _, target_column = foreign_key.target_fullname.partition(".")
                    target_table = target_table or source_target
                    if target_table != source_target:
                        raise ProviderSchemaError("One foreign key cannot span provider resources")
                    target_columns.append(target_column)
                fk_specs[name].append(([element.parent.name for element in constraint.elements], target_table or "", target_columns))
                source_fk_constraints.append((source, constraint, list(constraint.elements)))
                source.constraints.remove(constraint)
                for element in constraint.elements:
                    element.parent.foreign_keys.discard(element)
        for name, policy in self.schema.resources.items():
            source = self.schema.tables[name]
            suffix = hashlib.sha256(policy.table.encode()).hexdigest()[:8]
            max_base = 40 if ident_limit <= 63 else 41
            physical_name = f"{prefix}{policy.table[:max_base]}_{suffix}"
            self._tables[name] = source.to_metadata(metadata, name=physical_name)
            if "instance_namespace" not in self._tables[name].c:
                self._tables[name].append_column(Column("instance_namespace", String(64), nullable=False, primary_key=True))
            for index in list(self._tables[name].indexes):
                if index.unique and "instance_namespace" not in {column.name for column in index.columns}:
                    columns = [column for column in index.columns] + [self._tables[name].c.instance_namespace]
                    self._tables[name].indexes.remove(index)
                    Index(
                        _bounded_identifier(f"{prefix}{index.name or 'idx'}", max_length=ident_limit),
                        *columns,
                        unique=True,
                    )
                else:
                    index.name = _bounded_identifier(f"{prefix}{index.name or 'idx'}", max_length=ident_limit)
        for source, constraint, elements in source_fk_constraints:
            source.append_constraint(constraint)
            for element in elements:
                element.parent.foreign_keys.add(element)
        physical_by_source = {
            self.schema.tables[name].name: table.name for name, table in self._tables.items()
        }
        for resource_name, table in self._tables.items():
            for constraint in list(table.constraints):
                if isinstance(constraint, UniqueConstraint) and "instance_namespace" not in {column.name for column in constraint.columns}:
                    local_columns = [column.name for column in constraint.columns]
                    table.constraints.remove(constraint)
                    table.append_constraint(UniqueConstraint(
                        *local_columns, "instance_namespace",
                        name=_bounded_identifier(
                            f"{prefix}uq_{table.name}_{'_'.join(local_columns)}",
                            max_length=ident_limit,
                        ),
                    ))
            for local_columns, target_table, target_columns in fk_specs[resource_name]:
                physical_target = physical_by_source.get(target_table)
                if physical_target is None:
                    raise ProviderSchemaError("Provider foreign keys must reference declared provider resources")
                table.append_constraint(ForeignKeyConstraint(
                    local_columns + ["instance_namespace"],
                    [f"{physical_target}.{column}" for column in target_columns] + [f"{physical_target}.instance_namespace"],
                    name=_bounded_identifier(
                        f"{prefix}fk_{hashlib.sha256((table.name + physical_target + '_'.join(local_columns)).encode()).hexdigest()[:16]}",
                        max_length=ident_limit,
                    ),
                ))
        if getattr(self.manager, "_provider_storage_engine", None) is not current_engine:
            self.manager._provider_storage_engine = current_engine
            _READY_SCHEMAS[self.manager] = set()
        ready_key = (self.provider_type, _instance_state_key(self.instance), self.schema.fingerprint)
        instance_state_key = _instance_state_key(self.instance)
        ready_for_manager = _READY_SCHEMAS.setdefault(self.manager, set())
        ledger = Table(
            "atlasclaw_provider_schema_state", metadata,
            Column("provider_type", String(64), primary_key=True),
            Column("instance_namespace", String(64), primary_key=True),
            Column("schema_version", Integer, nullable=False),
            Column("fingerprint", String(64), nullable=False),
            Column("status", String(32), nullable=False),
        )
        if ready_key in ready_for_manager and not (read_only or require_migration or gate_new_schema):
            try:
                async with self.manager.engine.connect() as connection:
                    state = await connection.execute(select(
                        ledger.c.instance_namespace, ledger.c.status,
                    ).where(
                        ledger.c.provider_type == self.provider_type,
                        ledger.c.instance_namespace.in_(('_schema', instance_state_key)),
                    ))
                    statuses = {str(row["instance_namespace"]): str(row["status"])
                                for row in state.mappings().all()}
                    if statuses.get("_schema") == "ready" and statuses.get(instance_state_key) == "ready":
                        return
            except SQLAlchemyError:
                pass
            ready_for_manager.discard(ready_key)
        if read_only:
            return
        migration_required = False
        schema_ready = False
        async with _INITIALIZER_LOCK:
            async with _provider_initializer_connection(
                self.manager.engine,
                self.provider_type,
                acquire_lock=not (verify_only or read_only),
            ) as connection:
                if target_schema:
                    from app.atlasclaw.db.database import verify_active_schema

                    await verify_active_schema(connection, target_schema)
                ledger_exists = await connection.run_sync(
                    lambda conn: __import__("sqlalchemy").inspect(conn).has_table(
                        ledger.name, schema=target_schema
                    )
                )
                current = None
                if ledger_exists:
                    state = await connection.execute(select(ledger).where(
                        ledger.c.provider_type == self.provider_type,
                        ledger.c.instance_namespace == "_schema",
                    ))
                    current = state.mappings().first()
                if current and (current["schema_version"] != self.schema.schema_version or current["fingerprint"] != self.schema.fingerprint):
                    if current["schema_version"] >= self.schema.schema_version or read_only or verify_only:
                        raise ProviderStorageError("Provider schema drift requires an explicit additive migration")
                    await self._apply_additive_upgrades(connection, ledger, current, target_schema=target_schema)
                    current = {**current, "schema_version": self.schema.schema_version,
                               "fingerprint": self.schema.fingerprint, "status": "ready"}
                if current and current["status"] == "migration_required":
                    physical_tables = await connection.run_sync(
                        lambda conn: set(__import__("sqlalchemy").inspect(conn).get_table_names(schema=target_schema))
                    )
                    if {table.name for table in self._tables.values()} <= physical_tables:
                        await connection.execute(update(ledger).where(
                            ledger.c.provider_type == self.provider_type,
                            ledger.c.instance_namespace == "_schema",
                        ).values(status="ready"))
                        current = {**current, "status": "ready"}
                elif current and current["status"] != "ready":
                    raise ProviderStorageError("Provider physical schema migration is not complete")
                if verify_only:
                    if not ledger_exists or not current:
                        raise ProviderStorageError("MySQL provider schema is missing; run the explicit initializer")
                    existing_tables = await connection.run_sync(
                        lambda conn: set(__import__("sqlalchemy").inspect(conn).get_table_names(schema=target_schema))
                    )
                    missing = {table.name for table in self._tables.values()} - existing_tables
                    if missing:
                        raise ProviderStorageError("MySQL provider tables are missing; run the explicit initializer")
                    schema_ready = current["status"] == "ready"
                    if not schema_ready:
                        raise ProviderStorageError("Provider physical schema is not ready")
                    instance_result = await connection.execute(select(ledger).where(
                        ledger.c.provider_type == self.provider_type,
                        ledger.c.instance_namespace == instance_state_key,
                    ))
                    instance_state = instance_result.mappings().first()
                    if instance_state is None or (
                        instance_state["status"] != "ready"
                        and not (allow_migration_required
                                 and instance_state["status"] == "migration_required")
                    ):
                        raise ProviderStorageError("Provider instance migration is not verified and activated")
                    ready_for_manager.add(ready_key)
                    return
                if not current:
                    await connection.run_sync(metadata.create_all)
                elif current["status"] == "ready":
                    existing_tables = await connection.run_sync(
                        lambda conn: set(__import__("sqlalchemy").inspect(conn).get_table_names(schema=target_schema))
                    )
                    missing = {table.name for table in self._tables.values()} - existing_tables
                    if missing:
                        raise ProviderStorageError("Provider tables are missing; explicit repair is required")
                if not current:
                    await connection.execute(insert(ledger).values(
                        provider_type=self.provider_type,
                        instance_namespace="_schema",
                        schema_version=self.schema.schema_version,
                        fingerprint=self.schema.fingerprint,
                        status="ready",
                    ))
                    migration_required = bool(require_migration or gate_new_schema)
                    schema_ready = True
                else:
                    schema_ready = current["status"] == "ready"
                instance_result = await connection.execute(select(ledger).where(
                    ledger.c.provider_type == self.provider_type,
                    ledger.c.instance_namespace == instance_state_key,
                ))
                instance_state = instance_result.mappings().first()
                if require_migration and instance_state and instance_state["status"] == "ready":
                    ready_for_manager.discard(ready_key)
                    await connection.execute(update(ledger).where(
                        ledger.c.provider_type == self.provider_type,
                        ledger.c.instance_namespace == instance_state_key,
                    ).values(status="migration_required"))
                    instance_state = {**instance_state, "status": "migration_required"}
                if instance_state is None:
                    if require_migration or gate_new_schema:
                        await connection.execute(insert(ledger).values(
                            provider_type=self.provider_type,
                            instance_namespace=instance_state_key,
                            schema_version=self.schema.schema_version,
                            fingerprint=self.schema.fingerprint,
                            status="migration_required",
                        ))
                        migration_required = True
                    elif current is None:
                        await connection.execute(insert(ledger).values(
                            provider_type=self.provider_type,
                            instance_namespace=instance_state_key,
                            schema_version=self.schema.schema_version,
                            fingerprint=self.schema.fingerprint,
                            status="ready",
                        ))
                    elif register_empty_instance and getattr(self.manager, "_provider_storage_explicit_init", False):
                        await self._require_empty_instance(connection)
                        await connection.execute(insert(ledger).values(
                            provider_type=self.provider_type,
                            instance_namespace=instance_state_key,
                            schema_version=self.schema.schema_version,
                            fingerprint=self.schema.fingerprint,
                            status="ready",
                        ))
                    elif getattr(self.manager, "_provider_storage_explicit_init", False):
                        await connection.execute(insert(ledger).values(
                            provider_type=self.provider_type,
                            instance_namespace=instance_state_key,
                            schema_version=self.schema.schema_version,
                            fingerprint=self.schema.fingerprint,
                            status="migration_required",
                        ))
                        migration_required = True
                    else:
                        raise ProviderStorageError(
                            "Provider instance migration is not verified; run the explicit migration verifier"
                        )
                elif instance_state["status"] != "ready":
                    if (register_empty_instance and instance_state["status"] == "migration_required"
                            and getattr(self.manager, "_provider_storage_explicit_init", False)):
                        await self._require_empty_instance(connection)
                        await connection.execute(update(ledger).where(
                            ledger.c.provider_type == self.provider_type,
                            ledger.c.instance_namespace == instance_state_key,
                        ).values(status="ready"))
                        instance_state = {**instance_state, "status": "ready"}
                    else:
                        migration_required = True
                    if instance_state["status"] != "ready" and instance_state["status"] != "migration_required":
                        raise ProviderStorageError("Provider instance migration is not verified and activated")
            if schema_ready:
                ready_for_manager.add(ready_key)
            else:
                raise ProviderStorageError("Provider physical schema is not ready")
        if migration_required and not allow_migration_required:
            raise ProviderStorageError("Provider database migration is required before access")
        if register_empty_instance and migration_required:
            raise ProviderStorageError("Empty-instance registration did not activate the configured instance")

    def _resource(self, name: str) -> tuple[ResourcePolicy, Table]:
        try:
            return self.schema.resources[name], self._tables[name]
        except KeyError as exc:
            raise ProviderStorageError(f"Unknown provider resource: {name}") from exc

    async def _require_empty_instance(self, connection: Any) -> None:
        """Refuse empty registration when this instance has business or import rows."""
        namespaces: set[str] = {_safe_namespace(self.instance)}
        shared_namespaces: set[str] = set()
        verified_shared = getattr(self.manager, "_provider_storage_verified_shared_namespaces", set())
        for resource, policy in self.schema.resources.items():
            table = self._tables[resource]
            namespace = self.namespace_for(resource)
            is_shared_alias = bool(policy.namespace_alias and namespace != _safe_namespace(self.instance))
            if is_shared_alias:
                shared_namespaces.add(namespace)
            else:
                namespaces.add(namespace)
            if "instance_namespace" in table.c:
                count = int((await connection.execute(select(func.count()).select_from(table).where(
                    table.c.instance_namespace == namespace
                ))).scalar_one())
                if count and not is_shared_alias:
                    raise ProviderStorageError(
                        "Cannot register empty provider instance with existing business data"
                    )
                if count and is_shared_alias and (self.provider_type, namespace) not in verified_shared:
                    raise ProviderStorageError(
                        "Cannot register empty provider instance with unverified shared catalog data"
                    )
        metadata = MetaData()
        import_ledger = Table(
            "atlasclaw_provider_migration_ledger", metadata,
            Column("provider_type", String(64)), Column("instance_namespace", String(128)),
        )
        dialect_name = str(getattr(connection.dialect, "name", ""))
        db_config = getattr(self.manager, "_config", None)
        target_schema = getattr(db_config, "schema_name", None) if dialect_name == "postgresql" else None
        exists = await connection.run_sync(
            lambda sync_connection: __import__("sqlalchemy").inspect(sync_connection).has_table(
                import_ledger.name, schema=target_schema
            )
        )
        if exists:
            count = int((await connection.execute(select(func.count()).select_from(import_ledger).where(
                import_ledger.c.provider_type == self.provider_type,
                import_ledger.c.instance_namespace.in_(sorted(namespaces)),
            ))).scalar_one())
            if count:
                raise ProviderStorageError(
                    "Cannot register empty provider instance with legacy migration provenance"
                )
            for namespace in shared_namespaces:
                shared_count = int((await connection.execute(select(func.count()).select_from(import_ledger).where(
                    import_ledger.c.provider_type == self.provider_type,
                    import_ledger.c.instance_namespace == namespace,
                ))).scalar_one())
                if shared_count and (self.provider_type, namespace) not in verified_shared:
                    raise ProviderStorageError(
                        "Cannot register empty provider instance with unverified shared migration provenance"
                    )

    async def _apply_additive_upgrades(
        self,
        connection: Any,
        ledger: Table,
        current: Mapping[str, Any],
        *,
        target_schema: Optional[str] = None,
    ) -> None:
        """Apply declared, typed add_column/create_index steps; never run provider SQL."""
        dialect_name = str(getattr(connection.dialect, "name", ""))
        ident_limit = _identifier_limit(dialect_name)
        version = int(current["schema_version"])
        steps = {int(item.get("from_version", -1)): item for item in self.schema.migrations
                 if isinstance(item, Mapping) and item.get("to_version") == int(item.get("from_version", -1)) + 1}
        chain = []
        while version < self.schema.schema_version:
            step = steps.get(version)
            if step is None:
                raise ProviderStorageError("Provider schema drift has no complete additive upgrade path")
            chain.append(step)
            version += 1
        await connection.execute(update(ledger).where(
            ledger.c.provider_type == self.provider_type, ledger.c.instance_namespace == "_schema"
        ).values(status="upgrading"))
        try:
            for step in chain:
                operations = step.get("operations", ())
                if not isinstance(operations, Sequence):
                    raise ProviderSchemaError("Migration operations must be an ordered list")
                for operation in operations:
                    if not isinstance(operation, Mapping):
                        raise ProviderSchemaError("Invalid migration operation")
                    resource = str(operation.get("resource") or "")
                    _, table = self._resource(resource)
                    op = operation.get("op")
                    if op == "create_table":
                        await connection.run_sync(lambda conn, t=table: t.create(conn, checkfirst=True))
                    elif op == "add_column":
                        name = str(operation.get("column") or "")
                        column = table.c.get(name)
                        if column is None or column.primary_key or column.foreign_keys:
                            raise ProviderSchemaError("add_column must name a non-key model column")
                        if not column.nullable and column.server_default is None:
                            raise ProviderSchemaError("add_column on existing rows requires nullable or server_default")
                        present = await connection.run_sync(
                            lambda conn, t=table: {
                                c["name"]
                                for c in __import__("sqlalchemy").inspect(conn).get_columns(
                                    t.name, schema=target_schema
                                )
                            }
                        )
                        if name not in present:
                            preparer = connection.dialect.identifier_preparer
                            ddl = CreateColumn(column).compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True})
                            await connection.exec_driver_sql(f"ALTER TABLE {preparer.quote(table.name)} ADD COLUMN {ddl}")
                    elif op == "create_index":
                        columns = tuple(str(value) for value in operation.get("columns", ()))
                        if not columns or set(columns) - set(table.c.keys()):
                            raise ProviderSchemaError("create_index must name model columns")
                        unique = bool(operation.get("unique", False))
                        index_name = _bounded_identifier(
                            f"ac_{hashlib.sha256(self.provider_type.encode()).hexdigest()[:10]}_{operation.get('name') or 'idx'}",
                            max_length=ident_limit,
                        )
                        index = Index(index_name, *(table.c[column] for column in columns), table.c.instance_namespace, unique=unique)
                        await connection.run_sync(lambda conn, idx=index: idx.create(conn, checkfirst=True))
                    elif op == "widen_text_column":
                        name = str(operation.get("column") or "")
                        column = table.c.get(name)
                        if column is None or column.primary_key or column.foreign_keys:
                            raise ProviderSchemaError("widen_text_column must name a non-key model column")
                        if not isinstance(column.type, Text):
                            raise ProviderSchemaError("widen_text_column only supports Text model columns")
                        if dialect_name in {"mysql", "mariadb"}:
                            present = await connection.run_sync(
                                lambda conn, t=table: {
                                    c["name"] for c in __import__("sqlalchemy").inspect(conn).get_columns(t.name)
                                }
                            )
                            if name in present:
                                preparer = connection.dialect.identifier_preparer
                                ddl = CreateColumn(column).compile(
                                    dialect=connection.dialect,
                                    compile_kwargs={"literal_binds": True},
                                )
                                await connection.exec_driver_sql(
                                    f"ALTER TABLE {preparer.quote(table.name)} MODIFY COLUMN {ddl}"
                                )
                    else:
                        raise ProviderSchemaError("Unsupported provider migration operation")
            await connection.execute(update(ledger).where(
                ledger.c.provider_type == self.provider_type, ledger.c.instance_namespace == "_schema"
            ).values(schema_version=self.schema.schema_version, fingerprint=self.schema.fingerprint, status="ready"))
            await connection.execute(update(ledger).where(
                ledger.c.provider_type == self.provider_type,
                ledger.c.instance_namespace != "_schema",
            ).values(schema_version=self.schema.schema_version, fingerprint=self.schema.fingerprint))
        except Exception:
            await connection.execute(update(ledger).where(
                ledger.c.provider_type == self.provider_type, ledger.c.instance_namespace == "_schema"
            ).values(status="failed"))
            raise

    def _require_operation(self, policy: ResourcePolicy, operation: str) -> None:
        required = str(policy.operations.get(operation) or "").strip()
        if required == "@provider_user" and self.user_id and not self.service:
            return
        manager_operation = str(policy.manager_operation or (policy.shared_acl or {}).get("manager_operation") or "").strip()
        manager_operations = set(policy.manager_operations) | ({manager_operation} if manager_operation else set())
        if not required or (required not in self.allowed_operations and not manager_operations.intersection(self.allowed_operations) and not self.is_admin):
            raise PermissionError("Provider operation is not authorized")

    @property
    def _session(self):
        return self._session_var.get()

    def _session_or_fail(self):
        if self._session_var.get() is None:
            raise ProviderStorageError("Operation must run inside a transaction or managed session")
        return self._session_var.get()

    def _where(self, policy: ResourcePolicy, table: Table, filters: Mapping[str, Any] | None = None,
               *, management_operation: str = ""):
        clauses = []
        for field, spec in (filters or {}).items():
            if not isinstance(spec, Mapping) or len(spec) != 1:
                raise ValueError("Invalid provider filter")
            operator, value = next(iter(spec.items()))
            if operator not in policy.filters:
                raise ValueError("Unsupported provider filter operator")
            if operator == "any_of":
                if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value or len(value) > 16:
                    raise ValueError("Invalid provider any_of filter")
                alternatives = []
                for item in value:
                    if not isinstance(item, Mapping) or len(item) != 1:
                        raise ValueError("Invalid provider any_of filter")
                    column_name, condition = next(iter(item.items()))
                    if column_name not in table.c or not isinstance(condition, Mapping) or len(condition) != 1:
                        raise ValueError("Invalid provider any_of filter")
                    child_operator, child_value = next(iter(condition.items()))
                    if child_operator not in {"eq", "contains"} or child_operator not in policy.filters:
                        raise ValueError("Invalid provider any_of filter")
                    column = table.c[column_name]
                    alternatives.append(column == child_value if child_operator == "eq" else column.contains(child_value))
                clauses.append(or_(*alternatives))
                continue
            if field in policy.association_filters:
                relation = policy.association_filters[field]
                related = self._tables.get(str(relation.get("resource") or ""))
                parent_field = str(relation.get("parent_field") or "")
                related_field = str(relation.get("related_field") or "")
                if related is None or parent_field not in related.c or "id" not in table.c:
                    raise ValueError("Invalid association filter")
                checks = [related.c[parent_field] == table.c.id]
                mode = str(relation.get("mode") or "in")
                if mode == "in" and operator == "in" and related_field in related.c:
                    values = list(value)
                    checks.append(related.c[related_field].in_(values))
                elif mode == "not_exists" and operator == "eq":
                    if related_field:
                        if related_field not in related.c:
                            raise ValueError("Invalid association filter")
                        checks.append(related.c[related_field] == value)
                else:
                    raise ValueError("Invalid association filter")
                if "instance_namespace" in related.c:
                    checks.append(related.c.instance_namespace == self.namespace_for(str(relation["resource"])))
                exists_clause = exists(select(1).select_from(related).where(and_(*checks)))
                clauses.append((~exists_clause if value is not False else exists_clause) if mode == "not_exists" else exists_clause)
                continue
            if field not in table.c:
                raise ValueError("Invalid provider filter")
            column = table.c[field]
            if operator == "eq": clauses.append(column == value)
            elif operator == "in": clauses.append(column.in_(list(value)))
            elif operator == "contains": clauses.append(column.contains(value))
            else: clauses.append(column.is_(None) if value else column.is_not(None))
        for field in (policy.tenant_field,):
            if field and field in table.c: clauses.append(table.c[field] == self.tenant_id)
        if "instance_namespace" in table.c:
            clauses.append(table.c.instance_namespace == self.namespace_for(policy.name))
        policy_manager_operation = str(policy.manager_operation or (policy.shared_acl or {}).get("manager_operation") or "").strip()
        read_manager_operations = set(policy.read_manager_operations) | ({policy_manager_operation} if policy_manager_operation else set())
        policy_manager_access = self.is_admin or bool(read_manager_operations.intersection(self.allowed_operations))
        declared_management = (management_operation in policy.management_operations
                               and policy.scope == "shared")
        if (policy.parent and not (
            (declared_management or policy_manager_access) and policy.scope == "shared"
            and "via_resource" in policy.parent
            and self.schema.resources[str(policy.parent.get("resource") or "")].scope == "shared"
        )):
            parent_name = str(policy.parent.get("resource") or "")
            parent_policy, parent_table = self._resource(parent_name)
            parent_management_operation = next((operation for operation in policy.management_operations
                                                if operation in parent_policy.management_operations
                                                and operation in self.allowed_operations), "")
            if "via_resource" in policy.parent:
                via_name = str(policy.parent.get("via_resource") or "")
                via_table = self._tables.get(via_name)
                child_field = str(policy.parent.get("via_child_field") or "")
                parent_field = str(policy.parent.get("via_parent_field") or "")
                if via_table is None or child_field not in via_table.c or parent_field not in via_table.c or "id" not in parent_table.c or "id" not in table.c:
                    raise ProviderStorageError("Invalid through-parent declaration")
                if parent_management_operation and parent_policy.scope == "shared":
                    parent_access = and_(
                        parent_table.c.id == via_table.c[parent_field],
                        *([parent_table.c.instance_namespace == self.namespace_for(parent_name)]
                          if "instance_namespace" in parent_table.c else []),
                        *([parent_table.c[parent_policy.tenant_field] == self.tenant_id]
                          if parent_policy.tenant_field and parent_policy.tenant_field in parent_table.c else []),
                    )
                else:
                    parent_access = self._where(
                        parent_policy, parent_table, {"id": {"eq": via_table.c[parent_field]}},
                        management_operation=parent_management_operation,
                    )
                via_checks = [via_table.c[child_field] == table.c.id]
                if "instance_namespace" in via_table.c:
                    via_checks.append(via_table.c.instance_namespace == self.namespace_for(via_name))
                clauses.append(exists(select(1).select_from(via_table).where(and_(*via_checks, exists(select(1).select_from(parent_table).where(parent_access))))))
            else:
                parent_field = str(policy.parent.get("field") or "")
                if parent_field not in table.c or "id" not in parent_table.c: raise ProviderStorageError("Invalid parent-resource declaration")
                if parent_management_operation and parent_policy.scope == "shared":
                    parent_access = and_(
                        parent_table.c.id == table.c[parent_field],
                        *([parent_table.c.instance_namespace == self.namespace_for(parent_name)]
                          if "instance_namespace" in parent_table.c else []),
                        *([parent_table.c[parent_policy.tenant_field] == self.tenant_id]
                          if parent_policy.tenant_field and parent_policy.tenant_field in parent_table.c else []),
                    )
                else:
                    parent_access = self._where(
                        parent_policy, parent_table, {"id": {"eq": table.c[parent_field]}},
                        management_operation=parent_management_operation,
                    )
                clauses.append(exists(select(1).select_from(parent_table).where(parent_access)))
        if policy.scope == "owner" and policy.owner_field and policy.owner_field in table.c:
            clauses.append(table.c[policy.owner_field] == self.user_id)
        # Shared parent resources are visible only through the declared Core-role
        # grant relation. Grant rows themselves are not filtered by this ACL.
        acl = policy.shared_acl or {}
        grant_resource = str(acl.get("grant_resource") or "").strip()
        parent_field = str(acl.get("parent_field") or "id").strip()
        grant_parent_field = str(acl.get("grant_parent_field") or "document_id").strip()
        role_field = str(acl.get("role_field") or "role_id").strip()
        manager_access = policy_manager_access
        if (policy.scope == "shared" and not manager_access and not declared_management
                and grant_resource and grant_resource in self._tables):
            grant_table = self._tables[grant_resource]
            if parent_field in table.c and grant_parent_field in grant_table.c and role_field in grant_table.c:
                acl_predicate = grant_table.c[grant_parent_field] == table.c[parent_field]
                if "instance_namespace" in grant_table.c:
                    acl_predicate = and_(acl_predicate, grant_table.c.instance_namespace == self.namespace_for(grant_resource))
                grant_policy = self.schema.resources[grant_resource]
                if grant_policy.tenant_field and grant_policy.tenant_field in grant_table.c:
                    acl_predicate = and_(acl_predicate, grant_table.c[grant_policy.tenant_field] == self.tenant_id)
                if self.role_ids:
                    acl_predicate = and_(acl_predicate, grant_table.c[role_field].in_((*self.role_ids, str(acl.get("all_roles_value") or "*"))))
                else:
                    acl_predicate = and_(acl_predicate, grant_table.c[role_field] == str(acl.get("all_roles_value") or "*"))
                clauses.append(exists(select(1).select_from(grant_table).where(acl_predicate)))
        return and_(*clauses) if clauses else None

    def _values(self, policy: ResourcePolicy, table: Table, values: Mapping[str, Any], *, create: bool) -> dict[str, Any]:
        forbidden = {policy.owner_field, policy.tenant_field, "scope", "namespace", "instance_namespace"} - {None}
        if not create:
            forbidden.update(column.name for column in table.primary_key.columns)
        if forbidden.intersection(values): raise ValueError("Protected provider scope fields cannot be written")
        result = dict(values)
        if set(result) - set(table.c.keys()):
            raise ValueError("Unknown provider fields")
        if policy.owner_field and policy.owner_field in table.c: result[policy.owner_field] = self.user_id
        if policy.tenant_field and policy.tenant_field in table.c: result[policy.tenant_field] = self.tenant_id
        if "instance_namespace" in table.c: result["instance_namespace"] = self.namespace_for(policy.name)
        return result

    @staticmethod
    def _key_filters(table: Table, key: Any) -> dict[str, dict[str, Any]]:
        expected = {column.name for column in table.primary_key.columns if column.name != "instance_namespace"}
        values = dict(key) if isinstance(key, Mapping) else ({"id": key} if "id" in expected else {})
        if set(values) != expected:
            raise ValueError("Key must provide every public primary-key field")
        return {field: {"eq": value} for field, value in values.items()}

    async def _validate_parent_write(self, policy: ResourcePolicy, values: Mapping[str, Any]) -> None:
        if not policy.parent or "field" not in policy.parent:
            return
        parent_field = str(policy.parent["field"])
        if parent_field not in values:
            return
        parent_name = str(policy.parent["resource"])
        parent_policy, parent_table = self._resource(parent_name)
        management_operation = next((operation for operation in policy.management_operations
                                     if operation in self.allowed_operations), "")
        if (management_operation and policy.scope == "shared" and parent_policy.scope == "shared"
                and management_operation in parent_policy.management_operations
                and "id" in parent_policy.management_fields):
            parent_where = and_(
                parent_table.c.id == values[parent_field],
                *([parent_table.c.instance_namespace == self.namespace_for(parent_name)]
                  if "instance_namespace" in parent_table.c else []),
                *([parent_table.c[parent_policy.tenant_field] == self.tenant_id]
                  if parent_policy.tenant_field and parent_policy.tenant_field in parent_table.c else []),
            )
        else:
            parent_where = self._where(parent_policy, parent_table, {"id": {"eq": values[parent_field]}})
        result = await self._session_or_fail().execute(
            select(parent_table.c.id).where(parent_where).limit(1)
        )
        if result.first() is None:
            raise PermissionError("Parent resource is not accessible")

    async def query(self, resource: str, filters: Mapping[str, Any] | None = None,
                    order_by: Sequence[tuple[str, str]] = (), page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.query(resource, filters, order_by, page, page_size)
        policy, table = self._resource(resource)
        self._require_operation(policy, "read")
        if page < 1 or page_size < 1 or page_size > 500: raise ValueError("Invalid pagination")
        session = self._session_or_fail(); predicate = self._where(policy, table, filters)
        query = select(table)
        if predicate is not None: query = query.where(predicate)
        for field, direction in order_by:
            if field not in policy.sortable or field not in table.c: raise ValueError("Invalid sort field")
            query = query.order_by(table.c[field].desc() if direction.lower() == "desc" else table.c[field].asc())
        count_query = select(func.count()).select_from(table)
        if predicate is not None: count_query = count_query.where(predicate)
        total = int((await session.execute(count_query)).scalar_one())
        query = query.offset((page - 1) * page_size).limit(page_size)
        result = await session.execute(query)
        rows = [dict(row) for row in result.mappings().all()]
        return {"items": rows, "total": total, "page": page, "page_size": page_size}

    def _require_management_operation(self, policy: ResourcePolicy, operation: str) -> None:
        """Require an exact operation declared for metadata-only management access."""
        if (not operation or operation not in policy.management_operations
                or (operation not in self.allowed_operations and not self.is_admin)):
            raise PermissionError("Provider management metadata operation is not authorized")

    async def management_query(self, resource: str, operation: str,
                               filters: Mapping[str, Any] | None = None,
                               order_by: Sequence[tuple[str, str]] = (), page: int = 1,
                               page_size: int = 20) -> dict[str, Any]:
        """Return only a declared metadata projection under an explicit management operation."""
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.management_query(resource, operation, filters, order_by, page, page_size)
        policy, table = self._resource(resource)
        self._require_management_operation(policy, operation)
        if page < 1 or page_size < 1 or page_size > 500:
            raise ValueError("Invalid pagination")
        allowed_filters = (set(policy.management_fields) | {"id"}
                           | set(policy.association_filters))
        if set(filters or {}) - allowed_filters:
            raise ValueError("Management metadata filter is not declared")
        predicate = self._where(policy, table, filters, management_operation=operation)
        statement = select(*(table.c[field] for field in policy.management_fields))
        count_statement = select(func.count()).select_from(table)
        if predicate is not None:
            statement = statement.where(predicate)
            count_statement = count_statement.where(predicate)
        for field, direction in order_by:
            if field not in policy.management_fields:
                raise ValueError("Management metadata sort field is not declared")
            statement = statement.order_by(table.c[field].desc() if direction.lower() == "desc"
                                           else table.c[field].asc())
        session = self._session_or_fail()
        total = int((await session.execute(count_statement)).scalar_one())
        result = await session.execute(statement.offset((page - 1) * page_size).limit(page_size))
        return {"items": [dict(row) for row in result.mappings().all()], "total": total,
                "page": page, "page_size": page_size}

    async def management_get(self, resource: str, key: Any, operation: str) -> Optional[dict[str, Any]]:
        """Return the declared metadata projection for one scoped row."""
        filters = self._key_filters(self._resource(resource)[1], key)
        result = await self.management_query(resource, operation, filters, page=1, page_size=1)
        return result["items"][0] if result["items"] else None

    async def management_delete(self, resource: str, key: Any, operation: str) -> bool:
        """Delete one scoped row under an exact declared management operation."""
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.management_delete(resource, key, operation)
        policy, table = self._resource(resource)
        self._require_management_operation(policy, operation)
        if operation not in policy.management_delete_operations:
            self._require_operation(policy, "delete")
        predicate = self._where(policy, table, self._key_filters(table, key),
                                management_operation=operation)
        result = await self._session_or_fail().execute(delete(table).where(predicate))
        return bool(result.rowcount)

    async def count(self, resource: str, filters: Mapping[str, Any] | None = None) -> int:
        self._require_operation(self._resource(resource)[0], "read")
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.count(resource, filters)
        policy, table = self._resource(resource)
        session = self._session_or_fail()
        predicate = self._where(policy, table, filters)
        statement = select(func.count()).select_from(table)
        if predicate is not None: statement = statement.where(predicate)
        return int((await session.execute(statement)).scalar_one())

    async def get(self, resource: str, key: Any) -> Optional[dict[str, Any]]:
        self._require_operation(self._resource(resource)[0], "read")
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.get(resource, key)
        filters = self._key_filters(self._resource(resource)[1], key)
        result = await self.query(resource, filters, page_size=1)
        return result["items"][0] if result["items"] else None

    async def create(self, resource: str, values: Mapping[str, Any]) -> dict[str, Any]:
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.create(resource, values)
        policy, table = self._resource(resource); session = self._session_or_fail()
        self._require_operation(policy, "create")
        payload = self._values(policy, table, values, create=True)
        await self._validate_parent_write(policy, payload)
        await session.execute(insert(table).values(**payload))
        key_values = {column.name: payload[column.name] for column in table.primary_key.columns
                      if column.name != "instance_namespace"}
        checks = [table.c[name] == value for name, value in key_values.items()]
        if policy.owner_field and policy.owner_field in table.c:
            checks.append(table.c[policy.owner_field] == self.user_id)
        if policy.tenant_field and policy.tenant_field in table.c:
            checks.append(table.c[policy.tenant_field] == self.tenant_id)
        if "instance_namespace" in table.c:
            checks.append(table.c.instance_namespace == self.namespace_for(policy.name))
        row = await session.execute(select(table).where(and_(*checks)))
        created = row.mappings().first()
        if created is None:
            raise KeyError(resource)
        return dict(created)

    async def create_if_absent(self, resource: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Insert a scoped row once, ignoring only a duplicate public primary key."""
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.create_if_absent(resource, values)
        policy, table = self._resource(resource)
        self._require_operation(policy, "create")
        self._require_operation(policy, "read")
        payload = self._values(policy, table, values, create=True)
        await self._validate_parent_write(policy, payload)
        session = self._session_or_fail()
        public_pk = [column.name for column in table.primary_key.columns
                     if column.name != "instance_namespace"]
        if not public_pk or any(name not in payload for name in public_pk):
            raise ValueError(f"create_if_absent requires the complete public primary key for {resource}")
        key = {name: payload[name] for name in public_pk}
        existing_predicate = self._where(
            policy, table, self._key_filters(table, key),
        )

        dialect = getattr(session.bind.dialect, "name", "")
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            physical_pk = [column.name for column in table.primary_key.columns]
            statement = sqlite_insert(table).values(**payload).on_conflict_do_nothing(
                index_elements=physical_pk
            )
            await session.execute(statement)
        elif dialect in {"mysql", "mariadb"}:
            try:
                async with session.begin_nested():
                    await session.execute(insert(table).values(**payload))
            except IntegrityError as exc:
                if not _is_mysql_primary_key_duplicate(exc):
                    raise
                existing = (await session.execute(
                    select(table).where(existing_predicate).with_for_update()
                )).mappings().first()
                if existing is None:
                    raise
                return dict(existing)
        elif dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            physical_pk = [column.name for column in table.primary_key.columns]
            await session.execute(pg_insert(table).values(**payload).on_conflict_do_nothing(
                index_elements=physical_pk
            ))
        else:
            await session.execute(insert(table).values(**payload))

        select_stmt = select(table).where(existing_predicate)
        if dialect == "postgresql":
            select_stmt = select_stmt.with_for_update()
        created = (await session.execute(select_stmt)).mappings().first()
        if created is None:
            raise KeyError(resource)
        return dict(created)

    async def create_or_get_by_unique_key(
        self, resource: str, values: Mapping[str, Any], unique_fields: Sequence[str],
    ) -> dict[str, Any]:
        """Atomically create or reuse a row matching one declared unique key."""
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.create_or_get_by_unique_key(resource, values, unique_fields)
        policy, table = self._resource(resource)
        self._require_operation(policy, "create")
        self._require_operation(policy, "read")
        payload = self._values(policy, table, values, create=True)
        await self._validate_parent_write(policy, payload)
        key_fields = tuple(unique_fields)
        if not key_fields or len(set(key_fields)) != len(key_fields):
            raise ValueError("unique_fields must name one complete declared unique key")
        if any(name not in table.c for name in key_fields):
            raise ValueError(f"Unknown unique field for {resource}")

        namespace = self.namespace_for(policy.name) if "instance_namespace" in table.c else None
        matches: list[tuple[tuple[str, ...], Optional[str], tuple[str, ...]]] = []
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                actual_cols = tuple(column.name for column in constraint.columns)
                names = actual_cols
                if "instance_namespace" in names and namespace is not None:
                    names = tuple(name for name in names if name != "instance_namespace")
                if set(names) == set(key_fields) and len(names) == len(key_fields):
                    matches.append((names, constraint.name, actual_cols))
        for index in table.indexes:
            if index.unique:
                actual_cols = tuple(column.name for column in index.columns)
                names = actual_cols
                if "instance_namespace" in names and namespace is not None:
                    names = tuple(name for name in names if name != "instance_namespace")
                if set(names) == set(key_fields) and len(names) == len(key_fields):
                    matches.append((names, index.name, actual_cols))
        if len(matches) != 1 or any(name not in payload for name in key_fields):
            raise ValueError(f"unique_fields must match one complete declared unique key for {resource}")
        if any(payload[name] is None for name in key_fields):
            raise ValueError("Unique key values cannot be null")
        physical_fields, constraint_name, actual_constraint_cols = matches[0]
        lookup = {name: {"eq": payload[name]} for name in physical_fields}
        predicate = self._where(policy, table, lookup)
        session = self._session_or_fail()
        dialect = getattr(session.bind.dialect, "name", "")
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            physical_key = list(physical_fields)
            if namespace is not None:
                physical_key.append("instance_namespace")
            await session.execute(sqlite_insert(table).values(**payload).on_conflict_do_nothing(
                index_elements=physical_key
            ))
        elif dialect in {"mysql", "mariadb"}:
            try:
                async with session.begin_nested():
                    await session.execute(insert(table).values(**payload))
            except IntegrityError as exc:
                if not constraint_name or not _is_mysql_named_unique_duplicate(exc, constraint_name):
                    raise
                existing = (await session.execute(
                    select(table).where(predicate).with_for_update()
                )).mappings().first()
                if existing is None:
                    raise
                return dict(existing)
        elif dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            await session.execute(pg_insert(table).values(**payload).on_conflict_do_nothing(
                index_elements=list(actual_constraint_cols)
            ))
        else:
            await session.execute(insert(table).values(**payload))
        select_stmt = select(table).where(predicate)
        if dialect == "postgresql":
            select_stmt = select_stmt.with_for_update()
        existing = (await session.execute(select_stmt)).mappings().first()
        if existing is None:
            raise KeyError(resource)
        return dict(existing)

    async def update(self, resource: str, key: Any, values: Mapping[str, Any]) -> dict[str, Any]:
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.update(resource, key, values)
        policy, table = self._resource(resource); session = self._session_or_fail()
        self._require_operation(policy, "update")
        current = await self.get(resource, key)
        if current is None: raise KeyError(resource)
        payload = self._values(policy, table, values, create=False)
        await self._validate_parent_write(policy, payload)
        predicate = self._where(policy, table, self._key_filters(table, key))
        await session.execute(update(table).where(predicate).values(**payload))
        refreshed = await self.get(resource, key)
        if refreshed is None: raise KeyError(resource)
        return refreshed

    async def delete(self, resource: str, key: Any) -> bool:
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.delete(resource, key)
        policy, table = self._resource(resource); session = self._session_or_fail()
        self._require_operation(policy, "delete")
        predicate = self._where(policy, table, self._key_filters(table, key))
        result = await session.execute(delete(table).where(predicate)); return bool(result.rowcount)

    async def compare_and_update(self, resource: str, key: Any, expected: Mapping[str, Any], values: Mapping[str, Any]) -> bool:
        """Atomically update a scoped row only while expected values still match."""
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.compare_and_update(resource, key, expected, values)
        policy, table = self._resource(resource)
        self._require_operation(policy, "update")
        if not expected or set(expected) - set(table.c.keys()):
            raise ValueError("Invalid compare-and-update expected fields")
        predicate = self._where(policy, table, self._key_filters(table, key))
        checks = [table.c[field].is_(None) if value is None else table.c[field] == value for field, value in expected.items()]
        payload = self._values(policy, table, values, create=False)
        await self._validate_parent_write(policy, payload)
        result = await self._session_or_fail().execute(
            update(table).where(and_(predicate, *checks)).values(**payload)
        )
        return bool(result.rowcount)

    async def has_shared_role_access(self, resource: str, key: Any) -> bool:
        """Check a declared shared ACL without returning grant rows or parent data."""
        policy = self.schema.resources.get(resource)
        if policy is None or not policy.shared_acl:
            raise ProviderStorageError("Resource has no declared shared ACL")
        acl = policy.shared_acl
        manager_operation = str(acl.get("manager_operation") or "")
        if self.is_admin or manager_operation in self.allowed_operations:
            return True
        grant_name = str(acl["grant_resource"])
        grant_policy, grant_table = self._resource(grant_name)
        resource_table = self._resource(resource)[1]
        filters = self._key_filters(resource_table, key)
        resource_key = {name: value["eq"] for name, value in filters.items()}
        grant_parent_field = str(acl.get("grant_parent_field") or "document_id")
        parent_column = str(acl.get("parent_field") or "id")
        if len(resource_key) != 1 or parent_column not in resource_table.c:
            raise ValueError("Shared ACL check requires one public parent key")
        parent_id = resource_key.get(parent_column)
        role_column = grant_table.c[str(acl.get("role_field") or "role_id")]
        roles = tuple(self.role_ids) + (str(acl.get("all_roles_value") or "*"),)
        checks = [grant_table.c[grant_parent_field] == parent_id, role_column.in_(roles)]
        if "instance_namespace" in grant_table.c:
            checks.append(grant_table.c.instance_namespace == self.namespace_for(grant_name))
        if grant_policy.tenant_field and grant_policy.tenant_field in grant_table.c:
            checks.append(grant_table.c[grant_policy.tenant_field] == self.tenant_id)
        if self._session_var.get() is None:
            async with self.transaction() as tx:
                return await tx.has_shared_role_access(resource, key)
        result = await self._session_or_fail().execute(
            select(func.count()).select_from(grant_table).where(and_(*checks))
        )
        return bool(result.scalar_one())

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["ProviderDatabase"]:
        if self._session_var.get() is not None: yield self; return
        factory = getattr(self.manager, "_session_factory", None)
        if factory is None: raise ProviderStorageError("Database is not initialized")
        tx = object.__new__(ProviderDatabase)
        tx.__dict__ = self.__dict__.copy()
        tx._session_var = contextvars.ContextVar(f"provider_db_session_{id(tx)}", default=None)
        async with factory() as session:
            token = tx._session_var.set(session)
            try:
                yield tx
                await session.commit()
            except BaseException as exc:
                await session.rollback()
                dialect = getattr(getattr(self.manager, "engine", None), "dialect", None)
                dialect_name = str(getattr(dialect, "name", ""))
                if _is_provider_storage_conflict(exc, dialect_name):
                    raise ProviderStorageConflict(
                        "Provider database write conflicted with concurrent changes"
                    ) from exc
                raise
            finally: tx._session_var.reset(token)


def _safe_namespace(value: str) -> str:
    raw = str(value or "default").strip()
    normalized = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")[:32] or "default"
    return f"{normalized}_{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def _instance_state_key(instance: str) -> str:
    """Return a stable state-ledger key that cannot collide with the physical schema row."""
    return "inst_" + hashlib.sha256(str(instance).encode("utf-8")).hexdigest()[:32]


def _identifier_limit(dialect_name: str) -> int:
    """Return max SQL identifier length: 63 for PostgreSQL, 64 for MySQL/SQLite."""
    return 63 if str(dialect_name or "").lower() == "postgresql" else 64


def _bounded_identifier(value: str, *, max_length: int = 64) -> str:
    """Create a deterministic SQL identifier within the dialect length cap."""
    raw = str(value)
    if len(raw) <= max_length:
        return raw
    prefix_len = max_length - 9
    return f"{raw[:prefix_len]}_{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


# Stable public spelling for providers that prefer the abbreviated contract name.
ProviderDB = ProviderDatabase

def verify_http_capability(token: str, *, user_id: str, provider_type: str,
                           instance: str, resource: str, action: str) -> bool:
    """Verify an internal provider-storage capability against the current actor."""
    try:
        body, signature = str(token).split(".", 1)
        expected = hmac.new(_http_capability_key(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return False
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return (payload.get("purpose") == "provider-storage" and payload.get("user") == user_id
                and payload.get("provider") == provider_type and payload.get("instance") == instance
                and payload.get("resource") == resource and action in payload.get("actions", ())
                and int(payload.get("exp", 0)) >= int(time.time()))
    except (ValueError, TypeError, json.JSONDecodeError):
        return False
