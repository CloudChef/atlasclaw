# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Pydantic schemas for API request/response validation.

These schemas are used for:
- API request body validation
- API response serialization
- Data transfer between layers
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, StringConstraints, field_validator
from app.atlasclaw.core.token_pool import validate_capabilities


# ============== Agent Schemas ==============


class AgentBase(BaseModel):
    """Base schema for Agent."""

    name: str = Field(..., min_length=1, max_length=100, description="Agent unique name")
    display_name: str = Field(..., min_length=1, max_length=200, description="Agent display name")
    identity: Optional[Dict[str, Any]] = Field(default=None, description="IDENTITY.md content")
    user: Optional[Dict[str, Any]] = Field(default=None, description="USER.md content")
    soul: Optional[Dict[str, Any]] = Field(default=None, description="SOUL.md content")
    memory: Optional[Dict[str, Any]] = Field(default=None, description="MEMORY.md content")
    is_active: bool = Field(default=True, description="Whether agent is active")


class AgentCreate(AgentBase):
    """Schema for creating a new Agent."""

    pass


class AgentUpdate(BaseModel):
    """Schema for updating an existing Agent."""

    display_name: Optional[str] = Field(default=None, max_length=200)
    identity: Optional[Dict[str, Any]] = None
    user: Optional[Dict[str, Any]] = None
    soul: Optional[Dict[str, Any]] = None
    memory: Optional[Dict[str, Any]] = None
    is_active: Optional[bool] = None


class AgentResponse(AgentBase):
    """Schema for Agent API response."""

    id: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AgentListResponse(BaseModel):
    """Schema for Agent list API response."""

    agents: List[AgentResponse]
    total: int


# ============== Token Schemas ==============


class TokenBase(BaseModel):
    """Base schema for Token."""

    name: str = Field(..., min_length=1, max_length=100, description="Token unique name")
    provider: str = Field(..., min_length=1, max_length=50, description="Provider name (e.g., openai, deepseek)")
    model: str = Field(..., min_length=1, max_length=100, description="Model name")
    base_url: Optional[str] = Field(default=None, max_length=500, description="API base URL")
    priority: int = Field(default=100, ge=0, le=1000, description="Token priority (higher = preferred)")
    weight: int = Field(default=100, ge=1, le=1000, description="Token weight for weighted selection")
    is_active: bool = Field(default=True, description="Whether token is active")


class TokenCreate(TokenBase):
    """Schema for creating a new Token."""

    api_key: Optional[str] = Field(default=None, description="API key (will be encrypted)")


class TokenUpdate(BaseModel):
    """Schema for updating an existing Token."""

    name: Optional[str] = Field(default=None, max_length=100)
    provider: Optional[str] = Field(default=None, max_length=50)
    model: Optional[str] = Field(default=None, max_length=100)
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_key: Optional[str] = Field(default=None, description="New API key (will be encrypted)")
    priority: Optional[int] = Field(default=None, ge=0, le=1000)
    weight: Optional[int] = Field(default=None, ge=1, le=1000)
    is_active: Optional[bool] = None


class TokenResponse(TokenBase):
    """Schema for Token API response."""

    id: str
    api_key_masked: Optional[str] = Field(default=None, description="Masked API key (e.g., sk-xxx...xxx)")
    rate_limit_remaining: Optional[int] = None
    rate_limit_reset: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class TokenListResponse(BaseModel):
    """Schema for Token list API response."""

    tokens: List[TokenResponse]
    total: int


# ============== Service Provider Config Schemas ==============


class ServiceProviderConfigBase(BaseModel):
    """Base schema for service provider instance config."""

    provider_type: str = Field(..., min_length=1, max_length=100, description="Provider type")
    instance_name: str = Field(..., min_length=1, max_length=100, description="Instance name")
    config: Dict[str, Any] = Field(default_factory=dict, description="Provider instance config")
    is_active: bool = Field(default=True, description="Whether this instance is active")


class ServiceProviderConfigCreate(ServiceProviderConfigBase):
    """Schema for creating a service provider instance config."""

    pass


