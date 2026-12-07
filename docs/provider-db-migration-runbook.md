# Provider database migration runbook

The Core command reads only SQLite source snapshots in read-only mode. Legacy
table mappings and explicit ignored-table reasons come from the registered
provider's `dbschema.json`; Core owns the import ledger and every destination
transaction. User and role rows are read from Core and never imported from a
provider database.

## Snapshot and inventory

Take source snapshots with SQLite's backup API while uploads, audits and
background jobs are quiesced. Keep the source stores and artifacts unchanged.
The source manifest must list every snapshot and its stable `local` name.
The helper is available to snapshot one input without modifying it:

```python
SQLiteLegacySource("legacy:user-admin", source_path, "default").snapshot(snapshot_path)
```

```powershell
$python = 'C:\Projects\atlas\atlasclaw\.venv\Scripts\python.exe'
$provider = 'C:\Projects\atlas\atlasclaw-providers\providers\audit-report'
$manifest = 'C:\data\provider-source-copy\manifest.json'
$verifyJson = 'C:\data\provider-source-copy\successful-prior-verification.json'

& $python scripts/provider_db_migrate.py --provider-root $provider `
  --source-manifest $manifest --inventory
& $python scripts/provider_db_migrate.py --provider-root $provider `
  --source-manifest $manifest --config atlasclaw.json --dry-run
```

Inventory includes row counts for mapped resources and every nonempty or empty
ignored table. An unlisted source table blocks the command. An ignored table
declared as expected empty also blocks if it contains rows. Dry-run validates
identities, mappings, and canonical hashes without changing the destination.

Use `--database <path>` only with an isolated SQLite copy for integration
testing. Production runs use `--config` so Core's configured SQLite or MySQL
database is selected; MySQL is initialized through Core's explicit provider
schema initializer.

Runtime and migration commands use the same path rule: relative `workspace`,
`providers_root`, and SQLite database paths are anchored to the resolved config
file directory, including a file selected by `ATLASCLAW_CONFIG`. If no config
file is selected, relative paths retain current-working-directory semantics.
Absolute paths and configured storage namespace aliases are preserved.

## Import, interruption, and verification

```powershell
& $python scripts/provider_db_migrate.py --provider-root $provider `
  --source-manifest $manifest --config atlasclaw.json
& $python scripts/provider_db_migrate.py --provider-root $provider `
  --source-manifest $manifest --config atlasclaw.json --verify
```

Each imported row and its source fingerprint, normalized target key, and
canonical hash commit together in `atlasclaw_provider_migration_ledger`. A retry
skips only a matching source hash and destination content. The importer can
repair the historical ledger-key mismatch caused by role-name-to-ID
normalization only when the old key equals that source spelling and the current
destination row still exactly matches the source hash and mapped content. It
updates ledger metadata only; it never overwrites the business row. A changed
source row or destination edit blocks the import. `--fail-after N` intentionally
interrupts after committed rows so restart handling can be exercised. Do not use
it during a live cutover.

Verification compares all mapped source rows and ledger hashes with the
destination, and rejects unexpected target rows. Activation is explicit and
available only after the full import and verification succeed:

```powershell
& $python scripts/provider_db_migrate.py --provider-root $provider `
  --source-manifest $manifest --config atlasclaw.json --activate
```

User IDs and usernames are resolved together against Core accounts. If a
legacy spelling matches more than one account (including an account ID that
equals another account's username, or a username shared across auth types),
live references block the import before provider schema or migration-ledger
initialization. A username matching its own account ID remains unambiguous.
Do not resolve an ambiguous spelling by renaming destination ownership or by
guessing which account the legacy record intended.

`--verify` is read-only and does not activate. Unknown owners and roles on live
records block migration. Historical references on tombstoned documents are
retained without rewriting them or recreating users or roles; their identity
spelling is not guessed. Live grants to unknown roles block.
The supported legacy all-role spellings are `*`, `all`, and `__all__`; they are
stored using the provider ACL's declared `all_roles_value` (default `*`). If a
spelling also identifies a real Core role, migration fails closed because its
meaning is ambiguous. Conflicting ACL marker declarations also block migration.

## Existing verified instances and new instances

The schema ledger row records physical table readiness. Each configured
provider instance has a separate readiness row, so activating one instance does
not unlock another. Startup discovers and gates configured instances
independently. To register a newly configured instance after confirming that it
has no legacy sources, use the explicit initializer:

```powershell
& $python scripts/provider_db_init.py --config atlasclaw.json `
  --provider audit-report --register-empty-instance new-instance
```

Do not use that option to activate an instance whose legacy data was migrated.
For an already migrated instance that lacks the new per-instance readiness row,
bootstrap from the immutable source inventory and the prior successful
per-source verification. This is a state-only operation: it validates the
existing Core migration ledger and does not import or compare current business
rows to stale snapshots.

```powershell
& $python scripts/provider_db_migrate.py --provider-root $provider `
  --source-manifest $manifest --prior-verification $verifyJson `
  --config atlasclaw.json --namespace default `
  --bootstrap-verified --activate
```

The command requires the inventory instance to match `--namespace`, complete
zero-mismatch verification for every declared resource, and matching immutable
ledger counts, source IDs, keys, hashes, and fingerprints. Ambiguous or incomplete
provenance fails closed. Reconcile evidence against the original source
inventory and prior verification before retrying; do not replay stale snapshots
over live writes.

## Cutover

Keep writes quiesced through import, verification, activation, and restart
checks. Preserve file, preview, and report paths; this migration moves no
artifacts. Verify document ownership, effective role grants, preview access,
and report history before reopening writes. If acceptance fails, repair forward
or preserve new destination writes; do not restore an old snapshot over newer
edits.
