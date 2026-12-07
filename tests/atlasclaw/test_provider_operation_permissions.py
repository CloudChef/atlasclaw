# -*- coding: utf-8 -*-
"""Tests for provider-declared workspace operation permissions."""

from __future__ import annotations

import json
from pathlib import Path

from types import SimpleNamespace

from app.atlasclaw.auth.guards import (
    AuthorizationContext,
    _merge_effective_provider_permissions,
    effective_provider_operations,
    ensure_can_manage_permission_modules,
)
from app.atlasclaw.api.provider_http_routes import _ensure_provider_operation_access
from fastapi import HTTPException
import pytest
from app.atlasclaw.core.provider_http_runtime import load_provider_http_manifest
from app.atlasclaw.core.provider_host_services import ProviderHostServices, ProviderUser
from app.atlasclaw.api.service_provider_schemas import load_provider_directory_schema
from app.atlasclaw.db.orm.role import RoleService


def test_provider_role_normalization_defaults_operations_to_empty() -> None:
    """Legacy and malformed role entries do not receive provider operations."""
    permissions = RoleService.normalize_permissions({
        "providers": {
            "provider_permissions": [
                {"provider_type": "audit-report", "instance_name": "default", "allowed": True},
                {
                    "provider_type": "audit-report",
                    "instance_name": "disabled",
                    "allowed": False,
                },
            ]
        }
    })

    assert permissions["providers"]["provider_permissions"] == [
        {
            "provider_type": "audit-report",
            "instance_name": "default",
            "allowed": True,
            "operations": [],
        },
        {
            "provider_type": "audit-report",
            "instance_name": "disabled",
            "allowed": False,
            "operations": [],
        },
    ]


def test_only_allowed_provider_entries_contribute_operations() -> None:
    """A denied provider entry cannot inject operations granted elsewhere."""
    effective = _merge_effective_provider_permissions([
        {
            "providers": {
                "provider_permissions": [
                    {
                        "provider_type": "audit-report",
                        "instance_name": "default",
                        "allowed": True,
                        "operations": ["library.manage"],
                    }
                ]
            }
        },
        {
            "providers": {
                "provider_permissions": [
                    {
                        "provider_type": "audit-report",
                        "instance_name": "default",
                        "allowed": False,
                        "operations": ["library.access.manage"],
                    }
                ]
            }
        },
    ])

    assert effective == [{
        "provider_type": "audit-report",
        "instance_name": "default",
        "allowed": True,
        "operations": ["library.manage"],
    }]


def test_provider_allow_all_does_not_grant_new_operations() -> None:
    """Provider instance wildcard access is separate from operation grants."""
    authz = AuthorizationContext(
        user=SimpleNamespace(),
        permissions={"providers": {"allow_all": True, "provider_permissions": []}},
    )

    assert effective_provider_operations(
        authz, "audit-report", "default", ("library.manage",)
    ) == ()


def test_admin_receives_all_declared_operations() -> None:
    """Administrators receive all current provider-declared operations."""
    authz = AuthorizationContext(user=SimpleNamespace(), is_admin=True)

    assert effective_provider_operations(
        authz, "audit-report", "default", ("library.manage", "library.tags.manage")
    ) == ("library.manage", "library.tags.manage")


def test_runtime_route_declares_required_operation(tmp_path: Path) -> None:
    """Core retains a provider route's declared permission operation."""
    provider_root = tmp_path / "provider"
    provider_root.mkdir()
    (provider_root / "runtime-api.json").write_text(
        json.dumps({
            "version": 1,
            "routes": [{
                "method": "POST",
                "path": "standards/batch-access",
                "module": "http_runtime.py",
                "handler": "handler",
                "capability": "records_read",
                "access": "provider_user",
                "required_operation": "library.access.manage",
            }],
        }),
        encoding="utf-8",
    )
    (provider_root / "http_runtime.py").write_text(
        "async def handler(request, context):\n    return {}\n", encoding="utf-8"
    )

    manifest = load_provider_http_manifest(
        provider_root,
        provider_type="sample-provider",
        runtime_capabilities=("records_read",),
        operation_permissions=("library.access.manage",),
    )

    assert manifest is not None
    assert manifest.routes[0].required_operation == "library.access.manage"


