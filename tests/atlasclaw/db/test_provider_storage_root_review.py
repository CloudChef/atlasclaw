# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.
"""Independent acceptance checks for the provider storage trust boundary."""
from __future__ import annotations

import json
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import Column, ForeignKey, MetaData, String, Table, UniqueConstraint, event, insert, text
from sqlalchemy.dialects.mysql import dialect as mysql_dialect
from sqlalchemy.exc import IntegrityError

from app.atlasclaw.db.database import DatabaseConfig, DatabaseManager
from app.atlasclaw.core.provider_storage import (
    ProviderDatabase,
    _is_mysql_primary_key_duplicate,
    _is_mysql_named_unique_duplicate,
    load_provider_schema,
)


@pytest.fixture
def reviewed_schema(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String\n"
        "m=MetaData()\n"
        "TABLES={'documents':Table('documents',m,Column('id',String(64),primary_key=True),"
        "Column('owner_id',String(64),nullable=False),Column('tenant_id',String(64),nullable=False),"
        "Column('title',String(128),nullable=False))}\n", encoding="utf8"
    )
    (tmp_path / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "review-provider",
        "models": "models.py", "resources": [{
            "name": "documents", "table": "documents", "scope": "owner",
            "owner_field": "owner_id", "tenant_field": "tenant_id",
            "operations": {"read": "docs.read", "create": "docs.write", "update": "docs.write", "delete": "docs.delete"},
            "sortable": ["id"],
        }],
    }), encoding="utf8")
    return load_provider_schema(tmp_path)


async def _database(tmp_path, schema, *, instance="one", user="alice", operations=()):
    manager = DatabaseManager()
    await manager.initialize(DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "core.db")))
    db = ProviderDatabase(manager, schema, schema.provider_type, instance, user, "tenant-one", (), operations)
    await db.initialize()
    return manager, db


@pytest.fixture
def unique_schema(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String,UniqueConstraint\n"
        "m=MetaData()\n"
        "TABLES={'tags':Table('tags',m,Column('id',String(64),primary_key=True),"
        "Column('normalized_name',String(128),nullable=False),Column('label',String(128),nullable=False),"
        "Column('nullable_key',String(128),nullable=True),Column('created_by',String(64),nullable=False),"
        "UniqueConstraint('nullable_key',name='uq_nullable_key'),UniqueConstraint('normalized_name',name='uq_tag_name'),"
        "UniqueConstraint('label',name='uq_tag_label'))}\n", encoding="utf8"
    )
    (tmp_path / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "tag-provider",
        "models": "models.py", "resources": [{
            "name": "tags", "table": "tags", "scope": "shared",
            "operations": {"read": "tags.read", "create": "tags.write", "update": "tags.write", "delete": "tags.write"},
            "sortable": ["id"],
        }],
    }), encoding="utf8")
    return load_provider_schema(tmp_path)


@pytest.fixture
def owner_unique_schema(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String,UniqueConstraint\n"
        "m=MetaData()\n"
        "TABLES={'records':Table('records',m,Column('id',String(64),primary_key=True),"
        "Column('owner_id',String(64),nullable=False),Column('tenant_id',String(64),nullable=False),"
        "Column('slug',String(128),nullable=False),UniqueConstraint('slug',name='uq_record_slug'))}\n",
        encoding="utf8",
    )
    (tmp_path / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "owner-provider",
        "models": "models.py", "resources": [{
            "name": "records", "table": "records", "scope": "owner",
            "owner_field": "owner_id", "tenant_field": "tenant_id",
            "operations": {"read": "records.read", "create": "records.write", "update": "records.write", "delete": "records.write"},
            "sortable": ["id"],
        }],
    }), encoding="utf8")
    return load_provider_schema(tmp_path)


