# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""SQLAlchemy ORM models for AtlasClaw database entities.

Models:
- AgentModel: Agent configuration storage
- TokenModel: Token/API key configuration
- UserModel: User accounts
- ChannelModel: User channel configurations
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, JSON, UniqueConstraint

from sqlalchemy.dialects.mysql import JSON as MySQLJSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.atlasclaw.db.database import Base


def generate_uuid() -> str:
    """Generate a UUID string."""
    return str(uuid.uuid4())


def _utcnow_naive() -> datetime:
    """Return a naive UTC timestamp for the database's existing DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _extract_role_identifiers(raw_roles: Any) -> list[str]:
    """Normalize role identifiers from JSON-backed role storage."""
    if isinstance(raw_roles, dict):
        return [str(identifier) for identifier, enabled in raw_roles.items() if bool(enabled)]
    if isinstance(raw_roles, list):
        return [str(identifier) for identifier in raw_roles if str(identifier).strip()]
    return []


class AgentModel(Base):
    """Agent configuration stored in database.

    Stores agent identity, user context, soul, and memory configuration.
    """

    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)

    # Agent configuration as JSON
    identity: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    user: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    soul: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    memory: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

    # Metadata
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<AgentModel(id={self.id}, name={self.name})>"


class TokenModel(Base):
    """Token/API key configuration for LLM providers.

    Supports multiple tokens per provider with priority and weight-based selection.
    API keys are stored encrypted.
    """

    __tablename__ = "tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)

    # Provider configuration
    provider: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    base_url: Mapped[str] = mapped_column(String(500), nullable=True)
    api_key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Selection configuration
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    weight: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Rate limit state (populated from API headers)
    rate_limit_remaining: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rate_limit_reset: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Metadata
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<TokenModel(id={self.id}, name={self.name}, provider={self.provider})>"


class ServiceProviderConfigModel(Base):
    """Service provider instance configuration stored in database."""

    __tablename__ = "service_provider_configs"
    __table_args__ = (
        UniqueConstraint("provider_type", "instance_name", name="uq_provider_instance"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)

    provider_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    instance_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    config: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<ServiceProviderConfigModel(id={self.id}, "
            f"provider_type={self.provider_type}, instance_name={self.instance_name})>"
        )


class UserProviderConfigModel(Base):
    """Per-user provider credentials stored encrypted at rest in database."""

    __tablename__ = "user_provider_configs"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "provider_type",
            "instance_name",
            name="uq_user_provider_instance",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_type: Mapped[str] = mapped_column(String(100), nullable=False)
    instance_name: Mapped[str] = mapped_column(String(100), nullable=False)
    config: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow_naive, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow_naive, onupdate=_utcnow_naive, nullable=False
    )


class UserModel(Base):
    """User account for authentication and authorization.

    Passwords are stored as bcrypt hashes.
    """


    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("auth_type", "username", name="uq_users_auth_type_username"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    username: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), unique=True, nullable=True, index=True)
    password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    auth_type: Mapped[str] = mapped_column(String(100), nullable=False, default="local", index=True)

    # Roles and permissions
    roles: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)


    # Status
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Profile
    display_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    avatar_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Metadata
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    # Relationships
    channels: Mapped[list["ChannelModel"]] = relationship(
        "ChannelModel", back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def is_admin(self) -> bool:
        """Return the effective admin state derived from assigned roles."""
        return any(identifier.lower() == "admin" for identifier in _extract_role_identifiers(self.roles))

    def __repr__(self) -> str:
        return f"<UserModel(id={self.id}, username={self.username})>"


class UserAccessTokenModel(Base):
    """Long-lived opaque API token bound to one AtlasClaw user.

    Only a SHA-256 digest and a non-secret display hint are persisted. The
    plaintext token is returned once when it is created.
    """

    __tablename__ = "user_access_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    token_digest: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    token_hint: Mapped[str] = mapped_column(String(32), nullable=False)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<UserAccessTokenModel(id={self.id}, user_id={self.user_id})>"


class RoleModel(Base):
    """Role definition for permission management."""

    __tablename__ = "roles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    identifier: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    permissions: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<RoleModel(id={self.id}, identifier={self.identifier})>"


class ChannelModel(Base):
    """User channel configuration.

    Stores configuration for different access channels (WebSocket, SSE, REST, etc.).
    """

    __tablename__ = "channels"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)  # feishu, dingtalk, wecom, etc.

    # Channel-specific configuration
    config: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

    # Status
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    runtime_node_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        index=True,
    )

    # Metadata
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    # Relationships
    user: Mapped[Optional["UserModel"]] = relationship("UserModel", back_populates="channels")

    def __repr__(self) -> str:
        return f"<ChannelModel(id={self.id}, name={self.name}, type={self.type})>"


class ChannelProvisioningSessionModel(Base):
    """Short-lived channel provisioning session persisted for external callbacks."""

    __tablename__ = "channel_provisioning_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    channel_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    state_token: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    user_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False, index=True)

    qr_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    qr_image_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    instructions_i18n_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    connection_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    connection_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    platform_state: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    refresh_after_seconds: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<ChannelProvisioningSessionModel(id={self.id}, channel_type={self.channel_type})>"


class AuditLogModel(Base):
    """Audit log for tracking database changes.

    Records create/update/delete operations on all entities.
    """

    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)

    # What was changed
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(20), nullable=False)  # CREATE, UPDATE, DELETE

    # Who made the change
    user_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)

    # Change details
    old_value: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    new_value: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

    # Metadata
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self) -> str:
        return f"<AuditLogModel(id={self.id}, entity={self.entity_type}:{self.entity_id}, action={self.action})>"


class ChatAttachmentModel(Base):
    """Private attachment metadata; payload bytes remain in the user workspace."""

    __tablename__ = "chat_attachments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    session_key: Mapped[str] = mapped_column(Text)
    session_hash: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16), default="image")
    extension: Mapped[str] = mapped_column(String(16), default="")
    size: Mapped[int] = mapped_column(Integer)
    width: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64))
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bound: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ModelUsageModel(Base):
    """Private per-call usage snapshots without prompts or API credentials."""

    __tablename__ = "model_usage"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    session_key: Mapped[str] = mapped_column(Text)
    model_config_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(255))
    token_id: Mapped[str] = mapped_column(String(100))
    key_label: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(255))
    input_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    duration_ms: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class CapabilityModelPolicyModel(Base):
    """Global model policy or activation override for a Provider or Skill target."""

    __tablename__ = "capability_model_policies"
    __table_args__ = (
        UniqueConstraint(
            "target_kind",
            "provider_type",
            "instance_name",
            "skill_id",
            name="uq_capability_model_policy_target",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    target_kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provider_type: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    instance_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    skill_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # NULL means use the Provider's existing active state/configuration.
    enabled: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    model_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="inherit")
    allowed_model_refs: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    default_model_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow_naive, onupdate=_utcnow_naive, nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<CapabilityModelPolicyModel(id={self.id}, target_kind={self.target_kind}, "
            f"provider_type={self.provider_type}, instance_name={self.instance_name}, "
            f"skill_id={self.skill_id}, revision={self.revision})>"
        )


class ModelConfigModel(Base):
    """Model configuration for LLM models.

    Stores configuration for different LLM models including API settings,
    token limits, and capabilities.
    """

    __tablename__ = "model_configs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    display_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    # Provider configuration
    provider: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    base_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    api_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    api_type: Mapped[str] = mapped_column(String(20), default="openai", nullable=False)

    # Model parameters
    context_window: Mapped[int] = mapped_column(Integer, default=128000, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, default=4096, nullable=False)
    temperature: Mapped[float] = mapped_column(Float, default=0.7, nullable=False)

    # Description and capabilities
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    capabilities_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Selection configuration
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    weight: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Extra configuration
    config_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Metadata
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<ModelConfigModel(id={self.id}, name={self.name}, provider={self.provider})>"


class ExtensionCacheEntryModel(Base):
    """A shared JSON result or a time-limited claim to calculate one."""

    __tablename__ = "extension_cache_entries"
    namespace: Mapped[str] = mapped_column(String(191), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    checked_at: Mapped[Optional[int]] = mapped_column(BigInteger)
    payload: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True))
    lease_owner: Mapped[Optional[str]] = mapped_column(String(32))
    lease_until: Mapped[Optional[int]] = mapped_column(BigInteger)
