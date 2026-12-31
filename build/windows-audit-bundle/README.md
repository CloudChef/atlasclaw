# AtlasClaw Windows Audit Report Bundle

This package combines AtlasClaw Core with the `audit-report` Provider for
Windows Server 2019 x64. It uses the deployment's pinned offline Python lock
and wheelhouse. It does not include a site configuration, credentials, database,
workspace, documents, logs, or an installed Python runtime.

Installation and upgrade enable Windows long-path support (`LongPathsEnabled=1`)
for nested audit snapshots and evidence. The AtlasClaw service is restarted after
an upgrade so its Python process picks up this setting. `-CheckOnly` does not
change the registry.

Word reports require a local PDF renderer before any model request. The bundle
includes the official LibreOffice 26.8.3 x64 MSI in `dependence/prerequisites`.
The builder and both setup paths verify its pinned SHA-256. Installation and
upgrade install it offline when missing, preserve existing Office file
associations, and check that it starts. Microsoft Word is not required.
Existing working LibreOffice installations are reused. `-CheckOnly` validates
the payload without installing it. A reboot-required exit is reported explicitly.

Official download and checksum:
https://download.documentfoundation.org/libreoffice/stable/26.8.3/win/x86_64/LibreOffice_26.8.3_Win_x86-64.msi.mirrorlist
SHA-256: `0e6918c273eabbdbbd800ee0dacbbf130a14c13c2e4cec861b06dd59e015bf94`.
LibreOffice license and notices are included by its official MSI.

Visual OCR desensitization uses the offline PP-OCRv4 ONNX models bundled inside
`extensions/providers/audit-report/skills/document-desensitize/models/`
(`ch_PP-OCRv4_det_infer.onnx`, `ch_PP-OCRv4_rec_infer.onnx`, and
`ppocr_keys_v1.txt`). No hardcoded host paths are used, so the package installs
and upgrades cleanly in any target directory. The builder, installer, and
upgrader verify all three model files and their SHA-256 checksums.

## Install

Extract the ZIP, open 64-bit Windows PowerShell as Administrator, then run:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-AtlasClaw.ps1
```

Choose a target and port when needed (for example `D:\atlasclaw` or `D:/atlasclaw`):

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-AtlasClaw.ps1 -InstallRoot 'D:\atlasclaw' -Port 8280
```

Install preserves existing configuration and MySQL data when resuming an
interrupted installation. It generates and persists site-unique
`ATLASCLAW_JWT_SECRET` and `ATLASCLAW_ENCRYPTION_KEY` values in the
ACL-restricted `atlasclaw\config\.env` file, merges the audit-report settings
into the generated or existing Core configuration, runs Core migrations,
initializes the Provider schema on first install, and requires a healthy service
before reporting success.

## Upgrade

Extract the new package and pass its directory plus the existing install root:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Upgrade-AtlasClaw.ps1 `
  -InstallRoot 'D:\atlasclaw' -Package 'D:\Packages\audit-report-bundle'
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

The upgrade ensures `atlasclaw\config\.env` contains non-empty runtime JWT and
AES-256-GCM encryption keys (preserving existing keys), runs Core Alembic
migrations, re-encrypts any legacy default-key database secrets in a single
transaction (`app.atlasclaw.db.reencrypt_secrets --apply` and `--check`), and
runs idempotent audit-report schema initialization before starting the service.
If active `running` or `preparing` audit tasks are in progress while
`AtlasClaw` is running, `Upgrade-AtlasClaw.ps1` refuses to interrupt them
unless `-Force` is explicitly specified. A failed health check is reported as
failure and the logs should be inspected before retrying.

## Build from source

Run the builder from a clean source checkout. All four roots are explicit; the
output directory must be new or empty:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Build-AtlasClawBundle.ps1 `
  -DependenceRoot 'D:\build\dependence' `
  -CoreRoot 'D:\src\AtlasClaw-Core' `
  -ProvidersRoot 'D:\src\AtlasClaw-Providers' `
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