@pytest.mark.asyncio
async def test_create_or_get_by_unique_key_is_namespace_scoped_and_preserves_metadata(tmp_path, unique_schema):
    ops = ("tags.read", "tags.write")
    manager, first = await _database(tmp_path, unique_schema, operations=ops)
    second = ProviderDatabase(manager, unique_schema, "tag-provider", "two", "alice", "tenant-one", (), ops)
    manager._provider_storage_explicit_init = True
    await second.initialize(register_empty_instance=True)
    manager._provider_storage_explicit_init = False
    try:
        created = await first.create_or_get_by_unique_key("tags", {
            "id": "tag-one", "normalized_name": "same", "label": "Same", "created_by": "alice",
        }, ("normalized_name",))
        reused = await first.create_or_get_by_unique_key("tags", {
            "id": "tag-two", "normalized_name": "same", "label": "Changed", "created_by": "bob",
        }, ("normalized_name",))
        separate = await second.create_or_get_by_unique_key("tags", {
            "id": "tag-three", "normalized_name": "same", "label": "Same", "created_by": "bob",
        }, ("normalized_name",))
        assert first._tables["tags"].name == second._tables["tags"].name
        assert first.namespace_for("tags") != second.namespace_for("tags")
        assert reused == created
        assert reused["created_by"] == "alice"
        assert separate["id"] == "tag-three"
        with pytest.raises(ValueError):
            await first.create_or_get_by_unique_key("tags", {
                "id": "tag-four", "normalized_name": "other", "label": "Same", "created_by": "alice",
            }, ("created_by",))
        with pytest.raises(ValueError, match="cannot be null"):
            await first.create_or_get_by_unique_key("tags", {
                "id": "tag-null", "normalized_name": "null-key", "nullable_key": None,
                "label": "Null", "created_by": "alice",
            }, ("nullable_key",))
        assert await first.count("tags", {"normalized_name": {"eq": "null-key"}}) == 0
        with pytest.raises(IntegrityError):
            await first.create_or_get_by_unique_key("tags", {
                "id": "tag-one", "normalized_name": "different", "label": "Different", "created_by": "alice",
            }, ("normalized_name",))
        with pytest.raises(IntegrityError):
            await first.create_or_get_by_unique_key("tags", {
                "id": "tag-four", "normalized_name": "other", "label": "Same", "created_by": "alice",
            }, ("normalized_name",))
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_create_or_get_inaccessible_unique_collision_fails_closed(tmp_path, owner_unique_schema):
    ops = ("records.read", "records.write")
    manager, owner = await _database(tmp_path, owner_unique_schema, user="alice", operations=ops)
    hidden = ProviderDatabase(manager, owner_unique_schema, "owner-provider", "one", "bob", "tenant-one", (), ops)
    await hidden.initialize()
    try:
        original = await owner.create_or_get_by_unique_key("records", {
            "id": "alice-record", "slug": "occupied",
        }, ("slug",))
        with pytest.raises(KeyError):
            await hidden.create_or_get_by_unique_key("records", {
                "id": "bob-attempt", "slug": "occupied",
            }, ("slug",))
        assert original["id"] == "alice-record"
        assert await hidden.get("records", "alice-record") is None
        assert await hidden.get("records", "bob-attempt") is None
        assert await owner.count("records", {"slug": {"eq": "occupied"}}) == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_mysql_create_or_get_uses_savepoint_and_exact_constraint_current_read(tmp_path, unique_schema):
    manager, db = await _database(tmp_path, unique_schema, operations=("tags.read", "tags.write"))
    table = db._tables["tags"]
    constraint = next(item for item in table.constraints if isinstance(item, UniqueConstraint)
                      and "normalized_name" in [column.name for column in item.columns])
    duplicate = IntegrityError("insert", {}, SimpleNamespace(args=(1062, f"Duplicate entry for key '{constraint.name}'")))

    class Result:
        def mappings(self): return self
        def first(self):
            return {"id": "existing", "normalized_name": "same", "label": "Same", "created_by": "alice",
                    "instance_namespace": db.namespace_for("tags")}

    class Session:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
        def __init__(self): self.statements, self.savepoints = [], 0
        @asynccontextmanager
        async def begin_nested(self):
            self.savepoints += 1
            yield
        async def execute(self, statement):
            self.statements.append(statement)
            if len(self.statements) == 1: raise duplicate
            return Result()

    session = Session()
    token = db._session_var.set(session)
    try:
        row = await db.create_or_get_by_unique_key("tags", {
            "id": "new", "normalized_name": "same", "label": "New", "created_by": "bob",
        }, ("normalized_name",))
        assert row["id"] == "existing"
        assert row["created_by"] == "alice"
        assert session.savepoints == 1 and len(session.statements) == 2
        reread = session.statements[1]
        assert reread._for_update_arg is not None
        sql = str(reread.compile(dialect=mysql_dialect())).lower()
        assert "instance_namespace" in sql and "for update" in sql
        assert _is_mysql_named_unique_duplicate(duplicate, constraint.name)
        assert not _is_mysql_named_unique_duplicate(duplicate, "uq_other")
        unrelated = IntegrityError("insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'PRIMARY'")))
        assert not _is_mysql_named_unique_duplicate(unrelated, constraint.name)
    finally:
        db._session_var.reset(token)
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    IntegrityError("insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'PRIMARY'"))),
    IntegrityError("insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'uq_other'"))),
    IntegrityError("insert", {}, SimpleNamespace(args=(1048, "Column cannot be null"))),
    IntegrityError("insert", {}, SimpleNamespace(args=(1452, "Cannot add or update a child row"))),
])
async def test_mysql_create_or_get_propagates_unrelated_integrity_errors(tmp_path, unique_schema, error):
    manager, db = await _database(tmp_path, unique_schema, operations=("tags.read", "tags.write"))

    class Session:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
        @asynccontextmanager
        async def begin_nested(self):
            yield
        async def execute(self, _statement):
            raise error

    token = db._session_var.set(Session())
    try:
        with pytest.raises(IntegrityError) as raised:
            await db.create_or_get_by_unique_key("tags", {
                "id": "new", "normalized_name": "same", "label": "Same", "created_by": "alice",
            }, ("normalized_name",))
        assert raised.value is error
    finally:
        db._session_var.reset(token)
        await manager.close()


