# -*- coding: utf-8 -*-
"""Core-owned importer for provider legacy SQLite stores.

The importer intentionally knows nothing about audit-report business rules. A provider
supplies :class:`LegacyMapping` declarations and the core owns source consistency,
identity checks, namespacing, and fail-closed behavior.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import sqlite3
import sys
from datetime import date, datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import Column, Integer, MetaData, String, Table, and_, delete, exists, func, insert, inspect, select, text, update

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


class MigrationBlocked(RuntimeError):
    """Raised when migration cannot safely preserve identity or relationships."""

    def __init__(self, message: str, *, diagnostics: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.diagnostics = tuple(diagnostics)


class DestinationConflict(RuntimeError):
    """Raised when a destination row differs from an already imported row."""


def _validate_manifest_instance(manifest: Mapping[str, Any], namespace: str) -> None:
    """Require one explicit manifest instance and reject per-source reassignment."""
    if not isinstance(manifest, Mapping):
        raise MigrationBlocked("source manifest must be an object")
    raw_instance = manifest.get("instance")
    if not isinstance(raw_instance, str):
        raise MigrationBlocked("source manifest must declare exactly one instance")
    manifest_instance = raw_instance.strip()
    if not manifest_instance:
        raise MigrationBlocked("source manifest must declare exactly one instance")
    if manifest_instance != namespace:
        raise MigrationBlocked("source manifest instance does not match --namespace")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise MigrationBlocked("source manifest must contain a non-empty files list")
    for item in files:
        if not isinstance(item, Mapping):
            raise MigrationBlocked("source manifest file entries must be objects")
        if "instance" not in item:
            continue
        raw_source_instance = item.get("instance")
        source_instance = raw_source_instance.strip() if isinstance(raw_source_instance, str) else ""
        if not source_instance or source_instance != manifest_instance:
            raise MigrationBlocked("source manifest contains a source for a different instance")


@dataclass(frozen=True)
class LegacyMapping:
    """Provider-declared mapping from one legacy table to one logical resource."""

    resource: str
    table: str
    target: str
    key: tuple[str, ...] = ("id",)
    target_key_fields: tuple[str, ...] = ()
    identity_fields: tuple[str, ...] = ()
    history_policy: Mapping[str, Any] = field(default_factory=dict)
    column_map: Mapping[str, str] = field(default_factory=dict)
    payload_fields: Mapping[str, str] = field(default_factory=dict)
    ignore_columns: tuple[str, ...] = ()
    defaults: Mapping[str, Any] = field(default_factory=dict)
    optional: bool = True


@dataclass(frozen=True)
class SQLiteLegacySource:
    """A source store identified independently of its filesystem path."""

    source_id: str
    path: Path
    namespace: str

    def snapshot(self, destination: Path) -> Path:
        """Create a consistent SQLite backup without writing to the legacy source."""

        destination.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                target.commit()
        return destination


@dataclass
class IdentityDirectory:
    """Stable core identities available to the offline migration context."""

    users: set[str] = field(default_factory=set)
    roles: set[str] = field(default_factory=set)
    user_aliases: Mapping[str, str] = field(default_factory=dict)
    role_aliases: Mapping[str, str] = field(default_factory=dict)
    ambiguous_user_aliases: set[str] = field(default_factory=set)
    ambiguous_role_aliases: set[str] = field(default_factory=set)
    all_role_markers: set[str] = field(default_factory=lambda: {"*", "all", "__all__"})
    all_roles_value: str = "*"


@dataclass
class MigrationReport:
    imported: int = 0
    skipped: int = 0
    blocked: list[str] = field(default_factory=list)
    hashes: dict[str, str] = field(default_factory=dict)


class AtomicCoreDestination:
    """Offline importer destination; data and progress ledger share one DB transaction."""

    def __init__(self, manager: Any, provider_database: Any, provider_type: str,
                 instance: str) -> None:
        self.manager = manager
        self.database = provider_database
        self.provider_type = provider_type
        self.instance = instance
        self.ledger = Table(
            "atlasclaw_provider_migration_ledger", MetaData(),
            Column("provider_type", String(64), primary_key=True),
            Column("instance_namespace", String(128), primary_key=True),
            Column("source_fingerprint", String(64), primary_key=True),
            Column("source_id", String(255), nullable=False),
            Column("resource", String(64), nullable=False),
            Column("source_key", String(512), nullable=False),
            Column("target_key", String(512), nullable=False),
            Column("content_hash", String(64), nullable=False),
        )
        self.namespace = self.database.namespace_for(next(iter(self.database._tables)))

    async def initialize(self) -> None:
        async with self.manager.engine.begin() as connection:
            await connection.run_sync(self.ledger.create, checkfirst=True)

    def normalize_values(self, resource: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Apply provider-declared SQL types before hashing and persistence."""
        table = self.database._tables[resource]
        normalized: dict[str, Any] = {}
        for name, value in values.items():
            if name not in table.c or value is None:
                normalized[name] = value
                continue
            try:
                python_type = table.c[name].type.python_type
                if python_type is bool:
                    normalized[name] = bool(value)
                elif python_type in (str, int, float):
                    normalized[name] = python_type(value)
                else:
                    normalized[name] = value
            except (NotImplementedError, TypeError, ValueError):
                normalized[name] = value
        return normalized

    async def import_row(self, mapping: LegacyMapping, key: str, values: Mapping[str, Any],
                         source_id: str, source_key: str, digest: str,
                         source_target_key: str | None = None,
                         legacy_values: Mapping[str, Any] | None = None,
                         legacy_digest: str | None = None) -> bool:
        table = self.database._tables[mapping.resource]
        namespace = self.database.namespace_for(mapping.resource)
        payload = dict(values)
        payload["instance_namespace"] = namespace
        pk = [column.name for column in table.primary_key.columns if column.name != "instance_namespace"]
        target_values = {name: payload[name] for name in pk if name in payload}
        if len(target_values) != len(pk):
            raise MigrationBlocked(f"mapping does not provide target key columns for {mapping.resource}")
        source_fingerprint = hashlib.sha256(
            f"{source_id}\0{mapping.resource}\0{source_key}".encode("utf-8")
        ).hexdigest()
        async with self.manager.engine.begin() as connection:
            existing = (await connection.execute(select(self.ledger).where(
                self.ledger.c.provider_type == self.provider_type,
                self.ledger.c.instance_namespace == namespace,
                self.ledger.c.source_fingerprint == source_fingerprint,
            ))).mappings().first()
            if existing:
                if (existing["content_hash"] != digest and legacy_values is not None
                        and existing["content_hash"] == legacy_digest
                        and existing["target_key"] == source_target_key):
                    legacy_payload = dict(legacy_values)
                    legacy_payload["instance_namespace"] = namespace
                    legacy_keys = {name: legacy_payload[name] for name in pk if name in legacy_payload}
                    legacy_found = (await connection.execute(select(table).where(
                        *(table.c[name] == value for name, value in legacy_keys.items()),
                        table.c.instance_namespace == namespace,
                    ))).mappings().first()
                    canonical_found = (await connection.execute(select(table).where(
                        *(table.c[name] == value for name, value in target_values.items()),
                        table.c.instance_namespace == namespace,
                    ))).mappings().first()
                    if (legacy_found is None
                            or canonical_hash(dict(legacy_found)) != canonical_hash(legacy_payload)):
                        raise DestinationConflict(
                            f"legacy all-role grant changed or collides for {mapping.resource}:{source_key}"
                        )
                    if canonical_found is None:
                        await connection.execute(update(table).where(
                            *(table.c[name] == value for name, value in legacy_keys.items()),
                            table.c.instance_namespace == namespace,
                        ).values(**payload))
                    else:
                        provenance_rows = (await connection.execute(select(
                            self.ledger.c.source_id, self.ledger.c.resource, self.ledger.c.source_key,
                            self.ledger.c.source_fingerprint,
                        ).where(
                            self.ledger.c.provider_type == self.provider_type,
                            self.ledger.c.instance_namespace == namespace,
                            self.ledger.c.resource == mapping.resource,
                            self.ledger.c.target_key == key,
                            self.ledger.c.content_hash == digest,
                        ))).mappings().all()
                        proven_canonical = any(
                            str(item["source_fingerprint"]) == hashlib.sha256(
                                f"{item['source_id']}\0{item['resource']}\0{item['source_key']}".encode("utf-8")
                            ).hexdigest()
                            for item in provenance_rows
                        )
                        canonical_without_namespace = dict(canonical_found)
                        canonical_without_namespace.pop("instance_namespace", None)
                        if (not proven_canonical
                                or canonical_hash(canonical_without_namespace) != digest):
                            raise DestinationConflict(
                                f"canonical all-role grant lacks unchanged provenance for {mapping.resource}:{source_key}"
                            )
                        await connection.execute(delete(table).where(
                            *(table.c[name] == value for name, value in legacy_keys.items()),
                            table.c.instance_namespace == namespace,
                        ))
                    await connection.execute(update(self.ledger).where(
                        self.ledger.c.provider_type == self.provider_type,
                        self.ledger.c.instance_namespace == namespace,
                        self.ledger.c.source_fingerprint == source_fingerprint,
                    ).values(target_key=key, content_hash=digest))
                    return False
                if existing["content_hash"] != digest:
                    raise DestinationConflict(f"source record changed after import: {source_id}:{mapping.resource}:{source_key}")
                found = (await connection.execute(select(table).where(
                    *(table.c[name] == value for name, value in target_values.items()),
                    table.c.instance_namespace == namespace,
                ))).mappings().first()
                if found is None or canonical_hash(dict(found)) != canonical_hash(payload):
                    raise DestinationConflict(f"destination edit for {mapping.resource}:{key}")
                if existing["target_key"] != key:
                    # Repair only the known historical bug: identity normalization changed
                    # the target PK, but the old ledger stored the source spelling. The
                    # source hash and complete destination content must still match.
                    if existing["target_key"] != source_target_key:
                        raise DestinationConflict(
                            f"ledger target key changed for {mapping.resource}:{source_key}"
                        )
                    await connection.execute(update(self.ledger).where(
                        self.ledger.c.provider_type == self.provider_type,
                        self.ledger.c.instance_namespace == namespace,
                        self.ledger.c.source_fingerprint == source_fingerprint,
                    ).values(target_key=key))
                return False
            found = (await connection.execute(select(table).where(
                *(table.c[name] == value for name, value in target_values.items()),
                table.c.instance_namespace == namespace,
            ))).mappings().first()
            if found is not None:
                if canonical_hash(dict(found)) != canonical_hash(payload):
                    raise DestinationConflict(f"destination collision for {mapping.resource}:{key}")
            else:
                await connection.execute(insert(table).values(**payload))
            await connection.execute(insert(self.ledger).values(
                provider_type=self.provider_type, instance_namespace=namespace,
                source_fingerprint=source_fingerprint,
                source_id=source_id, resource=mapping.resource, source_key=source_key,
                target_key=key, content_hash=digest,
            ))
        return True

    async def all(self, resource: str) -> Sequence[Mapping[str, Any]]:
        table = self.database._tables[resource]
        namespace = self.database.namespace_for(resource)
        async with self.manager.engine.connect() as connection:
            exists = await connection.run_sync(lambda sync_connection: inspect(sync_connection).has_table(table.name))
            if not exists:
                return []
            rows = (await connection.execute(select(table).where(
                table.c.instance_namespace == namespace
            ))).mappings().all()
            return [dict(row) for row in rows]

    async def verify_record(self, resource: str, source_id: str, source_key: str,
                            target_key: str, digest: str) -> bool:
        source_fingerprint = hashlib.sha256(
            f"{source_id}\0{resource}\0{source_key}".encode("utf-8")
        ).hexdigest()
        namespace = self.database.namespace_for(resource)
        async with self.manager.engine.connect() as connection:
            exists = await connection.run_sync(lambda sync_connection: inspect(sync_connection).has_table(self.ledger.name))
            if not exists:
                return False
            record = (await connection.execute(select(self.ledger).where(
                self.ledger.c.provider_type == self.provider_type,
                self.ledger.c.instance_namespace == namespace,
                self.ledger.c.source_fingerprint == source_fingerprint,
            ))).mappings().first()
        return bool(record and record["target_key"] == target_key and record["content_hash"] == digest)

    async def verify_relationships(self) -> dict[str, int]:
        """Find orphaned rows for every provider-declared physical foreign key."""
        missing: dict[str, int] = {}
        for resource, table in self.database._tables.items():
            for constraint in table.foreign_key_constraints:
                elements = list(constraint.elements)
                if not elements:
                    continue
                target = elements[0].column.table
                pairs = [(element.parent.name, element.column.name) for element in elements]
                clauses = [table.c[left] == target.c[right] for left, right in pairs]
                if "instance_namespace" in table.c and "instance_namespace" in target.c:
                    clauses.append(table.c.instance_namespace == target.c.instance_namespace)
                correlated = exists(select(1).select_from(target).where(and_(*clauses)))
                non_null = [table.c[left].is_not(None) for left, _ in pairs if left != "instance_namespace"]
                query = select(func.count()).select_from(table).where(
                    table.c.instance_namespace == self.database.namespace_for(resource),
                    *non_null,
                    ~correlated,
                )
                async with self.manager.engine.connect() as connection:
                    count = int((await connection.execute(query)).scalar_one())
                if count:
                    missing[f"{resource}.{constraint.name or 'foreign_key'}"] = count
        return missing

    async def activate_schema(self) -> None:
        """Activate only this runtime instance after complete verification."""
        from app.atlasclaw.core.provider_storage import _instance_state_key

        async with self.manager.engine.begin() as connection:
            result = await connection.execute(text(
                "UPDATE atlasclaw_provider_schema_state SET status='ready' "
                "WHERE provider_type=:provider_type AND instance_namespace=:instance_key "
                "AND status='migration_required'"
            ), {"provider_type": self.provider_type,
                "instance_key": _instance_state_key(self.database.instance)})
            if result.rowcount != 1:
                status = (await connection.execute(text(
                    "SELECT status FROM atlasclaw_provider_schema_state "
                    "WHERE provider_type=:provider_type AND instance_namespace=:instance_key"
                ), {"provider_type": self.provider_type,
                    "instance_key": _instance_state_key(self.database.instance)})).scalar_one_or_none()
                if status != "ready":
                    raise MigrationBlocked("provider instance was not migration_required; refusing activation")


