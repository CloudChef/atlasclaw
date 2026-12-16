from __future__ import annotations

import json

import pytest
import pytest_asyncio
from sqlalchemy import Column, Integer, MetaData, String, Table
from sqlalchemy.exc import OperationalError
from app.atlasclaw.db.database import DatabaseConfig, init_database

from app.atlasclaw.core.provider_storage import (
    ProviderDatabase,
    ProviderStorageConflict,
    ProviderSchemaError,
    load_provider_schema,
    has_legacy_sources,
    resolve_storage_namespace_aliases,
    verify_http_capability,
    _provider_initializer_connection,
    _is_provider_storage_conflict,
)


def test_provider_storage_conflict_detection_is_limited_to_known_contention() -> None:
    sqlite_orig = type("SQLiteError", (), {"args": (517, "busy"), "sqlite_errorcode": 517})()
    mysql_orig = type("MySQLError", (), {"args": (1213, "deadlock"), "sqlstate": "40001"})()
    other_orig = type("OtherError", (), {"args": (1, "no such table"), "sqlite_errorcode": 1})()
    assert _is_provider_storage_conflict(OperationalError("UPDATE", {}, sqlite_orig), "sqlite")
    assert _is_provider_storage_conflict(OperationalError("UPDATE", {}, mysql_orig), "mysql")
    assert not _is_provider_storage_conflict(
        OperationalError("UPDATE database is locked", {}, other_orig), "sqlite"
    )
    assert issubclass(ProviderStorageConflict, RuntimeError)


@pytest_asyncio.fixture
async def db_manager(tmp_path):
    manager = await init_database(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    yield manager
    await manager.close()


def test_manifest_rejects_absolute_models_path(tmp_path):
    (tmp_path / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"/tmp/models.py","resources":[]}', encoding="utf-8"
    )
    with pytest.raises(ProviderSchemaError):
        load_provider_schema(tmp_path)


def test_provider_schema_fingerprint_ignores_formatting_and_line_endings(tmp_path):
    root = tmp_path / "fingerprint"
    root.mkdir()
    manifest = {"format_version": 1, "schema_version": 1, "provider_type": "fingerprint",
                "models": "models.py", "resources": [{"name": "items", "table": "items",
                "scope": "shared", "operations": {"read": "items.read"}}]}
    model = ("from sqlalchemy import MetaData, Table, Column, String\n"
             "metadata = MetaData()\n"
             "TABLES = {'items': Table('items', metadata, Column('id', String(64), primary_key=True))}\n")
    manifest_path = root / "dbschema.json"
    model_path = root / "models.py"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    model_path.write_bytes(model.replace("\n", "\r\n").encode("utf-8"))
    first = load_provider_schema(root).fingerprint

    manifest_path.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
    model_path.write_text(model, encoding="utf-8")
    second = load_provider_schema(root).fingerprint
    assert first == second

    model_path.write_text(model.replace("String(64)", "String(128)"), encoding="utf-8")
    assert load_provider_schema(root).fingerprint != first