@pytest.mark.asyncio
async def test_generic_create_requires_declared_write_operation(tmp_path, reviewed_schema):
    manager, db = await _database(tmp_path, reviewed_schema, operations=("docs.read",))
    try:
        with pytest.raises(PermissionError):
            await db.create("documents", {"id": "a", "title": "not allowed"})
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_same_user_in_other_instance_cannot_read_or_modify_record(tmp_path, reviewed_schema):
    ops = ("docs.read", "docs.write", "docs.delete")
    manager, first = await _database(tmp_path, reviewed_schema, operations=ops)
    second = ProviderDatabase(manager, reviewed_schema, "review-provider", "two", "alice", "tenant-one", (), ops)
    manager._provider_storage_explicit_init = True
    await second.initialize(register_empty_instance=True)
    manager._provider_storage_explicit_init = False
    try:
        await first.create("documents", {"id": "a", "title": "instance one"})
        assert await second.get("documents", "a") is None
        assert (await second.query("documents"))["total"] == 0
        assert await second.delete("documents", "a") is False
        assert (await first.get("documents", "a"))["title"] == "instance one"
        await second.create_if_absent("documents", {"id": "a", "title": "instance two"})
        assert (await first.get("documents", "a"))["title"] == "instance one"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_owner_and_primary_key_cannot_be_reassigned(tmp_path, reviewed_schema):
    manager, db = await _database(tmp_path, reviewed_schema, operations=("docs.read", "docs.write"))
    try:
        await db.create("documents", {"id": "a", "title": "original"})
        with pytest.raises(ValueError):
            await db.update("documents", "a", {"owner_id": "bob"})
        with pytest.raises(ValueError):
            await db.update("documents", "a", {"id": "b"})
        assert (await db.get("documents", "a"))["title"] == "original"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_update_key_must_be_exact_public_primary_key(tmp_path, reviewed_schema):
    manager, db = await _database(tmp_path, reviewed_schema, operations=("docs.read", "docs.write", "docs.delete"))
    try:
        await db.create("documents", {"id": "a", "title": "same"})
        await db.create("documents", {"id": "b", "title": "same"})
        with pytest.raises(ValueError):
            await db.update("documents", {"title": "same"}, {"title": "modified"})
        with pytest.raises(ValueError):
            await db.delete("documents", {})
        assert (await db.get("documents", "a"))["title"] == "same"
        assert (await db.get("documents", "b"))["title"] == "same"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_create_if_absent_does_not_return_row_from_inaccessible_parent(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String,ForeignKey\n"
        "m=MetaData()\n"
        "TABLES={'documents':Table('documents',m,Column('id',String(64),primary_key=True),"
        "Column('owner_id',String(64),nullable=False)),"
        "'attachments':Table('attachments',m,Column('id',String(64),primary_key=True),"
        "Column('document_id',String(64),ForeignKey('documents.id'),nullable=False))}\n",
        encoding="utf8",
    )
    (tmp_path / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "parent-scope",
        "models": "models.py", "resources": [
            {"name": "documents", "table": "documents", "scope": "owner",
             "owner_field": "owner_id", "operations": {"read": "docs.read", "create": "docs.write"}},
            {"name": "attachments", "table": "attachments", "scope": "shared",
             "parent": {"resource": "documents", "field": "document_id"},
             "operations": {"read": "attachments.read", "create": "attachments.write"}},
        ],
    }), encoding="utf8")
    schema = load_provider_schema(tmp_path)
    manager = DatabaseManager()
    await manager.initialize(DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "parent.db")))
    ops = ("docs.read", "docs.write", "attachments.read", "attachments.write")
    owner = ProviderDatabase(manager, schema, "parent-scope", "one", "alice", allowed_operations=ops)
    attacker = ProviderDatabase(manager, schema, "parent-scope", "one", "bob", allowed_operations=ops)
    await owner.initialize()
    await attacker.initialize()
    try:
        await owner.create("documents", {"id": "private-parent"})
        await owner.create("attachments", {"id": "same-id", "document_id": "private-parent"})
        await attacker.create("documents", {"id": "visible-parent"})
        with pytest.raises(KeyError):
            await attacker.create_if_absent(
                "attachments", {"id": "same-id", "document_id": "visible-parent"}
            )
        assert await attacker.get("attachments", "same-id") is None
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_create_if_absent_preserves_non_primary_integrity_errors(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String,ForeignKey,UniqueConstraint\n"
        "m=MetaData()\n"
        "TABLES={'parents':Table('parents',m,Column('id',String(64),primary_key=True)),"
        "'items':Table('items',m,Column('id',String(64),primary_key=True),"
        "Column('parent_id',String(64),ForeignKey('parents.id')),"
        "Column('name',String(64),nullable=False),UniqueConstraint('name'))}\n",
        encoding="utf8",
    )
    (tmp_path / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "insert-constraints",
        "models": "models.py", "resources": [
            {"name": "parents", "table": "parents", "scope": "shared",
             "operations": {"read": "parents.read", "create": "parents.write"}},
            {"name": "items", "table": "items", "scope": "shared",
             "operations": {"read": "items.read", "create": "items.write"}},
        ],
    }), encoding="utf8")
    schema = load_provider_schema(tmp_path)
    manager = DatabaseManager()
    await manager.initialize(DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "constraints.db")))
    @event.listens_for(manager.engine.sync_engine, "connect")
    def _enable_sqlite_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    await manager.engine.dispose()
    db = ProviderDatabase(manager, schema, "insert-constraints", "one", "alice",
                          allowed_operations=("items.read", "items.write", "parents.read", "parents.write"))
    await db.initialize()
    try:
        await db.create_if_absent("items", {"id": "first", "name": "unique"})
        with pytest.raises(IntegrityError):
            await db.create_if_absent("items", {"id": "second", "name": "unique"})
        with pytest.raises(IntegrityError):
            await db.create_if_absent("items", {"id": "third"})
        with pytest.raises(IntegrityError):
            await db.create_if_absent("items", {
                "id": "fourth", "name": "foreign-key", "parent_id": "missing-parent",
            })
        assert (await db.get("items", "first"))["name"] == "unique"
    finally:
        await manager.close()