class ServiceProviderConfigUpdate(BaseModel):
    """Schema for updating a service provider instance config."""

    provider_type: Optional[str] = Field(default=None, max_length=100)
    instance_name: Optional[str] = Field(default=None, max_length=100)
    config: Optional[Dict[str, Any]] = None
    is_active: Optional[bool] = None


class ServiceProviderConfigResponse(ServiceProviderConfigBase):
    """Schema for service provider instance config API response."""

    id: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ServiceProviderConfigListResponse(BaseModel):
    """Schema for service provider instance config list API response."""

    provider_configs: List[ServiceProviderConfigResponse]
    total: int


# ============== User Schemas ==============



class UserBase(BaseModel):
    """Base schema for User."""

    username: str = Field(..., min_length=1, max_length=100, description="Username")
    email: Optional[str] = Field(default=None, max_length=255, description="Email address")
    display_name: Optional[str] = Field(default=None, max_length=200, description="Display name")
    roles: Optional[Dict[str, Any]] = Field(default=None, description="User roles")
    auth_type: str = Field(default="local", max_length=100, description="Auth type: local or oidc:{provider_id}")
    is_active: bool = Field(default=True, description="Whether user is active")



class UserCreate(UserBase):
    """Schema for creating a new User."""

    password: Optional[str] = Field(default=None, min_length=1, description="Password (will be hashed)")


class UserUpdate(BaseModel):
    """Schema for updating an existing User."""

    email: Optional[str] = Field(default=None, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=200)
    password: Optional[str] = Field(default=None, min_length=1, description="New password")
    roles: Optional[Dict[str, Any]] = None
    auth_type: Optional[str] = Field(default=None, max_length=100)
    is_active: Optional[bool] = None
    avatar_url: Optional[str] = Field(default=None, max_length=500)



class UserResponse(UserBase):
    """Schema for User API response."""

    id: str
    is_admin: bool = Field(default=False, description="Effective admin state derived from roles")
    avatar_url: Optional[str] = None
    last_login_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class UserListResponse(BaseModel):
    """Schema for User list API response."""

    users: List[UserResponse]
    total: int


# ============== User Access Token Schemas ==============


class UserAccessTokenCreate(BaseModel):
    """Request schema for an administrator-owned opaque API token."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class UserAccessTokenResponse(BaseModel):
    """Safe token metadata that never includes a token digest or plaintext."""

    id: str
    name: str
    token_hint: str
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class UserAccessTokenCreatedResponse(UserAccessTokenResponse):
    """One-time token creation response containing plaintext."""

    token: str


class UserAccessTokenListResponse(BaseModel):
    """List response containing only safe token metadata."""

    tokens: List[UserAccessTokenResponse]
    total: int


# ============== Role Schemas ==============


class RoleBase(BaseModel):
    """Base schema for Role."""

    name: str = Field(..., min_length=1, max_length=100, description="Role display name")
    identifier: str = Field(..., min_length=1, max_length=100, description="Stable role identifier")
    description: Optional[str] = Field(default=None, max_length=500, description="Role description")
    permissions: Dict[str, Any] = Field(default_factory=dict, description="Role permissions payload")
    is_active: bool = Field(default=True, description="Whether role is active")

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        """Normalize and validate role identifiers."""
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("Identifier cannot be empty")
        allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_-")
        if any(ch not in allowed for ch in normalized):
            raise ValueError("Identifier may contain only lowercase letters, numbers, '-' and '_'")
        return normalized


class RoleCreate(RoleBase):
    """Schema for creating a new Role."""

    pass


class RoleUpdate(BaseModel):
    """Schema for updating an existing Role."""

    name: Optional[str] = Field(default=None, max_length=100)
    identifier: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    permissions: Optional[Dict[str, Any]] = None
    is_active: Optional[bool] = None

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, value: Optional[str]) -> Optional[str]:
        """Normalize and validate role identifiers when provided."""
        if value is None:
            return value
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("Identifier cannot be empty")
        allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_-")
        if any(ch not in allowed for ch in normalized):
            raise ValueError("Identifier may contain only lowercase letters, numbers, '-' and '_'")
        return normalized


class RoleResponse(RoleBase):
    """Schema for Role API response."""

    id: str
    is_builtin: bool = Field(default=False, description="Whether role is a built-in system role")
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class RoleListResponse(BaseModel):
    """Schema for Role list API response."""

    roles: List[RoleResponse]
    total: int


class ProfileUpdate(BaseModel):
    """Schema for user self-service profile update."""

    display_name: Optional[str] = Field(None, max_length=200)
    email: Optional[str] = Field(None, max_length=255)
    avatar_url: Optional[str] = Field(None, max_length=500)


class PasswordChange(BaseModel):
    """Schema for user password change."""

    current_password: str
    new_password: str = Field(min_length=1)


class UserProviderSettingUpdate(BaseModel):
    """Schema for updating the authenticated user's provider credentials."""

    provider_type: str = Field(..., min_length=1, max_length=100, description="Provider type")
    instance_name: str = Field(..., min_length=1, max_length=100, description="Template instance name")
    config: Dict[str, Any] = Field(default_factory=dict, description="User-owned provider credential config")