def canonical_hash(value: Mapping[str, Any]) -> str:
    """Hash canonical JSON, including fields unknown to the importer."""

    def normalize(item: Any) -> Any:
        if isinstance(item, (datetime, date)):
            return item.isoformat()
        if isinstance(item, Mapping):
            return {str(key): normalize(val) for key, val in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalize(val) for val in item]
        return item
    payload = json.dumps(normalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LegacyProviderImporter:
    """Import provider-declared resources from SQLite into core tables."""

    def __init__(
        self,
        source: SQLiteLegacySource,
        mappings: Iterable[LegacyMapping],
        destination: AtomicCoreDestination | None,
        identities: IdentityDirectory,
        *,
        ignored_tables: Mapping[str, str] | None = None,
    ) -> None:
        self.source = source
        self.mappings = tuple(mappings)
        self.destination = destination
        self.identities = identities
        self.ignored_tables = dict(ignored_tables or {})
        if not source.namespace or "/" in source.namespace or "\\" in source.namespace:
            raise ValueError("source namespace must be non-empty and path-independent")
        if not self.mappings or len({item.resource for item in self.mappings}) != len(self.mappings):
            raise ValueError("mappings must declare each resource exactly once")
        for mapping in self.mappings:
            if mapping.history_policy.get("kind") not in {
                None, "tombstone", "parent_tombstone", "immutable_history",
            }:
                raise MigrationBlocked(f"unsupported history policy for {mapping.resource}")

    def _connect(self) -> sqlite3.Connection:
        path = self.source.path.resolve()
        if not path.is_file():
            raise MigrationBlocked(f"legacy source does not exist: {path}")
        return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)

    def _rows(self, mapping: LegacyMapping) -> list[dict[str, Any]]:
        if not mapping.table.replace("_", "").isalnum():
            raise MigrationBlocked(f"unsafe legacy table name: {mapping.table}")
        with closing(self._connect()) as connection:
            tables = {str(item[0]) for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if mapping.table not in tables:
                if mapping.optional:
                    return []
                raise MigrationBlocked(f"legacy table is missing: {mapping.table}")
            cursor = connection.execute(f'SELECT * FROM "{mapping.table}"')
            names = [item[0] for item in cursor.description or ()]
            undeclared = (set(names) - set(mapping.column_map) - set(mapping.payload_fields) - set(mapping.ignore_columns)
                          if mapping.column_map else set())
            if undeclared:
                raise MigrationBlocked(
                    f"legacy columns have no declared mapping for {mapping.resource}: {sorted(undeclared)}"
                )
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def _target_key(self, mapping: LegacyMapping, row: Mapping[str, Any]) -> str:
        values = [str(row.get(column, "")) for column in (mapping.target_key_fields or mapping.key)]
        # Public IDs remain stable; a destination collision is fatal.
        return values[0] if len(values) == 1 else "|".join(values)

    def _normalized_target_key(self, mapping: LegacyMapping,
                               values: Mapping[str, Any]) -> str:
        fields = tuple(mapping.column_map.get(field, field)
                       for field in (mapping.target_key_fields or mapping.key))
        key_values = [str(values.get(field, "")) for field in fields]
        return key_values[0] if len(key_values) == 1 else "|".join(key_values)

    def _validate_identity(self, mapping: LegacyMapping, row: Mapping[str, Any]) -> None:
        declared = set(mapping.identity_fields)
        declared.update(
            name
            for name in row
            if name.lower().endswith(("user_id", "owner_id", "created_by", "updated_by", "role_id",
                                      "uploaded_by", "granted_by", "actor_id"))
        )
        inert = self._is_inert_history(mapping, row)
        for field_name in declared:
            value = row.get(field_name)
            if value is None:
                continue
            text = str(value)
            if field_name.lower().endswith(("role_id", "role_ids")):
                if text in self.identities.ambiguous_role_aliases and not inert:
                    raise MigrationBlocked(f"ambiguous role identity {text!r} in {mapping.resource}")
                if (text not in self.identities.roles and text not in self.identities.role_aliases
                        and text not in self.identities.all_role_markers and not inert):
                    raise MigrationBlocked(f"unknown role identity {text!r} in {mapping.resource}")
            elif text in self.identities.ambiguous_user_aliases and not inert:
                raise MigrationBlocked(f"ambiguous user identity {text!r} in {mapping.resource}")
            elif text not in self.identities.users and text not in self.identities.user_aliases and not inert:
                    raise MigrationBlocked(f"unknown user identity {text!r} in {mapping.resource}")

    def _is_inert_history(self, mapping: LegacyMapping, row: Mapping[str, Any]) -> bool:
        """Recognize only approved tombstone and immutable audit-history references."""
        policy = mapping.history_policy
        kind = policy.get("kind")
        if kind == "immutable_history":
            return True
        if kind == "tombstone":
            field_name = str(policy.get("field", ""))
            return bool(field_name and row.get(field_name) is not None)
        if kind == "parent_tombstone":
            parent_resource = str(policy.get("parent_resource", ""))
            parent_mapping = next((item for item in self.mappings if item.resource == parent_resource), None)
            parent_field = str(policy.get("parent_field", ""))
            parent_key = str(policy.get("parent_key", ""))
            tombstone_field = str(policy.get("tombstone_field", ""))
            if parent_mapping is None or not all((parent_field, parent_key, tombstone_field)):
                raise MigrationBlocked(f"incomplete parent tombstone policy for {mapping.resource}")
            return any(
                str(parent.get(parent_key)) == str(row.get(parent_field))
                and parent.get(tombstone_field) is not None
                for parent in self._rows(parent_mapping)
            )
        return False

    def _normalize_identities(self, mapping: LegacyMapping, row: Mapping[str, Any]) -> dict[str, Any]:
        values = dict(row)
        declared = set(mapping.identity_fields)
        declared.update(name for name in row if name.lower().endswith(
            ("user_id", "owner_id", "created_by", "updated_by", "role_id", "uploaded_by", "granted_by", "actor_id")
        ))
        for field_name, value in tuple(values.items()):
            if value is None or field_name not in declared:
                continue
            text = str(value)
            lowered = field_name.lower()
            if lowered.endswith(("role_id", "role_ids")):
                if text in self.identities.all_role_markers:
                    if text in self.identities.roles or text in self.identities.role_aliases:
                        raise MigrationBlocked(f"ambiguous all-role marker {text!r} in {mapping.resource}")
                    values[field_name] = self.identities.all_roles_value
                else:
                    values[field_name] = self.identities.role_aliases.get(text, text)
            elif lowered.endswith(("user_id", "owner_id", "created_by", "updated_by")):
                values[field_name] = self.identities.user_aliases.get(text, text)
            elif field_name in declared:
                values[field_name] = self.identities.user_aliases.get(text, text)
        return values

    def _values(self, mapping: LegacyMapping, row: Mapping[str, Any], key: str) -> dict[str, Any]:
        values = self._normalize_identities(mapping, row)
        if mapping.column_map:
            values = {mapping.column_map.get(name, name): value for name, value in values.items()
                      if name in mapping.column_map}
        if mapping.payload_fields:
            payload = values.get("payload", {})
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (TypeError, ValueError):
                    raise MigrationBlocked(f"invalid source payload for {mapping.resource}")
            if not isinstance(payload, dict):
                raise MigrationBlocked(f"source payload for {mapping.resource} must be an object")
            payload = dict(payload)
            for source_field, payload_field in mapping.payload_fields.items():
                if not payload_field or not isinstance(payload_field, str):
                    raise MigrationBlocked(f"invalid payload field mapping for {mapping.resource}")
                payload[payload_field] = row.get(source_field)
            values["payload"] = json.dumps(payload, ensure_ascii=False)
        values.update(mapping.defaults)
        if "id" in mapping.column_map.values() and "id" not in values:
            values["id"] = key
        return values

    def inventory(self) -> dict[str, int]:
        """Return source row counts without opening the destination for writes."""
        self._validate_source_tables()
        counts = {mapping.resource: len(self._rows(mapping)) for mapping in self.mappings}
        with closing(self._connect()) as connection:
            actual = {str(item[0]) for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )}
            for table in self.ignored_tables:
                if table not in actual:
                    continue
                counts[f"_ignored:{table}"] = int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        return counts

    def _validate_source_tables(self) -> None:
        with closing(self._connect()) as connection:
            tables = {str(item[0]) for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )}
        declared = {mapping.table for mapping in self.mappings}
        unknown = tables - declared - set(self.ignored_tables)
        if unknown:
            raise MigrationBlocked(f"source tables have no mapping or explicit ignore reason: {sorted(unknown)}")
        with closing(self._connect()) as connection:
            for table, reason in self.ignored_tables.items():
                if table not in tables:
                    continue
                if not table.replace("_", "").isalnum():
                    raise MigrationBlocked(f"unsafe ignored source table name: {table}")
                count = int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                if "expected to be empty" in reason.lower() and count:
                    raise MigrationBlocked(f"ignored source table {table} contains {count} rows")

    async def migrate_async(self, *, dry_run: bool = False, fail_after: int | None = None) -> MigrationReport:
        """Import through the core database and its atomic migration ledger."""
        if self.destination is None:
            raise MigrationBlocked("migration requires the core database and atomic ledger adapter")
        self._validate_source_tables()
        report = MigrationReport()
        processed = 0
        for mapping in self.mappings:
            for row in self._rows(mapping):
                self._validate_identity(mapping, row)
                source_target_key = self._target_key(mapping, row)
                values = self._values(mapping, row, source_target_key)
                values = self.destination.normalize_values(mapping.resource, values)
                target_key = self._normalized_target_key(mapping, values)
                digest = canonical_hash(values)
                legacy_values = None
                legacy_digest = None
                if any(str(row.get(name)) in self.identities.all_role_markers
                       for name in row if name.lower().endswith(("role_id", "role_ids"))):
                    old_identities = IdentityDirectory(
                        users=self.identities.users, roles=self.identities.roles,
                        user_aliases=self.identities.user_aliases,
                        role_aliases=self.identities.role_aliases,
                        ambiguous_user_aliases=self.identities.ambiguous_user_aliases,
                        ambiguous_role_aliases=self.identities.ambiguous_role_aliases,
                        all_role_markers=set(), all_roles_value=self.identities.all_roles_value,
                    )
                    old_importer = LegacyProviderImporter(
                        self.source, self.mappings, self.destination, old_identities,
                        ignored_tables=self.ignored_tables,
                    )
                    legacy_values = self.destination.normalize_values(
                        mapping.resource, old_importer._values(mapping, row, source_target_key)
                    )
                    if legacy_values == values:
                        legacy_values = None
                    else:
                        legacy_digest = canonical_hash(legacy_values)
                source_key = "|".join(str(row.get(column, "")) for column in mapping.key)
                inserted = None if dry_run else await self.destination.import_row(
                    mapping, target_key, values, self.source.source_id, source_key, digest,
                    source_target_key, legacy_values, legacy_digest,
                )
                if inserted is True or inserted is None:
                    report.imported += 1
                else:
                    report.skipped += 1
                report.hashes[f"{self.source.source_id}:{mapping.resource}:{source_key}"] = digest
                record_key = f"{self.source.source_id}:{mapping.resource}:{source_key}"
                processed += 1
                if fail_after is not None and processed >= fail_after:
                    raise RuntimeError("interrupt requested")
        return report

    async def verify_async(self) -> dict[str, dict[str, int]]:
        if self.destination is None:
            raise MigrationBlocked("verification requires the core database and migration ledger")
        self._validate_source_tables()
        result: dict[str, dict[str, int]] = {}
        for mapping in self.mappings:
            destination_rows = await self.destination.all(mapping.resource)
            destination_key_fields = tuple(mapping.column_map.get(field, field)
                                           for field in (mapping.target_key_fields or mapping.key))
            by_key = {"|".join(str(row.get(column, "")) for column in destination_key_fields): row
                      for row in destination_rows}
            missing = mismatched = 0
            for row in self._rows(mapping):
                self._validate_identity(mapping, row)
                source_target_key = self._target_key(mapping, row)
                values = self._values(mapping, row, source_target_key)
                values = self.destination.normalize_values(mapping.resource, values)
                key = self._normalized_target_key(mapping, values)
                source_key = "|".join(str(row.get(column, "")) for column in mapping.key)
                if key not in by_key:
                    missing += 1
                else:
                    target = dict(by_key[key])
                    target.pop("instance_namespace", None)
                    ledger_ok = True
                    ledger_ok = await self.destination.verify_record(
                        mapping.resource, self.source.source_id, source_key, key, canonical_hash(values)
                    )
                    if canonical_hash(values) != canonical_hash(target) or not ledger_ok:
                        mismatched += 1
            result[mapping.resource] = {"missing": missing, "mismatched": mismatched}
        return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?")
    parser.add_argument("--mapping", type=Path, help="Optional mapping override; otherwise use provider dbschema.json")
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--source-id", default=None)
    parser.add_argument("--provider-root", type=Path)
    parser.add_argument("--database", type=Path, help="Core SQLite DB path for isolated tests/import copies")
    parser.add_argument("--config", type=Path, help="Core runtime config (SQLite or MySQL) for the offline importer")
    parser.add_argument("--source-manifest", type=Path, help="Sanitized manifest listing multiple readonly source DB snapshots")
    parser.add_argument("--inventory", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--activate", action="store_true", help="Activate only after a successful exhaustive verify")
    parser.add_argument("--bootstrap-verified", action="store_true",
                        help="Activate a previously migrated instance from immutable verification evidence without importing")
    parser.add_argument("--prior-verification", type=Path,
                        help="Prior exhaustive per-source verification JSON")
    parser.add_argument("--fail-after", type=int, help="Interrupt after this many committed rows per source (recovery exercise)")
    args = parser.parse_args(argv)
    if args.bootstrap_verified:
        required = (args.provider_root, args.source_manifest, args.prior_verification, args.namespace)
        if not all(required) or not args.activate or args.dry_run or args.verify:
            parser.error("--bootstrap-verified requires --provider-root, --source-manifest, "
                         "--prior-verification, and --activate")
        if not args.database and not args.config:
            parser.error("provide --config for the configured Core database or --database for an isolated copy")
        try:
            _validate_manifest_instance(
                json.loads(args.source_manifest.read_text(encoding="utf-8")), args.namespace
            )
        except (OSError, json.JSONDecodeError, MigrationBlocked) as error:
            parser.error(str(error))
        result = asyncio.run(_bootstrap_verified_instance(args))
        print(json.dumps(result, sort_keys=True, default=str))
        return 0
    if args.mapping:
        declaration = json.loads(args.mapping.read_text(encoding="utf-8"))
    elif args.provider_root:
        provider_declaration = json.loads((args.provider_root / "dbschema.json").read_text(encoding="utf-8"))
        declaration = {
            "provider_type": provider_declaration.get("provider_type"),
            "resources": provider_declaration.get("legacy_mappings", []),
            "ignored_tables": provider_declaration.get("ignored_tables", {}),
        }
    else:
        parser.error("provide --provider-root (provider-declared mappings) or --mapping override")
    mappings = tuple(LegacyMapping(**item) for item in declaration["resources"])
    sources: list[SQLiteLegacySource] = []
    excluded_core: dict[str, dict[str, Any]] = {}
    if args.source_manifest:
        try:
            manifest = json.loads(args.source_manifest.read_text(encoding="utf-8"))
            _validate_manifest_instance(manifest, args.namespace)
        except (OSError, json.JSONDecodeError, MigrationBlocked) as error:
            parser.error(str(error))
        base = args.source_manifest.parent
        files = manifest.get("files", [])
        local_paths = [base / item.get("local", Path(item["source"]).name) for item in files]
        if not files:
            parser.error("source manifest contains no database snapshots")
        if len({path.resolve() for path in local_paths}) != len(local_paths):
            parser.error("source manifest lists a database snapshot more than once")
        listed = {path.resolve() for path in local_paths}
        unlisted = {path.resolve() for path in base.glob("*.db")} - listed
        if unlisted:
            parser.error(f"snapshot directory contains unlisted databases: {sorted(str(path) for path in unlisted)}")
        core_count = 0
        source_ids: set[str] = set()
        for item, path in zip(files, local_paths):
            if not path.is_file():
                parser.error(f"source manifest snapshot is missing: {path}")
            source_path = str(item.get("source", "")).strip()
            if not source_path:
                parser.error(f"source manifest entry has no original source path: {path}")
            source_id = str(item.get("source_id") or f"legacy:{Path(source_path).as_posix()}")
            if source_id in source_ids:
                parser.error(f"source manifest has duplicate source identity: {source_id}")
            source_ids.add(source_id)
            if bool(item.get("core", False)):
                core_count += 1
                try:
                    with closing(sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)) as connection:
                        integrity = str(connection.execute("PRAGMA quick_check").fetchone()[0])
                        tables = {str(row[0]) for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        )}
                except sqlite3.Error as error:
                    parser.error(f"invalid Core backup snapshot {path}: {error}")
                if integrity.lower() != "ok" or not {"users", "roles"} <= tables:
                    parser.error(f"Core backup snapshot failed validation: {path}")
                excluded_core[source_id] = {
                    "excluded_from_provider_import": True,
                    "table_count": len(tables),
                    "reason": "Core identity backup; identities are read from the configured Core database",
                }
                continue
            sources.append(SQLiteLegacySource(source_id, path, args.namespace))
        if core_count > 1:
            parser.error("source manifest may contain at most one Core backup snapshot")
    elif args.source:
        sources.append(SQLiteLegacySource(args.source_id or args.source.stem, args.source, args.namespace))
    else:
        parser.error("provide a source database or --source-manifest")

    if args.inventory:
        inventories = {**excluded_core, **{source.source_id: LegacyProviderImporter(
            source, mappings, None, IdentityDirectory(),
            ignored_tables=declaration.get("ignored_tables", {}),
        ).inventory() for source in sources}}
        print(json.dumps(inventories, sort_keys=True))
        return 0
    if args.source_manifest and not sources:
        raise SystemExit("source manifest contains no provider legacy snapshots; Core backups are excluded")
    if not args.provider_root:
        raise SystemExit("--provider-root is required for dry-run, migrate, and verify")
    if args.activate and (args.verify or args.dry_run):
        parser.error("--activate is available only after a mutating migrate run")
    if args.activate and not args.source_manifest:
        parser.error("--activate requires the complete --source-manifest inventory")
    if not args.database and not args.config:
        parser.error("provide --config for the configured core database or --database for an isolated SQLite copy")
    result = asyncio.run(_run_core_import(args, sources, mappings, declaration))
    if result.get("verification_failed"):
        print(json.dumps(result, sort_keys=True, default=str))
        return 2
    if args.dry_run or args.verify:
        print(json.dumps(result, sort_keys=True, default=str))
        return 0
    print(json.dumps(result, sort_keys=True, default=str))
    return 0