def test_mysql_insert_compiles_as_plain_insert_and_only_primary_duplicate_is_ignorable():
    metadata = MetaData()
    table = Table("items", metadata, Column("id", String(64), primary_key=True))
    compiled = insert(table).values(id="item-1").compile(dialect=mysql_dialect())
    assert compiled.string.startswith("INSERT INTO items")
    assert "IGNORE" not in compiled.string.upper()
    assert "ON DUPLICATE" not in compiled.string.upper()

    primary = IntegrityError("insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'PRIMARY'")))
    qualified_primary = IntegrityError(
        "insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'db.items.PRIMARY'"))
    )
    alternate = IntegrityError("insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'uq_items_name'")))
    not_null = IntegrityError("insert", {}, SimpleNamespace(args=(1048, "Column cannot be null")))
    assert _is_mysql_primary_key_duplicate(primary)
    assert _is_mysql_primary_key_duplicate(qualified_primary)
    assert not _is_mysql_primary_key_duplicate(alternate)
    assert not _is_mysql_primary_key_duplicate(not_null)


@pytest.mark.asyncio
async def test_mysql_create_if_absent_uses_savepoint_and_scoped_current_read(tmp_path, reviewed_schema):
    manager, db = await _database(
        tmp_path, reviewed_schema, operations=("docs.read", "docs.write", "docs.delete")
    )
    duplicate = IntegrityError(
        "insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'PRIMARY'"))
    )

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {
                "id": "same", "owner_id": "alice", "tenant_id": "tenant-one",
                "title": "preserved", "instance_namespace": db.namespace_for("documents"),
            }

    class Session:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

        def __init__(self):
            self.savepoint_count = 0
            self.statements = []

        @asynccontextmanager
        async def begin_nested(self):
            self.savepoint_count += 1
            yield

        async def execute(self, statement):
            self.statements.append(statement)
            if len(self.statements) == 1:
                raise duplicate
            return Result()

    session = Session()
    token = db._session_var.set(session)
    try:
        row = await db.create_if_absent("documents", {"id": "same", "title": "new"})
        assert row["title"] == "preserved"
        assert session.savepoint_count == 1
        assert len(session.statements) == 2
        current_read = session.statements[1]
        assert current_read._for_update_arg is not None
        compiled = str(current_read.compile(dialect=mysql_dialect())).lower()
        assert "owner_id" in compiled
        assert "tenant_id" in compiled
        assert "instance_namespace" in compiled
        assert "for update" in compiled
    finally:
        db._session_var.reset(token)
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    IntegrityError("insert", {}, SimpleNamespace(args=(1062, "Duplicate entry for key 'uq_items_name'"))),
    IntegrityError("insert", {}, SimpleNamespace(args=(1048, "Column cannot be null"))),
])
async def test_mysql_create_if_absent_propagates_unrelated_integrity_error(tmp_path, reviewed_schema, error):
    manager, db = await _database(
        tmp_path, reviewed_schema, operations=("docs.read", "docs.write", "docs.delete")
    )

    class Session:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

        def __init__(self):
            self.statements = []

        @asynccontextmanager
        async def begin_nested(self):
            yield

        async def execute(self, statement):
            self.statements.append(statement)
            raise error

    session = Session()
    token = db._session_var.set(session)
    try:
        with pytest.raises(IntegrityError) as raised:
            await db.create_if_absent("documents", {"id": "same", "title": "new"})
        assert raised.value is error
        assert len(session.statements) == 1
    finally:
        db._session_var.reset(token)
        await manager.close()


