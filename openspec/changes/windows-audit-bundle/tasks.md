# Tasks and review ledger

- [x] Inspect the actual Windows offline installer and identify upgrade gap.
- [x] Implement and test the atomic, additive configuration helper (Luna).
- [x] Integrate installation, implement upgrade and reproducible packaging (Luna).
- [x] Review preservation boundaries, service ownership and failure handling.
- [x] Verify fresh configuration, upgrade and repeat-run behavior on Server 2019.
- [x] Build the combined package on 12.233 and validate its contents.
- [x] Verify actual upgrade and preserved customer configuration/data.

Ruling: Keep the existing Windows offline dependency lock and wheelhouse. The
repository requirements use ranges; substituting them would break the existing
installer's exact-version dependency checks.

Ruling: Retain the current service/Python directory layout during upgrades;
moving runtime directories would invalidate existing absolute service/venv paths.

Validation on 2026-12-07: 21 focused Python tests passed. PowerShell 5.1
scripts parsed successfully. A live upgrade on 12.233 passed provider schema
verification and service health checks; seven authenticated page/API requests
returned HTTP 200. Configuration, service XML, users, roles, nine provider
business tables and existing document/legacy files matched pre-upgrade hashes.
The provider business tables on this host were empty; this is not evidence of
migrating populated legacy audit databases, which this bundle does not do.

Fresh installation configuration and repeat/resume behavior were executed in an
isolated directory on Server 2019, including ACL and custom service XML
preservation. A full clean-OS installation was not run on the existing customer
server. The ZIP writer was changed to streaming .NET compression after the
PowerShell Compress-Archive implementation exhausted WinRM session memory.

Final ZIP validation passed all entry CRC checks (1,543 entries, 710,313,781
bytes). All 615 installed application/provider payload files match the final
package. The package contains no customer config, database, workspace, credentials
or cache artifacts.
