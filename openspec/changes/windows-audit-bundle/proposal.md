# Windows AtlasClaw + audit-report bundle

Customers install and upgrade one offline package containing AtlasClaw and the
audit-report provider. The package scripts explicitly configure the provider;
Core's default configuration and opt-in loading contract remain unchanged.

## Requirements

- Fresh installation and upgrade add the missing audit-report instance and
  default document storage paths to the installation's `atlasclaw.json`.
- Existing keys, credentials, database settings, provider settings and custom
  storage paths remain unchanged. Repeating configuration is a no-op.
- Upgrade replaces application code without deleting customer documents,
  workspace, databases, roles, grants or installed runtime configuration.
- Invalid configuration or an incomplete package fails before configuration
  replacement. JSON writes are atomic and errors never include secret values.
- Upgrade checks service ownership, applies supported schema upgrades and
  confirms service health before reporting success. It does not recreate MySQL
  or silently import legacy provider databases.
- Packaging includes current Core and audit-report source, the existing offline
  dependency lock/wheels and Windows prerequisites. Customer runtime files and
  credentials must never be included.

## Scope

Windows PowerShell 5.1 / Windows Server 2019, based on the actual offline
installer in `192.168.12.233:C:\Users\Administrator\Desktop\build`.
The existing installer only supports fresh installation/resume; upgrade receives
a separate explicit entry point. Linux/Docker installer changes are outside this
Windows package change.