async def _bootstrap_verified_instance(args: argparse.Namespace) -> dict[str, Any]:
    """Activate a known migration without replaying legacy rows over current data."""
    from app.atlasclaw.core.config import ConfigManager
    from app.atlasclaw.core.provider_storage import (
        ProviderDatabase, _instance_state_key, load_provider_schema,
        resolve_storage_namespace_aliases,
    )
    from app.atlasclaw.db.database import DatabaseConfig, init_database

    manifest = json.loads(args.source_manifest.read_text(encoding="utf-8"))
    _validate_manifest_instance(manifest, args.namespace)
    verification = json.loads(args.prior_verification.read_text(encoding="utf-8"))
    non_core = [item for item in manifest.get("files", []) if not item.get("core")]
    source_ids = [str(item.get("source_id") or "legacy:" + Path(str(item.get("source") or "")).as_posix())
                  for item in non_core]
    if any(not str(item.get("source") or "").strip() for item in non_core):
        raise MigrationBlocked("source inventory contains an empty original source path")
    if len(set(source_ids)) != len(source_ids):
        raise MigrationBlocked("source inventory contains duplicate source identities")
    expected_sources = {
        source_id for source_id in source_ids
    }
    if not expected_sources or any(not item for item in expected_sources):
        raise MigrationBlocked("source inventory is incomplete; refusing verified bootstrap")
    schema = load_provider_schema(args.provider_root)
    historical_counts = _validate_prior_source_verification(
        verification, expected_sources, set(schema.resources),
    )

    if args.config:
        config = ConfigManager(str(args.config)).load()
        raw = config.model_dump(mode="python")
        db_config = DatabaseConfig.from_config(raw)
        runtime_config = dict(raw.get("service_providers", {}).get(schema.provider_type, {}).get(args.namespace, {}))
        workspace_path = Path(config.workspace.path)
    else:
        db_config = DatabaseConfig(sqlite_path=str(args.database))
        runtime_config, workspace_path = {}, Path.cwd()
    manager = await init_database(db_config)
    manager._provider_storage_explicit_init = True
    try:
        database = ProviderDatabase(
            manager, schema, schema.provider_type, args.namespace, "verified-bootstrap",
            is_admin=True, namespace_aliases=resolve_storage_namespace_aliases(
                schema, runtime_config, workspace=workspace_path, provider_type=schema.provider_type,
            ),
        )
        ledger = Table(
            "atlasclaw_provider_migration_ledger", MetaData(),
            Column("provider_type", String(64)), Column("instance_namespace", String(128)),
            Column("source_fingerprint", String(64)), Column("source_id", String(255)),
            Column("resource", String(64)), Column("source_key", String(512)),
            Column("target_key", String(512)), Column("content_hash", String(64)),
        )
        async with manager.engine.connect() as connection:
            ledger_exists = await connection.run_sync(
                lambda conn: inspect(conn).has_table(ledger.name)
            )
            if not ledger_exists:
                raise MigrationBlocked("migration ledger is missing; use provenance reconciliation")
            rows = []
            counts: dict[str, int] = {}
            actual_sources: set[str] = set()
            for resource in schema.resources:
                resource_rows = (await connection.execute(select(ledger).where(
                    ledger.c.provider_type == schema.provider_type,
                    ledger.c.instance_namespace == database.namespace_for(resource),
                    ledger.c.resource == resource,
                    ledger.c.source_id.in_(expected_sources),
                ))).mappings().all()
                rows.extend(resource_rows)
                counts[resource] = len({str(row["target_key"]) for row in resource_rows})
                actual_sources.update(str(row["source_id"]) for row in resource_rows)
        if set(historical_counts) != set(schema.resources):
            raise MigrationBlocked("prior verification does not cover every provider resource")
        if counts != {name: int(historical_counts[name]) for name in schema.resources}:
            raise MigrationBlocked("migration ledger per-resource counts differ from prior verification")
        if any(len(str(row["source_fingerprint"])) != 64 or len(str(row["content_hash"])) != 64
               or not str(row["target_key"]) for row in rows):
            raise MigrationBlocked("migration ledger contains incomplete provenance")
        for row in rows:
            expected_fingerprint = hashlib.sha256(
                f"{row['source_id']}\0{row['resource']}\0{row['source_key']}".encode("utf-8")
            ).hexdigest()
            if str(row["source_fingerprint"]) != expected_fingerprint:
                raise MigrationBlocked("migration ledger source fingerprint does not match its source key")
        if actual_sources - expected_sources:
            raise MigrationBlocked("migration ledger contains sources outside the accepted inventory")
        ledger_state = Table(
            "atlasclaw_provider_schema_state", MetaData(),
            Column("provider_type", String(64)), Column("instance_namespace", String(64)),
            Column("schema_version", Integer), Column("fingerprint", String(64)),
            Column("status", String(32)),
        )
        await database.initialize(allow_migration_required=True)
        async with manager.engine.begin() as connection:
            state = (await connection.execute(select(ledger_state.c.status).where(
                ledger_state.c.provider_type == schema.provider_type,
                ledger_state.c.instance_namespace == _instance_state_key(args.namespace),
            ))).scalar_one_or_none()
            if state is None:
                raise MigrationBlocked("instance migration state is missing; provenance cannot be reconciled")
            if state == "migration_required":
                await connection.execute(update(ledger_state).where(
                    ledger_state.c.provider_type == schema.provider_type,
                    ledger_state.c.instance_namespace == _instance_state_key(args.namespace),
                ).values(status="ready"))
            elif state != "ready":
                raise MigrationBlocked(f"instance state is {state}; refusing activation")
        return {"provider_type": schema.provider_type, "instance": args.namespace,
                "ledger_rows": len(rows), "ledger_source_ids": len(actual_sources),
                "activated": True, "business_rows_modified": False}
    finally:
        manager._provider_storage_explicit_init = False
        await manager.close()