@pytest.mark.asyncio
async def test_pending_empty_instance_registers_once_and_allows_runtime(tmp_path, reviewed_schema):
    manager, first = await _database(
        tmp_path, reviewed_schema, operations=("docs.read", "docs.write", "docs.delete")
    )
    second = ProviderDatabase(
        manager, reviewed_schema, "review-provider", "empty", "alice", "tenant-one",
        allowed_operations=("docs.read", "docs.write", "docs.delete"),
    )
    try:
        await first.create("documents", {"id": "first", "title": "first instance"})
        manager._provider_storage_explicit_init = True
        await second.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        with pytest.raises(Exception, match="migration is required"):
            await second.initialize()

        manager._provider_storage_explicit_init = True
        await second.initialize(register_empty_instance=True)
        await second.initialize(register_empty_instance=True)
        manager._provider_storage_explicit_init = False
        await second.initialize()
        created = await second.create("documents", {"id": "empty-now-ready", "title": "ready"})
        assert created["title"] == "ready"
    finally:
        manager._provider_storage_explicit_init = False
        await manager.close()


@pytest.mark.asyncio
async def test_pending_instance_with_data_cannot_be_registered_empty(tmp_path, reviewed_schema):
    manager, first = await _database(
        tmp_path, reviewed_schema, operations=("docs.read", "docs.write", "docs.delete")
    )
    occupied = ProviderDatabase(
        manager, reviewed_schema, "review-provider", "occupied", "alice", "tenant-one",
        allowed_operations=("docs.read", "docs.write", "docs.delete"),
    )
    try:
        await first.create("documents", {"id": "first", "title": "first instance"})
        manager._provider_storage_explicit_init = True
        await occupied.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        await occupied.create("documents", {"id": "already-there", "title": "preserve"})
        manager._provider_storage_explicit_init = True
        with pytest.raises(Exception, match="existing business data"):
            await occupied.initialize(register_empty_instance=True)
        assert (await occupied.get("documents", "already-there"))["title"] == "preserve"
    finally:
        manager._provider_storage_explicit_init = False
        await manager.close()


