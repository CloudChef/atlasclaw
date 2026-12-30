"""Regression tests for channel owner identity resolution."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.atlasclaw.channels.manager import ChannelManager
from app.atlasclaw.channels.models import InboundMessage


@pytest.mark.asyncio
@pytest.mark.parametrize("identity_state", ["unavailable", "denied", "allowed", "no_db"])
async def test_inbound_identity_checked_before_ack_and_run(tmp_path, identity_state):
    manager = ChannelManager(tmp_path)
    handler = Mock()
    manager._active_connections["db-id:wecom:c"] = handler
    order = []

    async def acknowledge(*args, **kwargs):
        order.append("ack")

    async def run(**kwargs):
        order.append("run")
        if False:
            yield

    manager._acknowledge_message_received = AsyncMock(side_effect=acknowledge)
    manager._agent_runner = Mock(run=Mock(side_effect=run))
    authz = None if identity_state == "no_db" else SimpleNamespace()
    manager._resolve_inbound_identity = AsyncMock(
        return_value=(SimpleNamespace(user_id="admin"), authz),
        side_effect=PermissionError("Owner unavailable") if identity_state == "unavailable" else None,
    )
    message = InboundMessage(
        message_id="m", sender_id="sender", sender_name="Sender",
        chat_id="sender", channel_type="wecom", content="hello",
    )
    with (
        patch("app.atlasclaw.auth.guards.has_channel_type_access",
              return_value=identity_state == "allowed") as access,
        patch("app.atlasclaw.api.deps_context.get_api_context"),
        patch("app.atlasclaw.api.deps_context.build_scoped_deps",
              return_value=SimpleNamespace()),
    ):
        await manager._process_message_async("db-id", "wecom", "c", message)

    manager._resolve_inbound_identity.assert_awaited_once_with("db-id")
    if identity_state in {"unavailable", "no_db"}:
        access.assert_not_called()
    else:
        access.assert_called_once_with(authz, "wecom")
    if identity_state in {"unavailable", "denied"}:
        manager._acknowledge_message_received.assert_not_awaited()
        manager._agent_runner.run.assert_not_called()
    else:
        manager._acknowledge_message_received.assert_awaited_once_with(
            handler, channel_type="wecom", connection_id="c", message=message,
        )
        manager._agent_runner.run.assert_called_once()
        assert order == ["ack", "run"]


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
