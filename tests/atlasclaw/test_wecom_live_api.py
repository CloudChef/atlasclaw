"""Live WeCom connections should survive validation and metadata edits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.atlasclaw.api import channels
from app.atlasclaw.channels.handlers.wecom import WeComHandler
from app.atlasclaw.channels.manager import ChannelManager
from app.atlasclaw.channels.models import ConnectionStatus


@pytest.mark.asyncio
async def test_validate_verify_and_save_live_config(tmp_path):
    manager = ChannelManager(tmp_path)
    config = {"bot_id": "robot", "bot_secret": "key"}
    handler = WeComHandler(config)
    handler._status = ConnectionStatus.CONNECTED
    handler._ws_client = SimpleNamespace(is_connected=True)
    manager._active_connections["db-id:wecom:c"] = handler
    manager.stop_connection = AsyncMock()
    manager.schedule_background_initialize = Mock()
    authz = SimpleNamespace(user=SimpleNamespace(user_id="admin"), db_user=SimpleNamespace(id="db-id"))
    channel = SimpleNamespace(id="c", type="wecom", name="bot", is_active=True,
                              is_default=False, config=config)
    session = AsyncMock()
    with (
        patch.object(channels, "ensure_channel_type_access"),
        patch.object(channels.ChannelRegistry, "get", return_value=WeComHandler),
        patch.object(channels, "_ensure_owned_channel_connection", return_value=channel),
        patch.object(channels.ChannelConfigService, "update", return_value=channel),
        patch.object(WeComHandler, "validate_config") as probe,
    ):
        data = channels.ConfigValidationRequest(config=config)
        assert (await channels.validate_config("wecom", data, None, manager, authz)).valid
        authz.user.user_id = "db-id"
        assert (await channels.verify_connection("wecom", "c", None, manager, session, authz)).valid
        probe.assert_not_awaited()
        update = channels.ConnectionUpdateRequest(name="new", config=config)
        await channels.update_connection("wecom", "c", update, None, manager, session, authz)
        manager.stop_connection.assert_not_awaited()
        manager.schedule_background_initialize.assert_not_called()
        update.config = dict(config, bot_secret="changed")
        await channels.update_connection("wecom", "c", update, None, manager, session, authz)
        manager.stop_connection.assert_awaited_once_with("db-id", "wecom", "c")
        manager.schedule_background_initialize.assert_called_once_with("db-id", "wecom", "c")