class UserProviderSettingItem(BaseModel):
    """Single user-scoped provider credential record."""

    configured: bool = Field(default=True, description="Whether credentials are configured")
    config: Dict[str, Any] = Field(default_factory=dict, description="User-owned provider credential config")
    updated_at: Optional[str] = Field(default=None, description="Last updated timestamp")


class UserProviderSettingsResponse(BaseModel):
    """Schema for the authenticated user's provider credentials."""

    providers: Dict[str, Dict[str, UserProviderSettingItem]] = Field(
        default_factory=dict,
        description="Provider credentials grouped by provider type and template instance",
    )


# ============== Channel Schemas ==============


class ChannelBase(BaseModel):
    """Base schema for Channel."""

    name: str = Field(..., min_length=1, max_length=100, description="Channel name")
    type: str = Field(..., min_length=1, max_length=50, description="Channel type (feishu, dingtalk, wecom, etc.)")
    config: Optional[Dict[str, Any]] = Field(default=None, description="Channel-specific configuration")
    is_active: bool = Field(default=True, description="Whether channel is active")
    is_default: bool = Field(default=False, description="Whether this is the default channel for this type")


class ChannelCreate(ChannelBase):
    """Schema for creating a new Channel."""

    user_id: Optional[str] = Field(default=None, description="Owner user ID")


class ChannelUpdate(BaseModel):
    """Schema for updating an existing Channel."""

    name: Optional[str] = Field(default=None, max_length=100)
    type: Optional[str] = Field(default=None, max_length=50)
    config: Optional[Dict[str, Any]] = None
    is_active: Optional[bool] = None
    is_default: Optional[bool] = None
    user_id: Optional[str] = None


class ChannelResponse(ChannelBase):
    """Schema for Channel API response."""

    id: str
    user_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ChannelListResponse(BaseModel):
    """Schema for Channel list API response."""

    channels: List[ChannelResponse]
    total: int


# ============== Model Config Schemas ==============


class ModelConfigCreate(BaseModel):
    """Schema for creating a new Model Config."""

    name: str = Field(..., min_length=1, max_length=100, description="Model unique name")
    display_name: Optional[str] = Field(default=None, max_length=200, description="Model display name")
    provider: str = Field(..., min_length=1, max_length=50, description="Provider name (e.g., openai, anthropic)")
    model_id: str = Field(..., min_length=1, max_length=200, description="Actual model identifier sent to API")
    base_url: Optional[str] = Field(default=None, max_length=500, description="API base URL")
    api_key: Optional[str] = Field(default=None, description="API key (will be encrypted)")
    api_type: str = Field(default="openai", max_length=20, description="API type: openai or anthropic")
    context_window: int = Field(default=128000, ge=1, description="Context window size")
    max_tokens: int = Field(default=4096, ge=1, description="Maximum output tokens")
    temperature: float = Field(default=0.7, ge=0.0, le=2.0, description="Temperature for generation")
    description: Optional[str] = Field(default=None, description="Model description")
    capabilities: Optional[Dict[str, Any]] = Field(default=None, description="Model capabilities as JSON")
    _validate_capabilities = field_validator("capabilities")(validate_capabilities)
    priority: int = Field(default=0, ge=0, description="Model priority")
    weight: int = Field(default=100, ge=1, le=1000, description="Model weight for weighted selection")
    is_active: bool = Field(default=True, description="Whether model is active")
    config: Optional[Dict[str, Any]] = Field(default=None, description="Extra configuration as JSON")


