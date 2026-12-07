# -*- coding: utf-8 -*-
# Copyright 2026 Qianyun, Inc., www.cloudchef.io, All rights reserved.
"""Narrow host services exposed to provider backend extensions (Standard v1)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

if TYPE_CHECKING:
    from app.atlasclaw.core.provider_storage import ProviderDatabase

logger = logging.getLogger(__name__)

HOST_API_VERSION = "1.1"


@dataclass(frozen=True)
class ProviderUser:
    """Authenticated actor a provider extension runs on behalf of."""

    user_id: str
    display_name: str = ""
    tenant_id: str = "default"
    is_admin: bool = False
    roles: tuple[str, ...] = ()
    effective_role_ids: tuple[str, ...] = ()
    allowed_operations: tuple[str, ...] = ()
    locale: str = ""
    storage_user_id: str = ""


@dataclass(frozen=True)
class ProviderFileRef:
    """One file the provider wants the agent run to see."""

    path: Path
    name: str
    mime: str = ""


@dataclass(frozen=True)
class ProviderSessionSpec:
    """Session reuse policy for a provider-initiated agent run."""

    kind: str = "ephemeral"
    key: str = ""
    retain: bool = False


@dataclass(frozen=True)
class ProviderArtifact:
    """One file produced by a provider-initiated agent run."""

    name: str
    path: Path
    mime: str
    size: int
    source: str = "download_path"


@dataclass
class ProviderHostServices:
    """Host surface available as ``context.host`` inside provider handlers."""

    workspace_path: Path
    data_dir: Path
    user: ProviderUser
    agent: Any = None
    config: dict[str, Any] = field(default_factory=dict)
    provider_type: str = ""
    work_dir: Path = Path(".")
    allowed_operations: tuple[str, ...] = ()
    role_directory_loader: Optional[Callable[[], Awaitable[list[dict[str, str]]]]] = None
    # Database-backed cache shared across nodes; None when the manifest declares
    # no ``extensions.cache.namespaces`` (Host API 1.1).
    cache: Any = None
    db: Optional["ProviderDatabase"] = None

    @property
    def api_version(self) -> str:
        """Return the Host Services contract version."""
        return HOST_API_VERSION

    @property
    def shared_data_dir(self) -> Path:
        """Return this provider's storage shared by all users and tenants."""
        return _provider_storage_root(self.workspace_path, self.provider_type) / "_shared"

    def get_config(self, key: str, default: Any = None) -> Any:
        """Read one provider instance config value."""
        return (self.config or {}).get(key, default)

    def require_operation(self, operation_id: str) -> None:
        """Reject provider service work unless Core granted the declared operation."""
        normalized_id = str(operation_id or "").strip()
        if not normalized_id or normalized_id not in self.allowed_operations:
            raise PermissionError(f"Provider operation is not authorized: {normalized_id}")

    async def emit_event(self, topic: str, payload: dict) -> None:
        """Emit a provider-scoped audit event (v1: structured log only)."""
        logger.info(
            "provider_extension_event topic=%s provider=%s user=%s payload_keys=%s",
            str(topic or "")[:80],
            self.provider_type,
            self.user.user_id,
            sorted((payload or {}).keys()),
        )

    async def list_roles(self) -> list[dict[str, str]]:
        """Return the active Core role directory for an authorized provider manager.

        Returns:
            Role summaries containing stable ``id``, display ``name``, and ``scope``.

        Raises:
            PermissionError: If the current request is not authorized to list roles.
        """
        if self.role_directory_loader is None:
            raise PermissionError("Role directory access is not authorized")
        return await self.role_directory_loader()


def _provider_storage_root(workspace_path: str | Path, provider_type: str) -> Path:
    return Path(workspace_path).resolve() / ".provider-data" / str(provider_type or "").strip().lower()


def provider_data_dir(workspace_path: str | Path, provider_type: str, user: ProviderUser) -> Path:
    """Return the isolated data directory for one provider and user."""
    root = (
        _provider_storage_root(workspace_path, provider_type)
        / (user.tenant_id or "default")
        / (user.user_id or "anonymous")
    )
    root.mkdir(parents=True, exist_ok=True)
    return root


def coerce_user(user: Any) -> ProviderUser:
    """Build a ProviderUser from a core UserInfo-like object."""
    return ProviderUser(
        user_id=str(getattr(user, "user_id", "") or "anonymous"),
        storage_user_id=str(getattr(user, "extra", {}).get("db_user_id", "") if isinstance(getattr(user, "extra", {}), dict) else ""),
        display_name=str(getattr(user, "display_name", "") or ""),
        tenant_id=str(getattr(user, "tenant_id", "") or "default"),
        is_admin=bool(getattr(user, "is_admin", False)),
        roles=tuple(str(role) for role in (getattr(user, "roles", None) or [])),
        effective_role_ids=tuple(
            str(role_id) for role_id in (getattr(user, "effective_role_ids", None) or [])
        ),
        allowed_operations=tuple(
            str(operation) for operation in (getattr(user, "allowed_operations", None) or [])
        ),
        locale="",
    )


def resolve_provider_root(workspace_path: str | Path, provider_type: str) -> Optional[Path]:
    """Return the provider package root inside the configured providers tree."""
    from app.atlasclaw.core.config import get_config

    configured_root = str(getattr(get_config(), "providers_root", "") or "").strip()
    if not configured_root:
        return None
    root = Path(configured_root).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    candidate = root / provider_type
    if candidate.is_dir():
        return candidate.resolve()
    return None