def _validate_prior_source_verification(verification: Mapping[str, Any],
                                        expected_sources: set[str],
                                        resource_names: set[str]) -> dict[str, int]:
    """Validate complete immutable source proof without consulting current business rows."""
    source_results = verification.get("verification", {})
    if verification.get("verification_failed") is not False or set(source_results) != expected_sources:
        raise MigrationBlocked("prior per-source verification does not match the source inventory")
    for source_id, resources in source_results.items():
        if not isinstance(resources, Mapping) or set(resources) != resource_names or any(
            not isinstance(result, Mapping)
            or int(result.get("missing", -1)) != 0
            or int(result.get("mismatched", -1)) != 0
            for result in resources.values()
        ):
            raise MigrationBlocked(f"prior source verification is not complete: {source_id}")
    counts = verification.get("destination_counts", {})
    if not isinstance(counts, Mapping) or set(counts) != resource_names:
        raise MigrationBlocked("prior verification does not cover every provider resource")
    try:
        return {name: int(counts[name]) for name in resource_names}
    except (TypeError, ValueError) as exc:
        raise MigrationBlocked("prior verification has invalid resource counts") from exc


def _build_identity_directory(users: Sequence[tuple[Any, Any]],
                              roles: Sequence[tuple[Any, Any]],
                              canonical_all_roles: str = "*") -> IdentityDirectory:
    """Build identity aliases only when each spelling identifies one Core row."""
    user_candidates: dict[str, set[str]] = {}
    for identifier, username in users:
        stable_id = str(identifier)
        for alias in (stable_id, str(username)):
            user_candidates.setdefault(alias, set()).add(stable_id)
    ambiguous_user_aliases = {
        alias for alias, identifiers in user_candidates.items() if len(identifiers) != 1
    }
    user_aliases = {
        alias: next(iter(identifiers))
        for alias, identifiers in user_candidates.items()
        if alias not in ambiguous_user_aliases
    }

    role_candidates: dict[str, set[str]] = {}
    for identifier, name in roles:
        stable_id = str(identifier)
        for alias in (stable_id, str(name)):
            role_candidates.setdefault(alias, set()).add(stable_id)
    ambiguous_role_aliases = {
        alias for alias, identifiers in role_candidates.items() if len(identifiers) != 1
    }
    role_aliases = {
        alias: next(iter(identifiers))
        for alias, identifiers in role_candidates.items()
        if alias not in ambiguous_role_aliases
    }
    marker_aliases = {"*", "all", "__all__", canonical_all_roles}
    ambiguous_role_aliases.update(marker_aliases & set(role_candidates))
    return IdentityDirectory(
        users={str(identifier) for identifier, _ in users},
        roles={str(identifier) for identifier, _ in roles},
        user_aliases=user_aliases,
        role_aliases=role_aliases,
        ambiguous_user_aliases=ambiguous_user_aliases,
        ambiguous_role_aliases=ambiguous_role_aliases,
        all_role_markers=marker_aliases,
        all_roles_value=canonical_all_roles,
    )


