# Design

Keep deployment policy in `build/windows`, outside Core runtime loading.
The bundle copies a Python configuration helper into its installed
scripts directory. Install and upgrade invoke the same helper after provider
files are present, before starting the service.

The helper uses the existing python-dotenv dependency to resolve configuration
sidecar variables consistently with Core, while preserving the original strings.

The merger reads the complete customer JSON, validates object types and the
provider package, then adds missing values only. It preserves explicit blank
paths and additional instances; no storage migration is inferred from a missing
path. A check mode validates the proposed result without filesystem mutations.

The upgrade entry point targets an existing installation explicitly, verifies
its Windows service identity, validates a clean payload and uses the installed
Python virtual environment. Only application artifacts are copied. It preserves
the existing service XML and MySQL installation/data, including legacy layouts
whose base Python lives below the runtime directory.

The builder stages into a new output directory and composes source code with
the existing offline dependency assets. The Windows dependency lock is retained;
the source repository's range-based requirements must not replace it. Runtime
config, databases, documents, workspaces, logs and virtual environments are not
release inputs.

Validation combines configuration regression tests, PowerShell parsing and
execution on Server 2019, isolated configuration scenarios and an actual upgrade
of 12.233 with before/after configuration and database identity checks.
