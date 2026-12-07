import asyncio
import sqlite3
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest
from sqlalchemy import Column, MetaData, String, Table, select

from app.atlasclaw.core.provider_storage import ProviderDatabase, ProviderSchema, ResourcePolicy
from app.atlasclaw.db.database import DatabaseConfig, init_database
from scripts.provider_db_migrate import (
    AtomicCoreDestination,
    DestinationConflict,
    IdentityDirectory,
    LegacyMapping,
    LegacyProviderImporter,
    MigrationBlocked,
    SQLiteLegacySource,
    _build_identity_directory,
    _validate_prior_source_verification,
    canonical_hash,
    main,
)


@pytest.mark.parametrize("payload, expected_type", [
    ({"database": {"type": "sqlite", "sqlite": {"path": "db.sqlite"}, "mysql": None}}, "sqlite"),
    ({"database": {"type": "mysql", "sqlite": None, "mysql": {"host": "db"}}}, "mysql"),
])
def test_database_config_accepts_none_inactive_branch(payload, expected_type):
    config = DatabaseConfig.from_config(payload)
    assert config.db_type == expected_type


def test_role_normalization_maps_supported_legacy_markers_without_alias_escalation(tmp_path):
    source = tmp_path / "roles.db"
    with sqlite3.connect(source) as connection:
        connection.execute("create table grants (document_id text, role_id text)")
        connection.executemany("insert into grants values (?, ?)", [
            ("one", "all"), ("two", "legacy-reviewer"),
        ])
    mapping = LegacyMapping(
        resource="grants", table="grants", target="grants", key=("document_id", "role_id"),
        identity_fields=("role_id",), column_map={"document_id": "document_id", "role_id": "role_id"},
    )
    identities = IdentityDirectory(
        roles={"role-1", "legacy-reviewer"}, role_aliases={"legacy-reviewer": "role-1"},
        all_roles_value="EVERYONE",
    )
    importer = LegacyProviderImporter(SQLiteLegacySource("legacy:roles", source, "default"),
                                      (mapping,), None, identities)
    rows = importer._rows(mapping)
    assert importer._values(mapping, rows[0], "one|all")["role_id"] == "EVERYONE"
    assert importer._values(mapping, rows[1], "two|legacy-reviewer")["role_id"] == "role-1"

    identities.ambiguous_role_aliases.add("all")
    with pytest.raises(MigrationBlocked, match="ambiguous role identity"):
        importer._validate_identity(mapping, rows[0])


def test_user_alias_candidates_preserve_ids_and_mark_duplicate_names_ambiguous():
    identities = _build_identity_directory([
        ("stable-id", "legacy-name"),
        ("same-id-and-name", "same-id-and-name"),
        ("first-auth", "shared-name"),
        ("second-auth", "shared-name"),
    ], [])

    assert identities.user_aliases["stable-id"] == "stable-id"
    assert identities.user_aliases["legacy-name"] == "stable-id"
    assert identities.user_aliases["same-id-and-name"] == "same-id-and-name"
    assert "shared-name" in identities.ambiguous_user_aliases
    assert "shared-name" not in identities.user_aliases


def _source(tmp_path, rows):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute("create table documents (id text primary key, owner_id text, body text)")
    connection.executemany("insert into documents values (?, ?, ?)", rows)
    connection.commit()
    connection.close()
    return path


def _cli_provider_root(tmp_path):
    provider_root = tmp_path / "provider"
    provider_root.mkdir()
    (provider_root / "models.py").write_text(
        "from sqlalchemy import Column, MetaData, String, Table\n"
        "metadata = MetaData()\n"
        "documents = Table('documents', metadata, Column('id', String(64), primary_key=True), "
        "Column('owner_id', String(64), nullable=False), Column('body', String(128), nullable=False))\n"
        "TABLES = {'documents': documents}\n",
        encoding="utf-8",
    )
    (provider_root / "dbschema.json").write_text(json.dumps({
        "format_version": 1,
        "schema_version": 1,
        "provider_type": "audit-report",
        "models": "models.py",
        "resources": [{
            "name": "documents", "table": "documents", "scope": "owner",
            "owner_field": "owner_id", "operations": {},
        }],
        "legacy_mappings": [{
            "resource": "documents", "table": "documents", "target": "documents",
            "key": ["id"], "identity_fields": ["owner_id"],
            "column_map": {"id": "id", "owner_id": "owner_id", "body": "body"},
        }],
    }), encoding="utf-8")
    return provider_root