async def _run_core_import(args: argparse.Namespace, sources: Sequence[SQLiteLegacySource],
                           mappings: Sequence[LegacyMapping], declaration: Mapping[str, Any]) -> dict[str, Any]:
    """Run against a real core database and registered provider declaration."""
    project_root = Path(__file__).resolve().parents[1]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from sqlalchemy import select
    from app.atlasclaw.core.provider_storage import (
        ProviderDatabase, load_provider_schema, resolve_storage_namespace_aliases,
    )
    from app.atlasclaw.db.database import DatabaseConfig, init_database
    from app.atlasclaw.db.models import RoleModel, UserModel
    from app.atlasclaw.core.config import ConfigManager

    if args.database:
        db_config = DatabaseConfig(sqlite_path=str(args.database))
    else:
        config = ConfigManager(str(args.config)).load()
        if config.database is None:
            raise MigrationBlocked("Core config does not declare a database")
        db_config = DatabaseConfig.from_config(config.model_dump(mode="python"))
    manager = await init_database(db_config)
    try:
        runtime_config: dict[str, Any] = {}
        workspace_path = project_root / ".atlasclaw"
        if args.config:
            raw_config = ConfigManager(str(args.config)).load()
            runtime_config = dict(raw_config.service_providers.get(str(declaration.get("provider_type")), {}).get(args.namespace, {}))
            workspace_path = Path(raw_config.workspace.path)
        schema = load_provider_schema(args.provider_root)
        provider_type = str(declaration.get("provider_type") or schema.provider_type)
        if provider_type != schema.provider_type:
            raise MigrationBlocked("mapping provider_type does not match registered schema")
        _validate_provider_mappings(schema, mappings)
        # The provider declaration is initialized for the stable instance namespace;
        # the import itself is an offline core-only transaction, not request CRUD.
        database = ProviderDatabase(manager, schema, provider_type, args.namespace,
                                    "offline-migration", is_admin=True,
                                    namespace_aliases=resolve_storage_namespace_aliases(
                                        schema, runtime_config, workspace=workspace_path,
                                        provider_type=provider_type,
                                    ))
        async with manager.get_session() as session:
            users = (await session.execute(select(UserModel.id, UserModel.username))).all()
            roles = (await session.execute(select(RoleModel.id, RoleModel.identifier))).all()
        all_roles_values = {
            str(policy.shared_acl.get("all_roles_value") or "*")
            for policy in schema.resources.values() if policy.shared_acl
        }
        if len(all_roles_values) > 1:
            raise MigrationBlocked("provider resources disagree on the canonical all-role marker")
        canonical_all_roles = next(iter(all_roles_values), "*")
        identities = _build_identity_directory(users, roles, canonical_all_roles)
        importers: list[LegacyProviderImporter] = []
        for source in sources:
            importer = LegacyProviderImporter(source, mappings, None, identities,
                                              ignored_tables=declaration.get("ignored_tables", {}))
            importers.append(importer)
            for mapping in mappings:
                for row in importer._rows(mapping):
                    importer._validate_identity(mapping, row)
        # Fail on ambiguous or unknown live references before provider schema,
        # ledger, or business tables can be initialized or changed.
        manager._provider_storage_explicit_init = True
        try:
            await database.initialize(
                read_only=args.dry_run or args.verify,
                require_migration=not args.dry_run and not args.verify,
                allow_migration_required=True,
            )
        finally:
            manager._provider_storage_explicit_init = False
        destination = AtomicCoreDestination(manager, database, provider_type, args.namespace)
        for importer in importers:
            importer.destination = destination
        if not args.dry_run and not args.verify:
            await destination.initialize()
        outcomes: dict[str, Any] = {}
        for importer in importers:
            if not args.verify:
                report = await importer.migrate_async(dry_run=args.dry_run, fail_after=args.fail_after)
                outcomes[importer.source.source_id] = report.__dict__
        if args.dry_run:
            return outcomes
        verification: dict[str, Any] = {}
        expected: dict[str, set[str]] = {mapping.resource: set() for mapping in mappings}
        for importer in importers:
            verification[importer.source.source_id] = await importer.verify_async()
            for mapping in mappings:
                for row in importer._rows(mapping):
                    importer._validate_identity(mapping, row)
                    source_key = importer._target_key(mapping, row)
                    values = importer._values(mapping, row, source_key)
                    values = destination.normalize_values(mapping.resource, values)
                    expected[mapping.resource].add(
                        importer._normalized_target_key(mapping, values)
                    )
        destination_counts: dict[str, int] = {}
        for mapping in mappings:
            rows = await destination.all(mapping.resource)
            key_fields = tuple(mapping.column_map.get(field, field)
                               for field in (mapping.target_key_fields or mapping.key))
            actual = {"|".join(str(row.get(field, "")) for field in key_fields) for row in rows}
            destination_counts[mapping.resource] = len(actual)
            extras = sorted(actual - expected[mapping.resource])
            if extras:
                verification.setdefault("_destination", {})[mapping.resource] = {
                    "unexpected_target_rows": len(extras), "sample_keys": extras[:10]
                }
        orphaned = await destination.verify_relationships()
        if orphaned:
            verification["_relationships"] = {
                name: {"orphaned_rows": count} for name, count in orphaned.items()
            }
        outcomes["verification"] = verification
        outcomes["destination_counts"] = destination_counts
        failed = any(
            isinstance(resources, Mapping) and any(
                int(count) != 0 for details in resources.values() if isinstance(details, Mapping)
                for count in details.values() if isinstance(count, int)
            )
            for resources in verification.values()
        )
        outcomes["verification_failed"] = failed
        if args.activate and not args.verify and not failed:
            await destination.activate_schema()
            outcomes["activated"] = True
        else:
            outcomes["activated"] = False
        return outcomes
    finally:
        await manager.close()


