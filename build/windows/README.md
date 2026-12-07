# AtlasClaw Windows Audit Report Bundle

This package combines AtlasClaw Core with the `audit-report` Provider for
Windows Server 2019 x64. It uses the deployment's pinned offline Python lock
and wheelhouse. It does not include a site configuration, credentials, database,
workspace, documents, logs, or an installed Python runtime.

## Install

Extract the ZIP, open 64-bit Windows PowerShell as Administrator, then run:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-AtlasClaw.ps1
```

Choose a target and port when needed:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-AtlasClaw.ps1 -InstallRoot 'D:\Apps\AtlasClaw' -Port 8280
```

Install preserves existing configuration and MySQL data when resuming an
interrupted installation. It merges the audit-report settings into the generated
or existing Core configuration, runs Core migrations, initializes the Provider
schema on first install, and requires a healthy service before reporting success.

## Upgrade

Extract the new package and pass its directory plus the existing install root:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Upgrade-AtlasClaw.ps1 `
  -InstallRoot 'D:\Apps\AtlasClaw' -Package 'D:\Packages\audit-report-bundle'
```

Use `-CheckOnly` to preflight the service ownership, service XML, Python
environment, package allowlist, reparse points, Provider package, and offline
dependencies without stopping the service or changing installation files.
Upgrade accepts current `atlasclaw\env` installs and legacy
`atlasclaw\runtime` Python layouts. It overlays Core source, migration and helper
scripts, and only the audit-report Provider at the configured
`providers_root\audit-report` location. It retains configuration, credentials,
custom paths, database, workspace, documents, user data, logs, service XML, and
the existing Python environment. It does not recursively delete files.
The existing Python executable and virtual environment location are retained;
offline package versions are reconciled against the bundle's Core requirements
and pinned lock using its wheelhouse.

The upgrade runs Core Alembic migrations and idempotent audit-report schema
initialization before starting the service. A failed health check is reported as
failure and the logs should be inspected before retrying.

## Build from source

Run the builder from a clean source checkout. All four roots are explicit; the
output directory must be new or empty:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\build\windows\Build-AtlasClawBundle.ps1 `
  -DependenceRoot 'D:\Desktop\build\dependence' `
  -CoreRoot 'C:\src\AtlasClaw-Core' `
  -ProvidersRoot 'C:\src\AtlasClaw-Providers' `
  -OutputRoot 'D:\build-output'
```

The result is `audit-report-bundle\` and `audit-report-bundle.zip`. The builder
copies only named Core source directories and the selected Provider; it does
not copy repository metadata or local configs. From the dependence baseline it
uses only the pinned `requirements.txt`, vendor wheelhouse, and prerequisites
and service payload directories. Core requirements are recorded as
`requirements.in`; installation and upgrade resolve that file together with the
shipped pinned `requirements.txt` lock using the offline wheelhouse. The lock
stays unchanged, and the combined dependency set must be satisfiable before
deployment.

The Core default `atlasclaw.json` remains audit-report free. The installer adds
the bundle settings to the site's runtime config while retaining site values.
Provider configuration and model credentials still need to be completed for
the target environment.