@pytest.mark.asyncio
async def test_simultaneous_host_calls_do_not_share_transaction_session(tmp_path, reviewed_schema):
    manager, db = await _database(tmp_path, reviewed_schema, operations=("docs.read", "docs.write"))
    entered = asyncio.Event()
    second_entered = asyncio.Event()
    async def one():
        async with db.transaction() as tx:
            await tx.create("documents", {"id": "rollback", "title": "must disappear"})
            entered.set()
            await asyncio.wait_for(second_entered.wait(), timeout=3)
            raise RuntimeError("intentional rollback")

    async def two():
        await entered.wait()
        async with db.transaction() as tx:
            second_entered.set()
            await tx.create("documents", {"id": "commit", "title": "must survive"})

    try:
        results = await asyncio.gather(one(), two(), return_exceptions=True)
        assert isinstance(results[0], RuntimeError)
        assert str(results[0]) == "intentional rollback"
        assert results[1] is None
        assert await db.get("documents", "rollback") is None
        assert (await db.get("documents", "commit"))["title"] == "must survive"
    finally:
        await manager.close()


@pytest.fixture
def shared_schema(tmp_path):
    (tmp_path / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String\n"
        "m=MetaData()\n"
        "TABLES={'library':Table('library',m,Column('id',String(64),primary_key=True),Column('title',String(128))),"
        "'grants':Table('grants',m,Column('document_id',String(64),primary_key=True),Column('role_id',String(64),primary_key=True))}\n",
        encoding="utf8",
    )
    (tmp_path / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "review-provider", "models": "models.py",
        "resources": [
            {"name": "library", "table": "library", "scope": "shared", "sortable": ["id"],
             "operations": {"read": "@provider_user", "create": "library.manage", "update": "library.manage", "delete": "library.manage"},
             "shared_acl": {"grant_resource": "grants", "parent_field": "id", "grant_parent_field": "document_id", "role_field": "role_id", "manager_operation": "library.manage"}},
            {"name": "grants", "table": "grants", "scope": "shared", "sortable": ["document_id", "role_id"],
             "operations": {"read": "library.access.manage", "create": "library.access.manage", "update": "library.access.manage", "delete": "library.access.manage"}},
        ],
    }), encoding="utf8")
    return load_provider_schema(tmp_path)