class ModelConfigUpdate(BaseModel):
    """Schema for updating an existing Model Config."""

    display_name: Optional[str] = Field(default=None, max_length=200)
    provider: Optional[str] = Field(default=None, max_length=50)
    model_id: Optional[str] = Field(default=None, max_length=200)
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_key: Optional[str] = Field(default=None, description="New API key (will be encrypted)")
    api_type: Optional[str] = Field(default=None, max_length=20)
    context_window: Optional[int] = Field(default=None, ge=1)
    max_tokens: Optional[int] = Field(default=None, ge=1)
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    description: Optional[str] = None
    capabilities: Optional[Dict[str, Any]] = None
    _validate_capabilities = field_validator("capabilities")(validate_capabilities)
    priority: Optional[int] = Field(default=None, ge=0)
    weight: Optional[int] = Field(default=None, ge=1, le=1000)
    is_active: Optional[bool] = None
    config: Optional[Dict[str, Any]] = None


class ModelConfigResponse(BaseModel):
    """Schema for Model Config API response."""

    id: str
    source: Literal["database"] = "database"
    read_only: Literal[False] = False
    name: str
    display_name: Optional[str] = None
    provider: str
    model_id: str
    base_url: Optional[str] = None
    api_key_masked: Optional[str] = Field(default=None, description="Masked API key (e.g., sk-xxx...xxx)")
    has_api_key: bool = Field(default=False, description="Whether a non-placeholder API key is stored")
    credential_status: Literal["configured", "unbound"] = Field(
        default="configured",
        description="Whether usable model credentials are bound",
    )
    api_type: str
    context_window: int
    max_tokens: int
    temperature: float
    description: Optional[str] = None
    capabilities: Optional[Dict[str, Any]] = None
    priority: int
    weight: int
    is_active: bool
    config: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FileModelConfigResponse(BaseModel):
    """Allowlisted, read-only view of a model loaded from deployment configuration."""

    id: str
    name: str
    source: Literal["config_file"] = "config_file"
    read_only: Literal[True] = True
    provider: str
    model_id: str
    base_url: str
    api_key_masked: Optional[str] = None
    has_api_key: bool = False
    credential_status: Literal["configured", "unbound"] = "configured"
    api_type: str
    context_window: Optional[int] = None
    max_tokens: Optional[int] = None
    temperature: float
    capabilities: Dict[str, Any] = Field(default_factory=dict)
    priority: int
    weight: int
    is_active: bool


class ModelConfigListResponse(BaseModel):
    """Schema for Model Config list API response."""

    model_configs: List[ModelConfigResponse]
    total: int
    file_models: List[FileModelConfigResponse] = Field(default_factory=list)


class ModelConfigVerifyRequest(BaseModel):
    """Schema for testing connectivity of a draft or saved Model Config."""

    model_config_id: Optional[str] = Field(
        default=None,
        description="Existing DB model config ID to reuse stored API key when api_key is omitted",
    )
    provider: str = Field(..., min_length=1, max_length=50)
    model_id: str = Field(..., min_length=1, max_length=200)
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_key: Optional[str] = Field(default=None)
    api_type: Optional[str] = Field(default=None, max_length=20)


class ModelConfigVerifyResponse(BaseModel):
    """Result of testing connectivity to an LLM model endpoint."""

    ok: bool
    latency_ms: int = 0
    resolved_model: Optional[str] = None
    error_code: Optional[str] = None
    detail: str = ""


# ============== Pagination Schemas ==============


class PaginationParams(BaseModel):
    """Pagination parameters for list endpoints."""

    page: int = Field(default=1, ge=1, description="Page number")
    page_size: int = Field(default=20, ge=1, le=100, description="Items per page")

    @property
    def offset(self) -> int:
        """Calculate offset for database query."""
        return (self.page - 1) * self.page_size