def _validate_provider_mappings(schema: Any, mappings: Sequence[LegacyMapping]) -> None:
    """Require an explicit source map for every provider resource and target key."""
    by_resource = {mapping.resource: mapping for mapping in mappings}
    if len(by_resource) != len(mappings) or set(by_resource) != set(schema.resources):
        raise MigrationBlocked("legacy mappings must declare every registered resource exactly once")
    for resource, mapping in by_resource.items():
        if mapping.target != resource:
            raise MigrationBlocked(f"legacy target must match its registered resource: {resource}")
        table = schema.tables[resource]
        unknown_targets = set(mapping.column_map.values()) - set(table.c.keys())
        if unknown_targets:
            raise MigrationBlocked(f"mapping targets undeclared columns in {resource}: {sorted(unknown_targets)}")
        if not mapping.column_map:
            raise MigrationBlocked(f"legacy mapping has no column map for {resource}")
        if mapping.payload_fields and "payload" not in table.c:
            raise MigrationBlocked(f"payload field mapping requires a registered payload column: {resource}")
        if any(not isinstance(target, str) or not target for target in mapping.payload_fields.values()):
            raise MigrationBlocked(f"payload field mapping has an empty target for {resource}")
        target_key_fields = tuple(mapping.target_key_fields or mapping.key)
        if not set(target_key_fields) <= set(mapping.column_map):
            raise MigrationBlocked(f"target key fields are not mapped for {resource}")
        target_key = {mapping.column_map[field] for field in target_key_fields}
        declared_key = {column.name for column in table.primary_key.columns}
        if target_key != declared_key:
            raise MigrationBlocked(f"target key mapping does not match the registered primary key for {resource}")


if __name__ == "__main__":
    raise SystemExit(main())
