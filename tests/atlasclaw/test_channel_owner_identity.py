"""Regression tests for channel owner identity resolution."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.atlasclaw.channels.manager import ChannelManager


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_type,expected", [("local", "admin"), ("oidc", "db-id")])
async def test_channel_runtime_identity(tmp_path, auth_type, expected):
    manager = ChannelManager(tmp_path)
    owner = SimpleNamespace(id="db-id", username="admin", display_name=None,
                            is_active=True, auth_type=auth_type)
    with patch("app.atlasclaw.db.get_db_manager"), patch(
        "app.atlasclaw.db.orm.user.UserService.get_by_id", return_value=owner
    ), patch(
        "app.atlasclaw.auth.guards.resolve_authorization_context",
        return_value=SimpleNamespace(db_user=owner, role_identifiers=["member"]),
    ):
        user, authz = await manager._resolve_inbound_identity("db-id")
        assert user.user_id == expected
        assert user.roles == authz.role_identifiers == ["member"]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, SimpleNamespace(is_active=False)])
async def test_unavailable_owner_cannot_run_turn(tmp_path, owner):
    with patch("app.atlasclaw.db.get_db_manager"), patch(
        "app.atlasclaw.db.orm.user.UserService.get_by_id", return_value=owner
    ), pytest.raises(PermissionError):
        await ChannelManager(tmp_path)._resolve_inbound_identity("db-id")


@pytest.mark.asyncio
async def test_owner_lookup_failure_does_not_change_workspace(tmp_path):
    with patch("app.atlasclaw.db.get_db_manager"), patch(
        "app.atlasclaw.db.orm.user.UserService.get_by_id", side_effect=RuntimeError("offline")
    ), pytest.raises(RuntimeError, match="offline"):
        await ChannelManager(tmp_path)._resolve_inbound_identity("db-id")


@pytest.mark.asyncio
async def test_legacy_owners_backfill_and_restart(tmp_path):
    from datetime import datetime
    from unittest.mock import AsyncMock
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.atlasclaw.db.models import Base, ChannelModel, ChannelProvisioningSessionModel, UserModel
    from app.atlasclaw.db.orm.channel_config import ChannelConfigService

    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                UserModel(id="db-id", username="admin", auth_type="local"),
                UserModel(id="other", username="db-id", auth_type="local"),
                ChannelModel(id="c", user_id="admin", name="bot", type="wecom"),
                ChannelModel(id="off", user_id="db-id", name="off", type="wecom", is_active=False),
                ChannelProvisioningSessionModel(id="qr", user_id="admin", channel_type="wecom",
                    state_token="token", user_code="code", expires_at=datetime.utcnow()),
            ])
        async with sessions.begin() as session:
            await ChannelConfigService.backfill_local_owners(session)
            await ChannelConfigService.backfill_local_owners(session)
            assert (await session.get(ChannelProvisioningSessionModel, "qr")).user_id == "db-id"
            assert (await session.get(ChannelModel, "off")).user_id == "db-id"
        manager = ChannelManager(tmp_path)
        manager.initialize_connection = AsyncMock(return_value=True)
        with patch("app.atlasclaw.db.get_db_manager", return_value=SimpleNamespace(get_session=sessions)):
            await manager.start_enabled_connections()
        manager.initialize_connection.assert_awaited_once_with("db-id", "wecom", "c")
    finally:
        await engine.dispose()
