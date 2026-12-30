"""Live WeCom connections should survive validation and metadata edits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from app.atlasclaw.api import channels
from app.atlasclaw.channels.handlers.wecom import WeComHandler
from app.atlasclaw.channels.manager import ChannelManager
from app.atlasclaw.channels.models import ConnectionStatus


@pytest.mark.asyncio
async def test_validate_verify_and_save_live_config(tmp_path):
    manager = ChannelManager(tmp_path)
    config = {"bot_id": "robot", "bot_secret": "key", "webhook_url": "https://example.com/old"}
    handler = WeComHandler(config)
    handler._status = ConnectionStatus.CONNECTED
    handler._ws_client = SimpleNamespace(is_connected=True)
    ws_client = handler._ws_client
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
        assert (await channels.validate_config("wecom", data, None, manager, session, authz)).valid
        assert (await channels.verify_connection("wecom", "c", None, manager, session, authz)).valid
        probe.assert_not_awaited()
        new_config = {"bot_id": "robot", "secret": "key"}
        update = channels.ConnectionUpdateRequest(name="new", config=new_config)
        await channels.update_connection("wecom", "c", update, None, manager, session, authz)
        assert handler.config == new_config
        assert handler._ws_client is ws_client
        manager.stop_connection.assert_not_awaited()
        manager.schedule_background_initialize.assert_not_called()
        update.config = dict(config, bot_secret="changed")
        await channels.update_connection("wecom", "c", update, None, manager, session, authz)
        manager.stop_connection.assert_awaited_once_with("db-id", "wecom", "c")
        manager.schedule_background_initialize.assert_called_once_with("db-id", "wecom", "c")


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_ids", [{"node-b"}, {"node-a", "node-b"}, {"node-a"}, set()])
async def test_validate_config_checks_ha_owner_without_claiming(tmp_path, owner_ids):
    manager = ChannelManager(tmp_path, ha_enabled=True, runtime_node_id="node-a")
    manager.schedule_background_initialize = Mock()
    session = AsyncMock()
    authz = SimpleNamespace(user=SimpleNamespace(user_id="admin"), db_user=SimpleNamespace(id="db-id"))
    config = {"bot_id": "robot", "bot_secret": "key"}
    with (
        patch.object(channels, "ensure_channel_type_access"),
        patch.object(channels.ChannelRegistry, "get", return_value=WeComHandler),
        patch.object(channels.ChannelConfigService, "list_runtime_node_ids_by_user",
                     return_value=owner_ids) as owners,
        patch.object(channels.ChannelConfigService, "claim_unassigned_runtime_nodes_by_user") as claim,
        patch.object(manager, "has_healthy_matching_connection", return_value=False) as reuse,
        patch.object(WeComHandler, "validate_config",
                     return_value=SimpleNamespace(valid=True, errors=[])) as probe,
    ):
        data = channels.ConfigValidationRequest(config=config)
        if owner_ids and owner_ids != {"node-a"}:
            with pytest.raises(HTTPException) as exc:
                await channels.validate_config("wecom", data, None, manager, session, authz)
            assert exc.value.status_code == 409
            assert exc.value.detail == (
                f"User Channels belong to AtlasClaw runtime node(s) {', '.join(sorted(owner_ids))}; "
                "current node is node-a"
            )
            probe.assert_not_awaited()
            reuse.assert_not_awaited()
        else:
            assert (await channels.validate_config("wecom", data, None, manager, session, authz)).valid
            probe.assert_awaited_once_with(config)
        owners.assert_awaited_once_with(session, "db-id")
        claim.assert_not_awaited()
        session.commit.assert_not_awaited()
        manager.schedule_background_initialize.assert_not_called()