@pytest.mark.asyncio
async def test_library_manager_sees_unassigned_documents(tmp_path, shared_schema):
    manager, db = await _database(tmp_path, shared_schema, operations=("library.manage",))
    try:
        await db.create("library", {"id": "a", "title": "unassigned"})
        assert (await db.query("library"))["total"] == 1
        assert (await db.get("library", "a"))["title"] == "unassigned"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_grant_in_one_namespace_does_not_authorize_another(tmp_path, shared_schema):
    ops = ("library.manage", "library.access.manage")
    manager, writer = await _database(tmp_path, shared_schema, operations=ops)
    other = ProviderDatabase(manager, shared_schema, "review-provider", "two", "admin", "tenant-one", (), ops)
    reader = ProviderDatabase(manager, shared_schema, "review-provider", "two", "bob", "tenant-one", ("role-a",), ())
    manager._provider_storage_explicit_init = True
    await other.initialize(register_empty_instance=True)
    await reader.initialize()
    manager._provider_storage_explicit_init = False
    try:
        await writer.create("library", {"id": "a", "title": "granted in one"})
        await other.create("library", {"id": "a", "title": "private in two"})
        await writer.create("grants", {"document_id": "a", "role_id": "role-a"})
        assert (await reader.query("library"))["total"] == 0
        assert await reader.get("library", "a") is None
        await other.create("grants", {"document_id": "a", "role_id": "role-a"})
        assert (await reader.query("library"))["total"] == 1
        assert (await reader.get("library", "a"))["title"] == "private in two"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_management_child_access_preserves_owner_and_tenant_parent_scope(tmp_path):
    root = tmp_path / "parent-scopes"
    root.mkdir()
    (root / "dbschema.json").write_text(json.dumps({
        "format_version": 1, "schema_version": 1, "provider_type": "parent_scope_demo",
        "models": "models.py", "resources": [
            {"name": "owner_docs", "table": "owner_docs", "scope": "owner",
             "owner_field": "owner_id", "tenant_field": "tenant_id",
             "operations": {"read": "docs.read", "create": "docs.write"}},
            {"name": "owner_links", "table": "owner_links", "scope": "shared",
             "tenant_field": "tenant_id", "parent": {"resource": "owner_docs", "field": "doc_id"},
             "operations": {"read": "links.read", "create": "links.create"},
             "manager_operations": ["links.manage"], "read_manager_operations": ["links.manage"],
             "management_operations": ["links.manage"], "management_fields": ["id", "doc_id"]},
            {"name": "tenant_docs", "table": "tenant_docs", "scope": "shared",
             "tenant_field": "tenant_id", "operations": {"read": "docs.read", "create": "docs.write"}},
            {"name": "tenant_links", "table": "tenant_links", "scope": "shared",
             "tenant_field": "tenant_id", "parent": {"resource": "tenant_docs", "field": "doc_id"},
             "operations": {"read": "links.read", "create": "links.create"},
             "manager_operations": ["links.manage"], "read_manager_operations": ["links.manage"],
             "management_operations": ["links.manage"], "management_fields": ["id", "doc_id"]},
        ],
    }), encoding="utf8")
    (root / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String\n"
        "m=MetaData()\n"
        "TABLES={"
        "'owner_docs':Table('owner_docs',m,Column('id',String(64),primary_key=True),Column('owner_id',String(64)),Column('tenant_id',String(64))),"
        "'owner_links':Table('owner_links',m,Column('id',String(64),primary_key=True),Column('doc_id',String(64)),Column('tenant_id',String(64))),"
        "'tenant_docs':Table('tenant_docs',m,Column('id',String(64),primary_key=True),Column('tenant_id',String(64))),"
        "'tenant_links':Table('tenant_links',m,Column('id',String(64),primary_key=True),Column('doc_id',String(64)),Column('tenant_id',String(64)))}\n",
        encoding="utf8",
    )
    schema = load_provider_schema(root)
    manager = DatabaseManager()
    await manager.initialize(DatabaseConfig(db_type="sqlite", sqlite_path=str(tmp_path / "core.db")))
    manager._provider_storage_explicit_init = True
    owner_writer = ProviderDatabase(manager, schema, "parent_scope_demo", "one", "alice", "tenant-a",
                                    allowed_operations=("docs.read", "docs.write", "links.read", "links.create"))
    await owner_writer.initialize()
    await owner_writer.create("owner_docs", {"id": "owned"})
    await owner_writer.create("owner_links", {"id": "owner-link", "doc_id": "owned"})
    tenant_writer = ProviderDatabase(manager, schema, "parent_scope_demo", "one", "alice", "tenant-a",
                                     allowed_operations=("docs.read", "docs.write", "links.read", "links.create"))
    await tenant_writer.initialize()
    await tenant_writer.create("tenant_docs", {"id": "tenant-doc"})
    await tenant_writer.create("tenant_links", {"id": "tenant-link", "doc_id": "tenant-doc"})
    manager._provider_storage_explicit_init = False
    owner_manager = ProviderDatabase(manager, schema, "parent_scope_demo", "one", "bob", "tenant-a",
                                     allowed_operations=("links.manage",))
    tenant_manager = ProviderDatabase(manager, schema, "parent_scope_demo", "one", "alice", "tenant-b",
                                      allowed_operations=("links.manage",))
    await owner_manager.initialize()
    await tenant_manager.initialize()
    try:
        assert (await owner_manager.query("owner_links"))["total"] == 0
        with pytest.raises(PermissionError):
            await owner_manager.create("owner_links", {"id": "cross-owner", "doc_id": "owned"})
        assert (await tenant_manager.query("tenant_links"))["total"] == 0
        with pytest.raises(PermissionError):
            await tenant_manager.create("tenant_links", {"id": "cross-tenant", "doc_id": "tenant-doc"})
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_provider_instance_migration_gate_is_independent_across_cache_restart_and_failure(
    tmp_path, reviewed_schema,
):
    manager, first = await _database(
        tmp_path, reviewed_schema, instance="one", operations=("docs.read", "docs.write"),
    )
    second = ProviderDatabase(manager, reviewed_schema, "review-provider", "two", "alice", "tenant-one",
                              allowed_operations=("docs.read", "docs.write"))
    try:
        with pytest.raises(Exception, match="migration is required"):
            await first.initialize(require_migration=True)
        from app.atlasclaw.core.provider_storage import _instance_state_key
        async with manager.engine.connect() as connection:
            status = (await connection.execute(text(
                "SELECT status FROM atlasclaw_provider_schema_state "
                "WHERE provider_type='review-provider' AND instance_namespace=:key"
            ), {"key": _instance_state_key("one")})).scalar_one()
        assert status == "migration_required"
        await first.initialize(allow_migration_required=True)
        with pytest.raises(Exception, match="migration is required"):
            await first.initialize()

        manager._provider_storage_explicit_init = True
        await second.initialize(register_empty_instance=True)
        manager._provider_storage_explicit_init = False
        await second.create("documents", {"id": "instance-two", "title": "ready"})
        await manager.engine.dispose()
        second_after_restart = ProviderDatabase(
            manager, reviewed_schema, "review-provider", "two", "alice", "tenant-one",
            allowed_operations=("docs.read", "docs.write"),
        )
        await second_after_restart.initialize()
        assert (await second_after_restart.get("documents", "instance-two"))["title"] == "ready"
        with pytest.raises(Exception, match="migration is required"):
            await first.initialize()

        from app.atlasclaw.core.provider_storage import _instance_state_key
        async with manager.engine.begin() as connection:
            await connection.execute(text(
                "UPDATE atlasclaw_provider_schema_state SET status='failed' "
                "WHERE provider_type='review-provider' AND instance_namespace=:key"
            ), {"key": _instance_state_key("two")})
        with pytest.raises(Exception, match="not verified and activated|migration is required"):
            await second_after_restart.initialize()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_declared_foreign_key_resolves_after_physical_table_prefix(tmp_path, reviewed_schema):
    model_path = tmp_path / "models.py"
    with model_path.open("a", encoding="utf8") as stream:
        stream.write("from sqlalchemy import ForeignKey\nTABLES['attachments']=Table('attachments',m,Column('id',String(64),primary_key=True),Column('document_id',String(64),ForeignKey('documents.id'),nullable=False))\n")
    manifest_path = tmp_path / "dbschema.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    manifest["resources"].append({
        "name": "attachments", "table": "attachments", "scope": "owner",
        "parent": {"resource": "documents", "field": "document_id"},
        "operations": {"read": "docs.read", "create": "docs.write", "update": "docs.write", "delete": "docs.delete"},
        "sortable": ["id"],
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf8")
    schema = load_provider_schema(tmp_path)
    manager, db = await _database(tmp_path, schema, operations=("docs.read", "docs.write"))
    try:
        await db.create("documents", {"id": "a", "title": "parent"})
        await db.create("attachments", {"id": "child", "document_id": "a"})
        assert (await db.get("attachments", "child"))["document_id"] == "a"
        other = ProviderDatabase(manager, schema, "review-provider", "one", "bob", "tenant-one", (), ("docs.read", "docs.write"))
        await other.initialize()
        assert await other.get("attachments", "child") is None
        with pytest.raises((PermissionError, KeyError)):
            await other.create("attachments", {"id": "bad-child", "document_id": "a"})
        administrator = ProviderDatabase(
            manager, schema, "review-provider", "one", "admin", "tenant-one",
            (), ("docs.read", "docs.write"), is_admin=True,
        )
        await administrator.initialize()
        assert await administrator.get("attachments", "child") is None
        assert {fk.target_fullname for fk in schema.tables["attachments"].foreign_keys} == {"documents.id"}
        await other.create("documents", {"id": "b", "title": "other owner's parent"})
        with pytest.raises((PermissionError, KeyError)):
            await db.compare_and_update("attachments", "child", {"document_id": "a"}, {"document_id": "b"})
        assert (await db.get("attachments", "child"))["document_id"] == "a"
    finally:
        await manager.close()