def _cli_source_manifest(tmp_path, owner_id):
    snapshot_dir = tmp_path / "snapshots"
    snapshot_dir.mkdir()
    source = snapshot_dir / "legacy.db"
    with sqlite3.connect(source) as connection:
        connection.execute("create table documents (id text, owner_id text, body text)")
        connection.execute("insert into documents values ('doc-a', ?, 'body')", (owner_id,))
    manifest = snapshot_dir / "manifest.json"
    manifest.write_text(json.dumps({"instance": "default", "files": [{
        "source": "/legacy/source.db", "local": source.name,
    }]}), encoding="utf-8")
    return manifest


@pytest.mark.parametrize("source_result", [{}, {"documents": None},
                                               {"documents": {"missing": 0}},
                                               {"documents": {"missing": 1, "mismatched": 0}}])
def test_bootstrap_rejects_malformed_or_incomplete_prior_source_proof(source_result):
    verification = {
        "verification_failed": False,
        "verification": {"legacy:report.db": source_result},
        "destination_counts": {"documents": 0},
    }
    with pytest.raises(MigrationBlocked):
        _validate_prior_source_verification(verification, {"legacy:report.db"}, {"documents"})


@pytest.mark.asyncio
async def test_core_ledger_import_survives_interruption_and_verifies_exactly(tmp_path):
    manager = await init_database(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    try:
        source_path = _source(tmp_path, [
            ("doc-a", "legacy-admin", "first"),
            ("doc-b", "legacy-admin", "second"),
        ])
        metadata = MetaData()
        table = Table(
            "documents", metadata,
            Column("id", String(64), primary_key=True),
            Column("owner_id", String(64), nullable=False),
            Column("body", String(128), nullable=False),
        )
        policy = ResourcePolicy("documents", "documents", "owner", {}, owner_field="owner_id")
        schema = ProviderSchema(
            "audit-report", 1, 1, Path("models.py"), {"documents": policy},
            {"documents": table}, legacy_mappings=({"resource": "documents"},), fingerprint="a" * 64,
        )
        database = ProviderDatabase(manager, schema, "audit-report", "default", "offline", is_admin=True)
        manager._provider_storage_explicit_init = True
        await database.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        destination = AtomicCoreDestination(manager, database, "audit-report", "default")
        await destination.initialize()
        mapping = LegacyMapping(
            resource="documents", table="documents", target="documents",
            key=("id",), identity_fields=("owner_id",),
            column_map={"id": "id", "owner_id": "owner_id", "body": "body"},
        )
        importer = LegacyProviderImporter(
            SQLiteLegacySource("legacy:one", source_path, "default"), (mapping,), destination,
            IdentityDirectory(users={"core-user-id"}, user_aliases={
                "core-user-id": "core-user-id", "legacy-admin": "core-user-id",
            }),
        )

        with pytest.raises(RuntimeError, match="interrupt"):
            await importer.migrate_async(fail_after=1)
        first = await destination.all("documents")
        assert len(first) == 1
        assert first[0]["owner_id"] == "core-user-id"

        resumed = await importer.migrate_async()
        assert resumed.imported == 1
        assert resumed.skipped == 1
        assert len(resumed.hashes) == 2
        assert await importer.verify_async() == {"documents": {"missing": 0, "mismatched": 0}}
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_unknown_live_owner_blocks_before_destination_write(tmp_path):
    manager = await init_database(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    try:
        source_path = _source(tmp_path, [("doc-a", "deleted-user", "body")])
        table = Table(
            "documents", MetaData(),
            Column("id", String(64), primary_key=True),
            Column("owner_id", String(64), nullable=False),
            Column("body", String(128), nullable=False),
        )
        policy = ResourcePolicy("documents", "documents", "owner", {}, owner_field="owner_id")
        schema = ProviderSchema(
            "audit-report", 1, 1, Path("models.py"), {"documents": policy},
            {"documents": table}, legacy_mappings=({"resource": "documents"},), fingerprint="b" * 64,
        )
        database = ProviderDatabase(manager, schema, "audit-report", "default", "offline", is_admin=True)
        manager._provider_storage_explicit_init = True
        await database.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        destination = AtomicCoreDestination(manager, database, "audit-report", "default")
        await destination.initialize()
        importer = LegacyProviderImporter(
            SQLiteLegacySource("legacy:one", source_path, "default"),
            (LegacyMapping(
                resource="documents", table="documents", target="documents",
                identity_fields=("owner_id",),
                column_map={"id": "id", "owner_id": "owner_id", "body": "body"},
            ),),
            destination, IdentityDirectory(users={"known"}),
        )

        with pytest.raises(MigrationBlocked, match="deleted-user"):
            await importer.migrate_async()
        assert await destination.all("documents") == []
    finally:
        await manager.close()


def test_cli_blocks_username_that_collides_with_another_users_stable_id(tmp_path):
    from app.atlasclaw.db.models import UserModel

    provider_root = _cli_provider_root(tmp_path)
    manifest = _cli_source_manifest(tmp_path, "owner-0")
    core_path = tmp_path / "core" / "core.db"
    core_path.parent.mkdir()
    async def seed_core():
        manager = await init_database(DatabaseConfig(sqlite_path=str(core_path)))
        try:
            await manager.create_tables()
            async with manager.get_session() as session:
                session.add_all([
                    UserModel(id="owner-0", username="alice", auth_type="local"),
                    UserModel(id="other-4", username="owner-0", auth_type="oidc"),
                ])
                await session.commit()
        finally:
            await manager.close()

    asyncio.run(seed_core())

    with pytest.raises(MigrationBlocked, match="ambiguous user identity 'owner-0'"):
        main([
            "--provider-root", str(provider_root), "--source-manifest", str(manifest),
            "--database", str(core_path), "--activate",
        ])

    async def verify_core():
        manager = await init_database(DatabaseConfig(sqlite_path=str(core_path)))
        try:
            async with manager.get_session() as session:
                users = (await session.execute(select(UserModel.id).order_by(UserModel.id))).scalars().all()
            assert users == ["other-4", "owner-0"]
            async with manager.engine.connect() as connection:
                provider_tables = (await connection.exec_driver_sql(
                    "select name from sqlite_master where type = 'table' and name like 'ac_%'"
                )).scalars().all()
            assert provider_tables == []
        finally:
            await manager.close()

    asyncio.run(verify_core())


@pytest.mark.asyncio
async def test_destination_edit_after_import_fails_closed(tmp_path):
    manager = await init_database(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    try:
        source_path = _source(tmp_path, [("doc-a", "legacy-admin", "original")])
        table = Table(
            "documents", MetaData(),
            Column("id", String(64), primary_key=True),
            Column("owner_id", String(64), nullable=False),
            Column("body", String(128), nullable=False),
        )
        policy = ResourcePolicy("documents", "documents", "owner", {}, owner_field="owner_id")
        schema = ProviderSchema(
            "audit-report", 1, 1, Path("models.py"), {"documents": policy},
            {"documents": table}, legacy_mappings=({"resource": "documents"},), fingerprint="c" * 64,
        )
        database = ProviderDatabase(manager, schema, "audit-report", "default", "offline", is_admin=True)
        manager._provider_storage_explicit_init = True
        await database.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        destination = AtomicCoreDestination(manager, database, "audit-report", "default")
        await destination.initialize()
        mapping = LegacyMapping(
            resource="documents", table="documents", target="documents",
            identity_fields=("owner_id",),
            column_map={"id": "id", "owner_id": "owner_id", "body": "body"},
        )
        importer = LegacyProviderImporter(
            SQLiteLegacySource("legacy:one", source_path, "default"), (mapping,), destination,
            IdentityDirectory(users={"core-user-id"}, user_aliases={"legacy-admin": "core-user-id"}),
        )
        await importer.migrate_async()
        target = database._tables["documents"]
        async with manager.engine.begin() as connection:
            await connection.execute(target.update().values(body="newer target edit"))
        with pytest.raises(DestinationConflict):
            await importer.migrate_async()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_historical_raw_ledger_key_is_reconciled_only_for_unchanged_target(tmp_path):
    source_path = tmp_path / "legacy-grants.db"
    with sqlite3.connect(source_path) as connection:
        connection.execute("create table grants (document_id text, role_id text)")
        connection.execute("insert into grants values ('doc-a', 'reviewer')")
    manager = await init_database(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    try:
        table = Table(
            "grants", MetaData(),
            Column("instance_namespace", String(128), primary_key=True),
            Column("document_id", String(64), primary_key=True),
            Column("role_id", String(64), primary_key=True),
        )
        schema = ProviderSchema(
            "audit-report", 1, 1, Path("models.py"),
            {"grants": ResourcePolicy("grants", "grants", "shared", {})},
            {"grants": table}, legacy_mappings=({"resource": "grants"},), fingerprint="d" * 64,
        )
        database = ProviderDatabase(manager, schema, "audit-report", "default", "offline", is_admin=True)
        manager._provider_storage_explicit_init = True
        await database.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        destination = AtomicCoreDestination(manager, database, "audit-report", "default")
        await destination.initialize()
        mapping = LegacyMapping(
            resource="grants", table="grants", target="grants",
            key=("document_id", "role_id"), identity_fields=("role_id",),
            column_map={"document_id": "document_id", "role_id": "role_id"},
        )
        importer = LegacyProviderImporter(
            SQLiteLegacySource("legacy:grants", source_path, "default"), (mapping,), destination,
            IdentityDirectory(roles={"role-uuid"}, role_aliases={"reviewer": "role-uuid"}),
        )
        await importer.migrate_async()
        async with manager.engine.begin() as connection:
            await connection.execute(destination.ledger.update().values(target_key="doc-a|reviewer"))

        retry = await importer.migrate_async()
        assert retry.skipped == 1
        assert await importer.verify_async() == {"grants": {"missing": 0, "mismatched": 0}}
        async with manager.engine.connect() as connection:
            ledger_key = (await connection.execute(
                destination.ledger.select().with_only_columns(destination.ledger.c.target_key)
            )).scalar_one()
        assert ledger_key == "doc-a|role-uuid"

        async with manager.engine.begin() as connection:
            await connection.execute(database._tables["grants"].update().values(role_id="edited-role"))
            await connection.execute(destination.ledger.update().values(target_key="doc-a|reviewer"))
        with pytest.raises(DestinationConflict, match="destination edit"):
            await importer.migrate_async()
    finally:
        manager._provider_storage_explicit_init = False
        await manager.close()


@pytest.mark.asyncio
async def test_historical_wildcard_duplicate_merges_only_with_canonical_ledger_proof(tmp_path):
    manager = await init_database(DatabaseConfig(sqlite_path=str(tmp_path / "core.db")))
    try:
        table = Table(
            "grants", MetaData(),
            Column("instance_namespace", String(128), primary_key=True),
            Column("document_id", String(64), primary_key=True),
            Column("role_id", String(64), primary_key=True),
            Column("source", String(64), nullable=False),
        )
        schema = ProviderSchema(
            "audit-report", 1, 1, Path("models.py"),
            {"grants": ResourcePolicy("grants", "grants", "shared", {})},
            {"grants": table}, legacy_mappings=({"resource": "grants"},), fingerprint="e" * 64,
        )
        database = ProviderDatabase(manager, schema, "audit-report", "default", "offline", is_admin=True)
        manager._provider_storage_explicit_init = True
        await database.initialize(allow_migration_required=True)
        manager._provider_storage_explicit_init = False
        destination = AtomicCoreDestination(manager, database, "audit-report", "default")
        await destination.initialize()
        mapping = LegacyMapping(
            resource="grants", table="grants", target="grants",
            key=("document_id", "role_id"), identity_fields=("role_id",),
            column_map={"document_id": "document_id", "role_id": "role_id", "source": "source"},
        )
        old_values = {"document_id": "doc-a", "role_id": "all", "source": "manual"}
        await destination.import_row(
            mapping, "doc-a|all", old_values, "legacy:old-wildcard", "doc-a|all",
            canonical_hash(old_values),
        )

        identities = IdentityDirectory(all_role_markers={"*", "all"}, all_roles_value="EVERYONE")
        legacy_source_path = tmp_path / "legacy.db"
        with sqlite3.connect(legacy_source_path) as connection:
            connection.execute("create table grants (document_id text, role_id text, source text)")
            connection.execute("insert into grants values ('doc-a', 'all', 'manual')")
        legacy_importer = LegacyProviderImporter(
            SQLiteLegacySource("legacy:old-wildcard", legacy_source_path, "default"),
            (mapping,), destination, identities,
        )
        async with manager.engine.begin() as connection:
            await connection.execute(database._tables["grants"].insert().values(
                instance_namespace=database.namespace_for("grants"),
                document_id="doc-a", role_id="EVERYONE", source="manual",
            ))
        with pytest.raises(DestinationConflict, match="lacks unchanged provenance"):
            await legacy_importer.migrate_async()

        canonical_source_path = tmp_path / "canonical.db"
        with sqlite3.connect(canonical_source_path) as connection:
            connection.execute("create table grants (document_id text, role_id text, source text)")
            connection.execute("insert into grants values ('doc-a', '*', 'manual')")
        canonical_importer = LegacyProviderImporter(
            SQLiteLegacySource("legacy:canonical-wildcard", canonical_source_path, "default"),
            (mapping,), destination, identities,
        )
        await canonical_importer.migrate_async()

        retry = await legacy_importer.migrate_async()
        assert retry.skipped == 1
        rows = await destination.all("grants")
        assert [(row["role_id"], row["source"]) for row in rows] == [("EVERYONE", "manual")]
        async with manager.engine.connect() as connection:
            keys = (await connection.execute(
                destination.ledger.select().with_only_columns(destination.ledger.c.target_key)
            )).scalars().all()
        assert keys == ["doc-a|EVERYONE", "doc-a|EVERYONE"]
    finally:
        manager._provider_storage_explicit_init = False
        await manager.close()


def test_unknown_role_grant_blocks_live_document_but_preserves_tombstone_history(tmp_path):
    path = tmp_path / "library.db"
    connection = sqlite3.connect(path)
    connection.execute("create table library_documents (id text primary key, deleted_at text)")
    connection.executemany("insert into library_documents values (?, ?)", [
        ("live-doc", None), ("deleted-doc", "2026-01-01T00:00:00"),
    ])
    connection.execute(
        "create table library_document_roles (document_id text, role_id text, granted_by text)"
    )
    connection.commit()
    connection.close()
    docs = LegacyMapping(
        "library_documents", "library_documents", "library_documents",
        identity_fields=("uploaded_by",), history_policy={"kind": "tombstone", "field": "deleted_at"},
    )
    grants = LegacyMapping(
        "library_document_roles", "library_document_roles", "library_document_roles",
        key=("document_id", "role_id"), identity_fields=("role_id", "granted_by"),
        history_policy={"kind": "parent_tombstone", "parent_resource": "library_documents",
                        "parent_field": "document_id", "parent_key": "id", "tombstone_field": "deleted_at"},
    )
    importer = LegacyProviderImporter(
        SQLiteLegacySource("library", path, "shared"), (docs, grants), None,
        IdentityDirectory(users={"known-user"}, user_aliases={"known-user": "known-user"},
                          ambiguous_user_aliases={"historical-alias"}),
    )

    with pytest.raises(MigrationBlocked, match="missing-role"):
        importer._validate_identity(grants, {
            "document_id": "live-doc", "role_id": "missing-role", "granted_by": "known-user",
        })
    historical = {
        "document_id": "deleted-doc", "role_id": "missing-role", "granted_by": "historical-alias",
    }
    importer._validate_identity(grants, historical)
    assert importer._normalize_identities(grants, historical)["granted_by"] == "historical-alias"


def test_inventory_excludes_core_backup_and_uses_stable_original_source_identity(tmp_path):
    mapping_path = tmp_path / "mapping.json"
    mapping_path.write_text(json.dumps({"resources": [{
        "resource": "documents", "table": "documents", "target": "documents",
        "key": ["id"], "column_map": {"id": "id"},
    }]}), encoding="utf-8")
    core = tmp_path / "000.db"
    with sqlite3.connect(core) as connection:
        connection.execute("create table users (id text primary key)")
        connection.execute("create table roles (id text primary key)")
        connection.execute("create table unrelated_core_data (id text)")
    connection.close()
    provider = tmp_path / "001.db"
    with sqlite3.connect(provider) as connection:
        connection.execute("create table documents (id text primary key)")
        connection.execute("insert into documents values ('doc-a')")
    connection.close()
    source_manifest = tmp_path / "manifest.json"
    source_manifest.write_text(json.dumps({"instance": "default", "files": [
        {"source": "/var/lib/atlasclaw/core.db", "local": "000.db", "core": True},
        {"source": "/var/lib/atlasclaw/providers/audit-report/reports/alice/audit.db", "local": "001.db"},
    ]}), encoding="utf-8")

    output = StringIO()
    with redirect_stdout(output):
        assert main(["--mapping", str(mapping_path), "--source-manifest", str(source_manifest), "--inventory"]) == 0
    inventory = json.loads(output.getvalue())
    stable_provider_id = "legacy:/var/lib/atlasclaw/providers/audit-report/reports/alice/audit.db"
    assert inventory[stable_provider_id] == {"documents": 1}
    assert inventory["legacy:/var/lib/atlasclaw/core.db"] == {
        "excluded_from_provider_import": True,
        "table_count": 3,
        "reason": "Core identity backup; identities are read from the configured Core database",
    }

    # Renaming a snapshot in a separate copy directory must not change its ledger identity.
    second_copy = tmp_path / "renamed-copy"
    second_copy.mkdir()
    (second_copy / "000.db").write_bytes(core.read_bytes())
    (second_copy / "renamed.db").write_bytes(provider.read_bytes())
    second_manifest = second_copy / "manifest.json"
    second_manifest.write_text(json.dumps({"instance": "default", "files": [
        {"source": "/var/lib/atlasclaw/core.db", "local": "000.db", "core": True},
        {"source": "/var/lib/atlasclaw/providers/audit-report/reports/alice/audit.db", "local": "renamed.db"},
    ]}), encoding="utf-8")
    output = StringIO()
    with redirect_stdout(output):
        assert main(["--mapping", str(mapping_path), "--source-manifest", str(second_manifest), "--inventory"]) == 0
    assert stable_provider_id in json.loads(output.getvalue())


def test_core_only_manifest_is_inventoryable_but_cannot_be_migrated(tmp_path):
    mapping_path = tmp_path / "mapping.json"
    mapping_path.write_text(json.dumps({"resources": [{
        "resource": "documents", "table": "documents", "target": "documents",
        "key": ["id"], "column_map": {"id": "id"},
    }]}), encoding="utf-8")
    with sqlite3.connect(tmp_path / "core.db") as connection:
        connection.execute("create table users (id text primary key)")
        connection.execute("create table roles (id text primary key)")
    source_manifest = tmp_path / "manifest.json"
    source_manifest.write_text(json.dumps({"instance": "default", "files": [
        {"source": "/var/lib/atlasclaw/core.db", "local": "core.db", "core": True},
    ]}), encoding="utf-8")
    output = StringIO()
    with redirect_stdout(output):
        assert main(["--mapping", str(mapping_path), "--source-manifest", str(source_manifest), "--inventory"]) == 0
    assert list(json.loads(output.getvalue())) == ["legacy:/var/lib/atlasclaw/core.db"]
    with pytest.raises(SystemExit, match="no provider legacy snapshots"):
        main(["--mapping", str(mapping_path), "--source-manifest", str(source_manifest), "--dry-run"])


@pytest.mark.parametrize("manifest", [
    {"files": [{"source": "/legacy/source.db", "local": "source.db"}]},
    {"instance": "other", "files": [{"source": "/legacy/source.db", "local": "source.db"}]},
    {"instance": "default", "files": [
        {"source": "/legacy/source.db", "local": "source.db", "instance": "other"},
    ]},
])
def test_wrong_or_missing_manifest_instance_rejected_before_database_write(tmp_path, manifest):
    mapping_path = tmp_path / "mapping.json"
    mapping_path.write_text(json.dumps({"resources": []}), encoding="utf-8")
    source_manifest = tmp_path / "manifest.json"
    source_manifest.write_text(json.dumps(manifest), encoding="utf-8")
    destination = tmp_path / "destination.db"

    with pytest.raises(SystemExit):
        main([
            "--mapping", str(mapping_path), "--source-manifest", str(source_manifest),
            "--namespace", "default", "--database", str(destination), "--dry-run",
        ])

    assert not destination.exists()


def test_mapping_preserves_legacy_display_value_in_declared_payload_field(tmp_path):
    source_path = _source(tmp_path, [("doc-a", "legacy-admin", "body")])
    mapping = LegacyMapping(
        resource="documents", table="documents", target="documents", key=("id",),
        identity_fields=("owner_id",),
        column_map={"id": "id", "owner_id": "owner_id", "body": "body"},
        payload_fields={"owner_id": "legacy_owner_display"},
    )
    importer = LegacyProviderImporter(
        SQLiteLegacySource("legacy:one", source_path, "default"), (mapping,), None,
        IdentityDirectory(users={"stable-core-id"}, user_aliases={"legacy-admin": "stable-core-id"}),
    )
    row = importer._rows(mapping)[0]
    values = importer._values(mapping, row, "doc-a")
    assert values["owner_id"] == "stable-core-id"
    assert json.loads(values["payload"]) == {"legacy_owner_display": "legacy-admin"}