def test_provider_schema_exports_declared_operation_and_role_scope(tmp_path: Path, monkeypatch) -> None:
    """Core loads the provider operation catalog and generic role scope metadata."""
    provider_root = tmp_path / "schema-provider"
    provider_root.mkdir()
    (provider_root / "PROVIDER.md").write_text(
        "---\nprovider_type: sample-provider\n---\n\nSample.\n", encoding="utf-8"
    )
    (provider_root / "provider.schema.json").write_text(json.dumps({
        "schema_version": 1,
        "provider_type": "sample-provider",
        "catalog": {"display_name": "Sample"},
        "config_schema": {"default_auth_type": "provider_token", "fields": []},
        "runtime": {
            "operation_permissions": [{
                "id": "library.manage",
                "label": {"en-US": "Manage library"},
                "description": {"en-US": "Manage shared resources"},
            }, {
                "id": "library.access.manage",
                "label": {"en-US": "Manage access"},
                "description": {"en-US": "Assign shared resources to roles"},
            }],
            "role_resource_scope": {
                "label": {"en-US": "Shared resources"},
                "manager_operation": "library.access.manage",
                "list_path": "/access/roles/{role_id}/standards",
                "assign_path": "/standards/batch-access",
            },
        },
    }), encoding="utf-8")

    definition = load_provider_directory_schema(provider_root)
    # Role writes validate against manifests registered with the runtime. This
    # test uses a temporary manifest, so expose that parsed definition to the
    # same registry lookup used by the production authorization guard.
    monkeypatch.setattr(
        "app.atlasclaw.api.service_provider_schemas.get_provider_schema_definition",
        lambda provider_type: definition if provider_type == "sample-provider" else None,
    )

    assert definition.operation_permissions[0]["id"] == "library.manage"
    assert definition.to_dict()["runtime"]["role_resource_scope"]["list_path"] == "/access/roles/{role_id}/standards"
    ensure_can_manage_permission_modules(
        AuthorizationContext(
            user=SimpleNamespace(),
            is_admin=True,
            permissions={"roles": {"manage_permissions": True}},
        ),
        {"providers": {"provider_permissions": [{
            "provider_type": "sample-provider",
            "instance_name": "default",
            "allowed": True,
            "operations": ["library.manage"],
        }]}},
    )


def test_required_provider_operation_returns_forbidden_without_grant() -> None:
    """A declared route operation is denied when it is absent from trusted grants."""
    with pytest.raises(HTTPException) as error:
        _ensure_provider_operation_access("library.access.manage", ())

    assert error.value.status_code == 403


def test_provider_route_without_required_operation_remains_compatible() -> None:
    """Legacy routes with no required operation keep their access behavior."""
    assert _ensure_provider_operation_access("", ()) is None


def test_role_write_rejects_undeclared_provider_operation() -> None:
    """Core role writes accept only operation IDs declared by the provider schema."""
    authz = AuthorizationContext(user=SimpleNamespace(), is_admin=True)

    with pytest.raises(HTTPException) as error:
        ensure_can_manage_permission_modules(
            authz,
            {"providers": {"provider_permissions": [{
                "provider_type": "unknown-provider",
                "instance_name": "default",
                "allowed": True,
                "operations": ["library.manage"],
            }]}},
        )

    assert error.value.status_code == 422


def test_host_services_require_trusted_operations_and_gate_role_directory(tmp_path: Path) -> None:
    """Provider Host operations and role directory cannot be inferred from token role names."""
    user = ProviderUser(user_id="u1", roles=("admin",), effective_role_ids=("stable-uuid",))
    host = ProviderHostServices(
        workspace_path=tmp_path,
        data_dir=tmp_path,
        user=user,
        allowed_operations=("library.manage",),
    )
    host.require_operation("library.manage")
    assert host.user.effective_role_ids == ("stable-uuid",)
    with pytest.raises(PermissionError):
        host.require_operation("library.access.manage")
    with pytest.raises(PermissionError):
        import asyncio
        asyncio.run(host.list_roles())
