# AtlasClaw Provider Development Guide

## Table of Contents

1. [Overview](#overview)
2. [Provider Architecture](#provider-architecture)
3. [Directory Structure](#directory-structure)
4. [Provider Configuration](#provider-configuration)
5. [Skills Development](#skills-development)
6. [Jira Provider Example](#jira-provider-example)
7. [Best Practices](#best-practices)
8. [Testing](#testing)

---

## Overview

### What is a Provider?

A **Provider** in AtlasClaw is a modular integration package that connects the AI Agent to external enterprise systems. Providers encapsulate:

- **Authentication logic** - How to connect to the external system
- **Skills** - Actions the Agent can perform on the system
- **Configuration** - Connection parameters and settings
- **Documentation** - How the Agent should use the integration

Providers that persist relational business data may declare `dbschema.json` and
`db/models.py` with SQLAlchemy `TABLES`. Use the Core-provided async
`context.host.db` for CRUD and transactions; provider packages must not create a
private database or copy Core users and roles. See the [Provider Extension
Standard](./PROVIDER-EXTENSION-STANDARD.md) and
[migration runbook](./provider-db-migration-runbook.md) for schema, ACL, and
activation rules.

For create-or-reuse by a non-primary business key, use Core's
`create_or_get_by_unique_key(resource, values, unique_fields)`. The fields must
exactly match one declared unique constraint or index and contain no null
values. Core scopes the atomic
insert and readback to the instance namespace and normal access policy, requires
create and read authorization, and propagates unrelated integrity errors.

### Provider Types

| Type | Description | Example |
|------|-------------|---------|
| **ITSM** | IT Service Management | Jira, ServiceNow |
| **CRM** | Customer Relationship Management | Salesforce, HubSpot |
| **Monitoring** | System monitoring | Datadog, Prometheus |
| **Communication** | Messaging platforms | Slack, Teams |
| **Custom** | Internal systems | Internal APIs |

---

## Provider Architecture

### Design Principles

1. **Self-Contained** - Each provider is an independent package
2. **Configuration-Driven** - Connection details via configuration files
3. **Skill-Based** - Functionality exposed through Skills
4. **Permission-Aware** - Respects user's actual system permissions
5. **Documented** - Comprehensive documentation for the Agent

### Component Interaction

```
User Request
    ↓
Agent Runner
    ↓
Provider Skill
    ↓
Provider Configuration
    ↓
External System API
    ↓
Response
```

### Provider Lifecycle

1. **Registration** - Provider configured in `atlasclaw.json`
2. **Discovery** - Skills auto-discovered at startup
3. **Selection** - User or Agent selects provider instance
4. **Execution** - Skill executes with provider credentials
5. **Response** - Results returned to Agent

---

## Directory Structure

### Standard Provider Layout

```
providers/<provider-name>/
├── PROVIDER.md              # LLM-facing provider contract (required)
├── provider.schema.json     # Runtime/API/UI manifest
├── runtime-api.json         # Optional provider-owned HTTP routes
├── http_runtime.py          # Optional handlers named by runtime-api.json
├── README.md                # Human-readable package documentation
├── assets/                  # Optional icons/images referenced by the manifest
├── skills/                  # Provider Skills
│   └── <skill-name>/
│       ├── SKILL.md         # Skill metadata and documentation
│       └── scripts/         # Skill implementation
│           ├── __init__.py
│           ├── handler.py   # Main skill handler
│           └── _utils.py    # Helper functions
└── references/              # Reference documentation
    └── api_mapping.md       # API endpoint mapping
```

### File Purposes

| File | Purpose | Required |
|------|---------|----------|
| `PROVIDER.md` | LLM-facing provider contract and routing context | Yes |
| `provider.schema.json` | Machine-readable provider manifest for runtime/API/UI and code-analysis agents | Required for provider definitions/config UI/schema validation |
| `runtime-api.json` | Provider-owned HTTP route registration manifest | Optional |
| `http_runtime.py` | Request parsing and domain handlers referenced by `runtime-api.json` | Optional |
| `README.md` | Human-readable overview | Recommended |
| `SKILL.md` | Skill definition and usage | Yes |
| `handler.py` | Skill implementation | Yes |
| `references/` | Additional documentation | Optional |

`provider.schema.json`, `PROVIDER.md`, and `README.md` intentionally serve
different readers:

- `provider.schema.json`: exact structured metadata for AtlasClaw runtime/API/UI
  and code-analysis agents. It owns catalog display metadata, config fields,
  auth modes, aliases, defaults, sensitive flags, and optional extra redaction
  hints.
- `PROVIDER.md`: natural-language contract for LLM context and provider usage
  rules. It can explain why and when to use a provider, but runtime must never
  parse config schema from body tables.
- `README.md`: human-facing package docs for developers and operators.

---

## Provider Configuration

### Configuration Schema

Provider instances are configured in `atlasclaw.json` under
`service_providers`. The allowed fields and defaults for provider management UI
come from the provider's `provider.schema.json` manifest:

```json
{
  "service_providers": {
    "<provider-type>": {
      "<instance-name>": {
        "base_url": "https://api.example.com",
        "username": "${USERNAME}",
        "password": "${PASSWORD}",
        "api_version": "2",
        "default_project": "DEFAULT"
      }
    }
  }
}
```

### Configuration Fields

| Field | Description | Required |
|-------|-------------|----------|
| `base_url` | API base URL | Yes |
| `username` | Authentication username | Optional |
| `password` | Authentication password/token | Optional |
| `api_version` | API version to use | Optional |
| `default_project` | Default project/key | Optional |

Core owns the standard auth mode names, such as `provider_token`, `user_token`,
`cookie`, and `credential`. Each provider manifest declares which config fields
are required for each mode. Username/password-style auth uses canonical
`username` + `password`; API tokens for username/password-style systems should
be stored in `password` with provider-specific label text.

### provider.schema.json Manifest

AtlasClaw looks for the fixed filename `provider.schema.json` next to
`PROVIDER.md`. If the manifest is missing, provider skills still load, but the
provider is absent from `/api/service-providers/definitions` and config UI,
defaults, schema validation, aliases, sensitive flags, and optional
provider-specific redaction hints are not available for that provider.

Minimal shape:

```json
{
  "schema_version": 1,
  "provider_type": "ticketing",
  "catalog": {
    "display_name": "Ticketing",
    "badge": "ISSUE",
    "icon": "TK",
    "icon_path": "assets/icon.svg",
    "accent": "#0052cc",
    "description": "Ticketing workflow provider."
  },
  "config_schema": {
    "default_auth_type": "credential",
    "auth_modes": {
      "credential": {
        "required_fields": ["username", "password"]
      }
    },
    "fields": [
      {
        "name": "base_url",
        "type": "url",
        "required": true,
        "scope": "instance",
        "label": "Base URL"
      },
      {
        "name": "password",
        "type": "password",
        "required": true,
        "sensitive": true,
        "scope": "instance",
        "auth_types": ["credential"],
        "label": "Password / API Token"
      }
    ]
  }
}
```

### runtime-api.json Manifest

Providers may expose service-to-service or administrator HTTP operations independently
from their Agent Skills and Tools. Add a fixed-name `runtime-api.json` beside
`provider.schema.json`:

```json
{
  "schema_version": 1,
  "routes": [
    {
      "method": "POST",
      "path": "records",
      "module": "http_runtime.py",
      "handler": "create_record",
      "capability": "records_write",
      "access": "admin",
      "success_status": 201
    },
    {
      "method": "GET",
      "path": "records/{record_id}",
      "module": "http_runtime.py",
      "handler": "get_record",
      "capability": "records_read",
      "access": "provider_user"
    }
  ]
}
```

Every route capability must also appear in `provider.schema.json` under
`runtime_capabilities`. Core automatically registers validated descriptors and serves
them through:

```text
/api/providers/{provider_type}/{provider_instance}/{declared_path}
```

Core uses one generic dispatcher rather than adding FastAPI routes for each provider.
It owns authentication, configured-instance lookup, provider-instance RBAC, the
`admin`/authenticated-user access policy, a 256 MiB ceiling measured from actual ASGI
body bytes, handler loading, and safe error mapping. Core reads the complete bounded
body into a disk-backed spool before the handler runs, so handlers that ignore or only
partially consume a body cannot bypass the ceiling. The provider handler owns request
parsing, tighter provider-specific limits, domain validation, transformations, and
storage or upstream API behavior.

An instance configuration may use `tenant_id` when the complete provider instance is
the tenant boundary. Ordinary discovery and Agent capability projection include only
the authenticated tenant's instances plus instances owned by `-1`. An administrator
integration may supply `tenant_id` to capability-filtered discovery to act for a host
application tenant; the provider remains responsible for validating that same request
context before domain writes.

Handlers must use `async def`, accept positional `(request, context)` arguments without
additional required parameters. Return an eager JSON-serializable value or a
materialized `Response` on a route declared as `response: "binary"`. Core validates
the call signature during registration. Streaming responses are unsupported.

Registration rejects absolute or escaping module paths, symlink modules, unsupported
methods/access policies, undeclared capabilities, any pair of route templates that can
match the same method/path, missing modules, and missing handlers. Only capabilities
backed by successfully registered handlers are returned by capability-filtered instance
discovery. Executable module names come only from the static provider package manifest,
never from provider instance configuration.

REST registration is independent from Skills and Tools. Agent-backed workflows
use `context.host.agent` and inherit the authenticated user's permissions. Core
supplies `context.host.data_dir` for per-user storage and `context.host.shared_data_dir`
for data shared across users and tenants of the same provider. Under Host API 1.1,
providers that declare `extensions.cache.namespaces` also receive a cluster-shared
database cache via `context.host.cache` (backed by `extension_cache_entries` from
migration `016`), may call `context.run_grounded_text(...)` for live web-grounded
model stages, and may declare a `provider_context` parameter on in-process
provider-owned Skill callables so HTTP routes and chat Skills share one service
implementation. See the
[Provider Extension Standard](./PROVIDER-EXTENSION-STANDARD.md) for the full contract.

### Environment Variables

Sensitive configuration should use environment variables:

```json
{
  "password": "${TICKETING_PASSWORD}"
}
```

Set in environment:
```bash
export TICKETING_PASSWORD="your-secure-password"
```

---

## PROVIDER.md Structure

Each provider requires a `PROVIDER.md` file for LLM context and provider usage
rules. Human package documentation belongs in `README.md`; machine-readable
config schema belongs in `provider.schema.json`.

### Frontmatter Schema

The PROVIDER.md file uses YAML frontmatter to define LLM context fields:

```yaml
---
# === Required Fields ===
provider_type: jira              # Stable runtime identifier
display_name: Jira               # Human-readable name
version: "1.0.0"                 # Provider version

# === LLM Context Fields (for Skill Discovery) ===
# Semantic matching keywords (English only)
keywords:
  - issue
  - story
  - sprint
  - project
  - backlog

# High-level capabilities description
capabilities:
  - Create and manage issues
  - Search issues with JQL
  - Track project progress
  - Manage sprints and boards

# When users should consider this provider
use_when:
  - User mentions issue tracking or project management
  - User wants to create, search, or update issues
  - User references Jira or Atlassian products

# When NOT to use this provider (disambiguation)
avoid_when:
  - User is asking about documentation (use Confluence provider)
  - User wants to manage code repositories (use Bitbucket/GitHub provider)
---
```

### LLM Context Fields Reference

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `provider_type` | string | Yes | Unique provider identifier |
| `display_name` | string | Yes | Human-readable name |
| `version` | string | No | Provider version |
| `keywords` | list[string] | No | Semantic matching keywords (English only) |
| `capabilities` | list[string] | No | High-level capability descriptions |
| `use_when` | list[string] | No | Scenarios when this provider applies |
| `avoid_when` | list[string] | No | Scenarios to use a different provider |

### Writing Effective LLM Context

**Keywords**: Focus on domain-specific terms users might say:
- Good: `issue`, `story`, `sprint`, `bug`
- Avoid: Generic terms like `create`, `update`, `manage`

**use_when**: Describe user intent scenarios:
- Good: "User wants to create or track bugs"
- Avoid: "User uses Jira" (too obvious)

**avoid_when**: Critical for disambiguation:
- Include similar providers that might be confused
- Explain which provider should be used instead

---

## Skills Development

### Skill Types

#### 1. Action Skills

Perform operations on the external system:
- Create resources
- Update resources
- Delete resources
- Execute commands

#### 2. Query Skills

Retrieve information from the external system:
- List resources
- Get details
- Search
- Report generation

#### 3. Workflow Skills

Combine multiple actions into workflows:
- Multi-step processes
- Conditional logic
- Error handling

### Skill Metadata

Each skill requires metadata defining:

| Field | Description | Example |
|-------|-------------|---------|
| `name` | Unique skill identifier | `jira_issue_create` |
| `description` | What the skill does | "Create a Jira issue" |
| `category` | Skill category | `provider:jira` |
| `provider_type` | Associated provider | `jira` |
| `instance_required` | Needs provider instance | `true` |

### Skill Parameters

Skills accept parameters defined by:

| Attribute | Description | Example |
|-----------|-------------|---------|
| `name` | Parameter name | `summary` |
| `type` | Data type | `str`, `int`, `bool` |
| `description` | Parameter description | "Issue summary" |
| `required` | Is required | `true` / `false` |
| `default` | Default value | `"Task"` |

### Skill Response

Skills return structured responses:

| Field | Description |
|-------|-------------|
| `success` | Operation success status |
| `message` | Human-readable result |
| `data` | Structured result data |
| `error` | Error details (if failed) |

### Object Actions

Providers may attach an optional `object_actions` list to any object metadata
returned by a Skill Tool. This is the only executable object-control contract;
Core does not infer controls from a Tool inventory or from URL-like fields.

```json
{
  "object_type": "ticket",
  "object_id": "INC-42",
  "object_name": "Database unavailable",
  "object_actions": [
    {
      "action_id": "open_detail",
      "kind": "open_url",
      "display_label": {
        "default": "Open",
        "translations": {"zh-CN": "打开"}
      },
      "href": "https://tickets.example/incidents/INC-42",
      "effect": "navigate",
      "tone": "default"
    }
  ]
}
```

The Domain Skill that returns an object owns its action builder and derives the
available actions from the validated object state and current user capability.
When the same object is exposed through an Embed Context resolver, the resolver
must call that same builder and return the resulting `object_actions` beside the
resolved object. Chat and Context then use the same Core validation and frontend
renderer.

Do not maintain a Provider-wide fixed `object_type -> actions` table. Do not
render every Tool owned by the matched Skill. Returning an empty action list is
valid when the object has no current operations.

---

## Jira Provider Example

### Provider Overview

The Jira Provider enables the AI Agent to interact with Jira instances for issue tracking and project management.

### Capabilities

#### Issue Management
- Create new issues
- Update existing issues
- Delete issues
- Retrieve issue details
- List issues by project

#### Project Operations
- List available projects
- Get project details
- List project components
- List issue types

#### Search and Reporting
- Search issues with JQL
- List active issues
- Generate reports

### Configuration Requirements

#### Connection Parameters
- **Base URL** - Jira instance URL (e.g., `https://jira.company.com`)
- **Authentication** - Username/password or API token
- **API Version** - REST API version (typically "2")
- **Default Project** - Default project key for operations

#### Authentication Methods
- **Basic Auth** - Username and password/token
- **API Token** - Personal access token (recommended)
- **OAuth** - OAuth 2.0 (if supported by instance)

### Skills Provided

#### 1. Issue Creation Skill

**Purpose**: Create new Jira issues

**Input Requirements**:
- Summary (title) of the issue
- Description of the issue
- Issue type (Bug, Task, Story, etc.)
- Project key (optional, uses default)
- Priority (optional)

**Auto-Detection Features**:
- Detects required fields for the project
- Automatically selects first available component if required
- Validates issue type against project

**Output**:
- Created issue key (e.g., "PROJ-123")
- Issue ID
- Project key
- Confirmation message

#### 2. Issue Retrieval Skill

**Purpose**: Get details of an existing issue

**Input Requirements**:
- Issue key (e.g., "PROJ-123")

**Output**:
- Issue summary
- Description
- Status
- Assignee
- Reporter
- Created/updated dates
- Comments
- Custom fields

#### 3. Issue Update Skill

**Purpose**: Modify existing issues

**Input Requirements**:
- Issue key
- Fields to update (summary, description, status, etc.)

**Supported Updates**:
- Summary
- Description
- Priority
- Assignee
- Labels
- Custom fields

#### 4. Issue Deletion Skill

**Purpose**: Remove issues from Jira

**Input Requirements**:
- Issue key

**Safety Features**:
- Confirmation required
- Permission checks
- Audit logging

#### 5. Issue Listing Skill

**Purpose**: List issues in a project

**Input Requirements**:
- Project key (optional)
- Maximum results (optional)

**Output**:
- List of issues with key, summary, status
- Total count
- Pagination info

### Provider Tools

The Jira Provider includes tools for:

#### Instance Management
- **List Instances** - Show configured Jira instances
- **Select Instance** - Choose which instance to use
- **Test Connection** - Verify connectivity

#### Metadata Retrieval
- **Get Projects** - List accessible projects
- **Get Issue Types** - List available issue types
- **Get Components** - List project components
- **Get Priorities** - List priority levels

### Error Handling

#### Common Error Scenarios

| Error | Cause | Resolution |
|-------|-------|------------|
| Authentication Failed | Invalid credentials | Check username/password |
| Project Not Found | Invalid project key | Verify project exists |
| Issue Type Required | Missing issue type | Specify valid issue type |
| Component Required | Project requires component | Select available component |
| Permission Denied | Insufficient permissions | Check user permissions |
| API Rate Limited | Too many requests | Wait and retry |

#### Error Response Format

Errors return structured information:
- Error code
- Human-readable message
- Suggested resolution
- Technical details (for debugging)

### Security Considerations

#### Authentication Security
- Store credentials in environment variables
- Use API tokens instead of passwords when possible
- Implement token rotation
- Never log credentials

#### Permission Enforcement
- Respect Jira's native permissions
- Don't bypass RBAC
- Log access for audit
- Validate user actions

#### Data Protection
- Don't cache sensitive data
- Sanitize logs
- Use HTTPS only
- Validate SSL certificates

### Documentation Requirements

#### PROVIDER.md Content

Must include:
1. Provider name and version
2. Supported Jira versions
3. Authentication methods
4. Required permissions
5. Available skills overview
6. Configuration examples
7. Troubleshooting guide

#### SKILL.md Content

Must include:
1. Skill name and description
2. When to use this skill
3. Input parameters
4. Expected output
5. Error scenarios
6. Usage examples
7. Related skills

#### API Mapping Documentation

Should document:
1. Jira REST API endpoints used
2. Authentication flow
3. Rate limits
4. Data transformations
5. Field mappings

---

## Best Practices

### Design Principles

#### 1. User-Centric Design
- Skills should match user workflows
- Use business terminology, not technical terms
- Provide sensible defaults
- Guide users through complex operations

#### 2. Robust Error Handling
- Validate inputs before API calls
- Provide clear error messages
- Suggest corrective actions
- Graceful degradation

#### 3. Performance Optimization
- Cache metadata when appropriate
- Use pagination for large datasets
- Implement request batching
- Handle timeouts gracefully

#### 4. Security First
- Never expose credentials
- Validate all inputs
- Use principle of least privilege
- Log security events

### Implementation Guidelines

#### Configuration Management
- Support multiple instances
- Use environment variables for secrets
- Validate configuration at startup
- Provide helpful error messages

#### API Client Design
- Reuse connections
- Implement retry logic
- Handle rate limiting
- Support connection pooling

#### Response Processing
- Normalize API responses
- Handle missing fields
- Convert data types
- Format for Agent consumption

### Testing Strategy

#### Unit Tests
- Test skill logic in isolation
- Mock external API calls
- Validate input/output
- Test error scenarios

#### Integration Tests
- Test with real Jira instance
- Verify end-to-end workflows
- Test authentication flows
- Validate error handling

#### E2E Tests
- Full Agent workflow tests
- Multiple skill coordination
- User scenario simulation
- Performance validation

---

## Testing

### Test Environment Setup

#### Requirements
- Test Jira instance
- Test user account
- Sample projects and issues
- Test data fixtures

#### Configuration
```json
{
  "service_providers": {
    "jira": {
      "test": {
        "base_url": "https://jira-test.company.com",
        "username": "test-user",
        "password": "${TEST_JIRA_PASSWORD}",
        "default_project": "TEST"
      }
    }
  }
}
```

### Test Cases

#### Connection Tests
- Valid credentials
- Invalid credentials
- Network errors
- Timeout scenarios

#### Skill Tests
- Happy path scenarios
- Validation failures
- Permission errors
- Edge cases

#### Integration Tests
- Multi-skill workflows
- Error recovery
- Concurrent operations
- Large data handling

### Test Data Management

#### Fixtures
- Sample projects
- Test issues
- User accounts
- Configuration variants

#### Cleanup
- Delete test issues
- Reset test data
- Remove temporary resources
- Restore original state

---

## Provider Deployment and Loading

### Provider Locations

Providers can be deployed to multiple locations:

#### 1. Built-in Providers

**Location**: `app/atlasclaw/providers/<provider-name>/`

**Characteristics**:
- Reserved for core-owned internal integrations only
- Concrete enterprise service providers should live under `providers_root`
- Core channels, such as DingTalk channel support, are not service providers

**Use Case**: Rare core-owned integration points that are not external provider packages.

#### 2. External Providers (Recommended)

**Location**: `<providers_root>/<provider-name>/` (default: `../providers/`)

**Characteristics**:
- External directory configured via `providers_root` in `atlasclaw.json`
- Enterprise integrations maintained separately from user data
- Version controlled independently
- Default location: sibling directory to project root

**Use Case**: Enterprise provider integrations (Jira, ServiceNow, etc.).

#### 3. Workspace Providers (Development)

**Location**: `<workspace>/providers/<provider-name>/` (optional)

**Characteristics**:
- Development-time overrides
- Local testing and debugging
- Highest priority if exists

**Use Case**: Local development and testing of Providers.

#### 3. User Providers

**Location**: `~/.atlasclaw/providers/<provider-name>/`

**Characteristics**:
- User-specific across all workspaces
- Personal integrations
- Survives workspace changes

**Use Case**: Personal or experimental Providers.

### Provider Discovery and Loading

#### Discovery Process

AtlasClaw discovers Providers through this process:

1. **Search Path Resolution**
   - Resolve `providers_root` from `atlasclaw.json`
   - Scan direct child directories under `providers_root`

2. **Provider Detection**
   - Look for `PROVIDER.md` in each subdirectory
   - Parse LLM-facing Provider metadata from frontmatter
   - Look for fixed sibling file `provider.schema.json`
   - Load provider definitions/config UI metadata only from `provider.schema.json`
   - When present, validate and register fixed sibling `runtime-api.json`

3. **Skill Discovery**
   - Scan `skills/` subdirectory
   - Load each Skill's `SKILL.md`
   - Register Skills to Agent

#### Loading Mechanism

**Startup Loading**:
1. Clear Provider registry
2. Scan all Provider locations
3. Load Provider metadata
4. Load `provider.schema.json` when present
5. Validate and register `runtime-api.json` when present
6. Discover and load Skills
7. Register Skills to Agent
8. Log loaded Providers, HTTP routes, and Skills

**Dynamic Loading**:
- File system watchers detect changes
- New/modified Providers auto-reload
- No restart required in development

### Provider Configuration Loading

#### Configuration Sources

Provider configuration is loaded from `atlasclaw.json`:

```json
{
  "service_providers": {
    "<provider-type>": {
      "<instance-name>": {
        "base_url": "...",
        "username": "...",
        "password": "..."
      }
    }
  }
}
```

#### Instance Registration

Each configured instance becomes available to the Agent:
- Instance name is displayed to users
- Credentials are injected at runtime
- Multiple instances per Provider type

### Deployment Process

#### Step 1: Create Provider Directory

Create the Provider structure:

```
providers/my-provider/
├── PROVIDER.md
├── provider.schema.json
├── runtime-api.json      # optional
├── http_runtime.py       # optional
├── README.md
├── assets/
└── skills/
    └── my-skill/
        ├── SKILL.md
        └── scripts/
            └── handler.py
```

#### Step 2: Write Documentation

Create `PROVIDER.md` with:
- LLM-facing provider metadata
- supported versions
- when to use or avoid this provider
- available Skills

Create `provider.schema.json` with:
- catalog display metadata and optional icon path
- config fields, defaults, labels, placeholders, scopes, sensitive flags, and aliases
- auth modes mapped to required fields
- optional provider-specific redaction hints

#### Step 3: Implement Skills

Create Skills following the [Skill Development Guide](./SKILL-GUIDE.MD).

#### Step 4: Configure Instance

Add to `atlasclaw.json`:

```json
{
  "service_providers": {
    "my-provider": {
      "production": {
        "base_url": "https://api.example.com",
        "api_key": "${API_KEY}"
      }
    }
  }
}
```

#### Step 5: Deploy Provider

Copy Provider directory to target location:
- External (recommended): `<providers_root>/` (configured in `atlasclaw.json`, default: `../providers/`)
- Built-in: `app/atlasclaw/providers/`
- Workspace (dev): `<workspace>/providers/`
- User: `~/.atlasclaw/providers/`

#### Step 6: Verify Loading

1. Restart AtlasClaw (or trigger reload)
2. Check logs for Provider loading
3. Query `/api/skills` endpoint
4. Test Provider functionality

### Verification

#### Check Provider Loading

Review application logs:
```
[AtlasClaw] Provider loaded: my-provider
[AtlasClaw] Skills loaded: 3 from my-provider
```

#### List Available Skills

```bash
curl http://localhost:8000/api/skills | grep my-provider
```

#### Test Provider

```bash
# List configured instances
curl http://localhost:8000/api/providers/my-provider/instances

# Execute a Skill
curl -X POST http://localhost:8000/api/skills/execute \
  -H "Content-Type: application/json" \
  -d '{
    "skill": "my-provider/my-skill",
    "params": {...}
  }'
```

### Hot Reloading

In development mode:
- Changes to `PROVIDER.md` trigger reload
- Changes to Skills trigger reload
- Configuration changes trigger reload
- No restart required

### Troubleshooting Deployment

#### Provider Not Loading

**Symptoms**: Provider not appearing in API

**Check**:
1. `PROVIDER.md` exists and is valid
2. Directory is in correct location
3. File permissions are correct
4. No syntax errors in metadata

#### Skills Not Registered

**Symptoms**: Provider loads but Skills missing

**Check**:
1. `SKILL.md` exists in each Skill directory
2. Skill frontmatter is valid
3. Handler file exists (for executable Skills)
4. Check logs for parsing errors

#### Configuration Not Found

**Symptoms**: Provider loads but no instances available

**Check**:
1. `atlasclaw.json` has Provider configuration
2. Instance name is correct
3. Environment variables are set
4. Configuration syntax is valid

---

## Deployment Environments

### Development

**Characteristics**:
- Local configuration files
- Environment variables in `.env`
- Hot reloading enabled
- Debug logging

**Best Practices**:
- Use test instances
- Keep credentials in `.env`
- Enable verbose logging
- Use workspace Providers

### Staging

**Characteristics**:
- Production-like environment
- Integration testing
- Performance validation
- Shared configuration

**Best Practices**:
- Mirror production setup
- Use staging instances
- Test all Skills
- Validate error handling

### Production

**Characteristics**:
- High availability
- Secure credential storage
- Monitoring and alerting
- Backup and recovery

**Best Practices**:
- Use secret management (Vault, etc.)
- Enable audit logging
- Monitor performance
- Regular security updates

---

## Provider Distribution

### Built-in Providers
- Included in AtlasClaw Core
- Auto-discovered at startup
- Updated with Core releases

### Custom Providers
- Placed in workspace directory
- Loaded dynamically
- Independent versioning

### Third-Party Providers
- Distributed as packages
- Installed via pip or manual
- Registered in configuration

---

## Summary

### Key Takeaways

1. **Providers are modular** - Self-contained integration packages
2. **Skills are the interface** - Agent interacts through Skills
3. **Configuration is flexible** - Multiple instances, environment-based
4. **Documentation is critical** - Both for humans and AI
5. **Security is paramount** - Respect permissions, protect credentials
6. **Testing is essential** - Unit, integration, and E2E tests

### Next Steps

1. Review existing Provider implementations
2. Design your Provider's Skill set
3. Create Provider documentation
4. Implement Skills with tests
5. Deploy and validate

### Resources

- [OpenSpec Provider Guide](../openspec/PROVIDERS.md)
- [Jira REST API Documentation](https://developer.atlassian.com/cloud/jira/platform/rest/v2/)
- [AtlasClaw Core Documentation](./PROJECT_OVERVIEW.MD)
- [Skill Development Guide](./SKILL-GUIDE.MD)