@pytest.mark.asyncio
async def test_provider_database_crud_transaction_and_pagination(db_manager, tmp_path):
    root = tmp_path / "demo"
    root.mkdir()
    (root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"models.py","resources":[{"name":"items","table":"items",'
        '"scope":"owner","owner_field":"owner_id","tenant_field":"tenant_id",'
        '"operations":{"read":"items.read","create":"items.create",'
        '"update":"items.update","delete":"items.delete"},'
        '"filters":["eq","contains","any_of"],"sortable":["id"]}]}', encoding="utf-8"
    )
    (root / "models.py").write_text(
        "from sqlalchemy import MetaData, Table, Column, Integer, String\n"
        "metadata=MetaData()\n"
        "TABLES={'items': Table('items', metadata, Column('id', Integer, primary_key=True),"
        "Column('owner_id', String(64), nullable=False), Column('tenant_id', String(64),"
        "nullable=False), Column('name', String(64), nullable=False))}\n",
        encoding="utf-8",
    )
    schema = load_provider_schema(root)
    db = ProviderDatabase(db_manager, schema, "demo", "default", "alice", "default",
                          allowed_operations=("items.read", "items.create", "items.update", "items.delete"))
    await db.initialize()
    await db.create("items", {"id": 1, "name": "a"})
    await db.create("items", {"id": 2, "name": "b"})
    page = await db.query("items", page=1, page_size=1, order_by=[("id", "asc")])
    assert page["total"] == 2
    assert page["items"][0]["owner_id"] == "alice"
    assert (await db.query("items", {"$search": {"any_of": [
        {"name": {"contains": "b"}}, {"name": {"contains": "a"}}
    ]}}))["total"] == 2
    with pytest.raises(ValueError):
        await db.update("items", 1, {"owner_id": "bob"})
    with pytest.raises(RuntimeError):
        async with db.transaction() as tx:
            await tx.update("items", 1, {"name": "changed"})
            raise RuntimeError("rollback")
    assert (await db.get("items", 1))["name"] == "a"


def test_instance_namespace_keeps_case_sensitive_instance_ids():
    from app.atlasclaw.core.provider_storage import _safe_namespace

    assert _safe_namespace("Prod") != _safe_namespace("prod")


@pytest.mark.asyncio
async def test_mysql_initializer_uses_database_lock_and_releases_it():
    from app.atlasclaw.core.provider_storage import ProviderStorageError

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class Connection:
        def __init__(self, results):
            self.results = iter(results)
            self.statements = []
            self.events = []

        async def execute(self, statement, params):
            self.statements.append((str(statement), params))
            self.events.append("GET_LOCK" if "GET_LOCK" in str(statement) else "RELEASE_LOCK")
            return Result(next(self.results))

        async def commit(self):
            self.events.append("commit")

        async def invalidate(self):
            self.events.append("invalidate")

        def begin(self):
            return Transaction(self)

    class Transaction:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            self.connection.events.append("transaction_begin")
            return self.connection

        async def __aexit__(self, exc_type, *_args):
            self.connection.events.append("transaction_rollback" if exc_type else "transaction_commit")
            return False

    class ConnectionContext:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            return self.connection

        async def __aexit__(self, *_args):
            self.connection.events.append("connection_close")
            return False

    class Engine:
        dialect = type("Dialect", (), {"name": "mysql"})()

        def __init__(self, results):
            self.connection = Connection(results)

        def begin(self):
            return Transaction(self.connection)

        def connect(self):
            return ConnectionContext(self.connection)

    engine = Engine([1, 1])
    async with _provider_initializer_connection(engine, "audit-report", acquire_mysql_lock=True):
        pass
    assert ["GET_LOCK" in item[0] for item in engine.connection.statements] == [True, False]
    assert engine.connection.statements[0][1]["timeout_seconds"] == 30
    assert engine.connection.events == [
        "GET_LOCK", "commit", "transaction_begin", "transaction_commit",
        "RELEASE_LOCK", "commit", "connection_close",
    ]

    rolled_back = Engine([1, 1])
    with pytest.raises(RuntimeError, match="initializer failure"):
        async with _provider_initializer_connection(rolled_back, "audit-report", acquire_mysql_lock=True):
            raise RuntimeError("initializer failure")
    assert rolled_back.connection.events == [
        "GET_LOCK", "commit", "transaction_begin", "transaction_rollback",
        "RELEASE_LOCK", "commit", "connection_close",
    ]

    release_failed = Engine([1, 0])
    with pytest.raises(ProviderStorageError, match="release provider schema initialization lock"):
        async with _provider_initializer_connection(release_failed, "audit-report", acquire_mysql_lock=True):
            pass
    assert release_failed.connection.events == [
        "GET_LOCK", "commit", "transaction_begin", "transaction_commit",
        "RELEASE_LOCK", "invalidate", "connection_close",
    ]

    denied = Engine([0])
    with pytest.raises(ProviderStorageError, match="initialization lock"):
        async with _provider_initializer_connection(denied, "audit-report", acquire_mysql_lock=True):
            pytest.fail("lock denial must not enter initializer transaction body")
    assert len(denied.connection.statements) == 1

    verify_only = Engine([])
    async with _provider_initializer_connection(verify_only, "audit-report", acquire_mysql_lock=False):
        pass
    assert verify_only.connection.statements == []
    assert verify_only.connection.events == ["transaction_begin", "transaction_commit"]


@pytest.mark.asyncio
async def test_declared_additive_add_column_upgrade(db_manager, tmp_path):
    root = tmp_path / "upgrade"
    root.mkdir()
    manifest = {
        "format_version": 1, "schema_version": 1, "provider_type": "upgrade_demo",
        "models": "models.py", "resources": [{"name": "items", "table": "items",
            "scope": "owner", "owner_field": "owner_id", "operations": {
                "read": "items.read", "create": "items.write", "update": "items.write", "delete": "items.write"}}],
    }
    model = ("from sqlalchemy import MetaData,Table,Column,Integer,String\n"
             "m=MetaData()\nTABLES={'items':Table('items',m,Column('id',Integer,primary_key=True),"
             "Column('owner_id',String(64),nullable=False))}\n")
    (root / "dbschema.json").write_text(json.dumps(manifest), encoding="utf8")
    (root / "models.py").write_text(model, encoding="utf8")
    first_schema = load_provider_schema(root)
    first = ProviderDatabase(db_manager, first_schema, "upgrade_demo", "one", "owner",
                             allowed_operations=("items.read", "items.write"))
    await first.initialize()

    manifest["schema_version"] = 2
    manifest["migrations"] = [{"from_version": 1, "to_version": 2, "operations": [
        {"op": "add_column", "resource": "items", "column": "description"}]}]
    upgraded_model = model.replace("Column('owner_id',String(64),nullable=False)",
                                   "Column('owner_id',String(64),nullable=False),Column('description',String(128),nullable=True)")
    (root / "dbschema.json").write_text(json.dumps(manifest), encoding="utf8")
    (root / "models.py").write_text(upgraded_model, encoding="utf8")
    second_schema = load_provider_schema(root)
    second = ProviderDatabase(db_manager, second_schema, "upgrade_demo", "one", "owner",
                              allowed_operations=("items.read", "items.write"))
    await second.initialize()
    assert await second.create("items", {"id": 2, "description": "added"}) == {
        "id": 2, "owner_id": "owner", "description": "added", "instance_namespace": second.namespace_for("items")
    }

    # Step 2 -> 3: additive create_table + create_index migration
    manifest["schema_version"] = 3
    manifest["resources"].append({
        "name": "report_audit",
        "table": "report_audit",
        "scope": "tenant",
        "tenant_field": "tenant_id",
        "operations": {
            "read": "audit.view",
            "create": "@provider_user",
            "update": "audit.view",
            "delete": "audit.view",
        },
        "sortable": ["created_at", "id"],
    })
    manifest["migrations"].append({
        "from_version": 2,
        "to_version": 3,
        "operations": [
            {"op": "create_table", "resource": "report_audit"},
            {"op": "create_index", "resource": "report_audit", "name": "ix_report_audit_created", "columns": ["created_at"]},
        ],
    })
    third_model = (
        upgraded_model.rstrip()
        + "\nTABLES['report_audit']=Table('report_audit',m,"
          "Column('id',String(64),primary_key=True),"
          "Column('tenant_id',String(64),nullable=False),"
          "Column('action',String(64),nullable=False),"
          "Column('created_at',String(64),nullable=False))\n"
    )
    (root / "dbschema.json").write_text(json.dumps(manifest), encoding="utf8")
    (root / "models.py").write_text(third_model, encoding="utf8")
    third_schema = load_provider_schema(root)
    writer = ProviderDatabase(db_manager, third_schema, "upgrade_demo", "one", "normal_user", "tenant-1",
                              allowed_operations=("@provider_user",))
    await writer.initialize()
    await writer.create("report_audit", {"id": "ev-1", "action": "document.upload", "created_at": "2026-12-16T04:00:00Z"})
    with pytest.raises(PermissionError):
        await writer.query("report_audit")

    admin_reader = ProviderDatabase(db_manager, third_schema, "upgrade_demo", "one", "admin_user", "tenant-1",
                                    is_admin=True)
    await admin_reader.initialize(verify_only=True)
    queried = await admin_reader.query("report_audit")
    assert queried["total"] == 1
    assert queried["items"][0]["id"] == "ev-1"
    assert queried["items"][0]["action"] == "document.upload"


@pytest.mark.asyncio
async def test_shared_alias_isolated_without_trusted_group_and_table_metadata_is_preserved(db_manager, tmp_path):
    root = tmp_path / "alias"
    root.mkdir()
    (root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"alias_demo",'
        '"models":"models.py","legacy_sources":[{"config_key":"standards_dir",'
        '"file":"library.db","host_root":"shared_data_dir","namespace_alias":"library"}],"resources":['
        '{"name":"documents","table":"documents","scope":"shared",'
        '"namespace_alias":"library","operations":{"read":"docs.read"}},'
        '{"name":"attachments","table":"attachments","scope":"shared",'
        '"operations":{"read":"docs.read"}}]}', encoding="utf8"
    )
    (root / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,String,ForeignKey\n"
        "m=MetaData()\n"
        "TABLES={'documents':Table('documents',m,Column('id',String(64),primary_key=True)),"
        "'attachments':Table('attachments',m,Column('id',String(64),primary_key=True),"
        "Column('document_id',String(64),ForeignKey('documents.id')))}\n", encoding="utf8"
    )
    schema = load_provider_schema(root)
    source_attachment = schema.tables["attachments"]
    original_fk_count = len(source_attachment.foreign_keys)
    first = ProviderDatabase(db_manager, schema, "alias_demo", "one", "user")
    second = ProviderDatabase(db_manager, schema, "alias_demo", "two", "user")
    assert first.namespace_for("documents") != second.namespace_for("documents")
    group_one = ProviderDatabase(db_manager, schema, "alias_demo", "one", "user",
                                 namespace_aliases={"library": "group-1"})
    group_two = ProviderDatabase(db_manager, schema, "alias_demo", "two", "user",
                                 namespace_aliases={"library": "group-1"})
    group_other = ProviderDatabase(db_manager, schema, "alias_demo", "three", "user",
                                   namespace_aliases={"library": "group-2"})
    assert group_one.namespace_for("documents") == group_two.namespace_for("documents")
    assert group_one.namespace_for("documents") != group_other.namespace_for("documents")
    root_a = tmp_path / "standards-a"
    root_b = tmp_path / "standards-b"
    roots_a = resolve_storage_namespace_aliases(schema, {"standards_dir": str(root_a)},
                                                workspace=tmp_path, provider_type="alias_demo")
    roots_a_again = resolve_storage_namespace_aliases(schema, {"standards_dir": str(root_a)},
                                                      workspace=tmp_path, provider_type="alias_demo")
    roots_b = resolve_storage_namespace_aliases(schema, {"standards_dir": str(root_b)},
                                                workspace=tmp_path, provider_type="alias_demo")
    assert roots_a == roots_a_again and roots_a["library"] != roots_b["library"]
    await first.initialize()
    db_manager._provider_storage_explicit_init = True
    await second.initialize(register_empty_instance=True)
    await group_two.initialize(register_empty_instance=True)
    await group_other.initialize(register_empty_instance=True)
    db_manager._provider_storage_explicit_init = False
    assert len(source_attachment.foreign_keys) == original_fk_count == 1
def test_http_storage_capability_is_actor_and_action_bound(tmp_path):
    root = tmp_path / "capability"
    root.mkdir()
    (root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"demo",'
        '"models":"models.py","resources":[{"name":"items","table":"items",'
        '"scope":"owner","owner_field":"owner_id","operations":{"read":"items.read",'
        '"create":"items.create","update":"items.update","delete":"items.delete"}}]}', encoding="utf8"
    )
    (root / "models.py").write_text(
        "from sqlalchemy import MetaData,Table,Column,Integer,String\n"
        "m=MetaData()\nTABLES={'items':Table('items',m,Column('id',Integer,primary_key=True),Column('owner_id',String(64)))}\n",
        encoding="utf8",
    )
    database = ProviderDatabase(None, load_provider_schema(root), "demo", "one", "user-1",
                                allowed_operations=("items.read", "items.create"))
    token = database.issue_http_capability("items", ("read",))
    assert verify_http_capability(token, user_id="user-1", provider_type="demo", instance="one", resource="items", action="read")
    assert not verify_http_capability(token, user_id="user-2", provider_type="demo", instance="one", resource="items", action="read")
    assert not verify_http_capability(token, user_id="user-1", provider_type="demo", instance="two", resource="items", action="read")
    assert not verify_http_capability(token, user_id="user-1", provider_type="demo", instance="one", resource="items", action="delete")


@pytest.mark.asyncio
async def test_legacy_source_gate_only_blocks_new_unactivated_schema(db_manager, tmp_path):
    root = tmp_path / "legacy_gate"
    source_root = tmp_path / "configured-standards"
    root.mkdir()
    source_root.mkdir()
    (source_root / "library.db").write_bytes(b"legacy")
    (root / "dbschema.json").write_text(
        '{"format_version":1,"schema_version":1,"provider_type":"legacy_gate",'
        '"models":"models.py","legacy_sources":[{"config_key":"standards_dir",'
        '"file":"library.db","host_root":"shared_data_dir"}],"resources":[]}', encoding="utf8"
    )
    (root / "models.py").write_text("TABLES={}\n", encoding="utf8")
    schema = load_provider_schema(root)
    assert has_legacy_sources(schema, {"default": {"standards_dir": str(source_root)}})
    db = ProviderDatabase(db_manager, schema, "legacy_gate", "default", "initializer")
    await db.initialize(gate_new_schema=True, allow_migration_required=True)
    with pytest.raises(Exception, match="not verified and activated"):
        await db.initialize(verify_only=True)
    await db.initialize(verify_only=True, allow_migration_required=True)
    with pytest.raises(Exception, match="migration is required"):
        await db.initialize()
    async with db_manager.engine.begin() as connection:
        from sqlalchemy import text
        from app.atlasclaw.core.provider_storage import _instance_state_key
        await connection.execute(text(
            "UPDATE atlasclaw_provider_schema_state SET status='ready' "
            "WHERE provider_type='legacy_gate' AND instance_namespace IN ('_schema', :instance_key)"
        ), {"instance_key": _instance_state_key("default")})
    await db.initialize(gate_new_schema=True)
    await db.initialize(verify_only=True)
