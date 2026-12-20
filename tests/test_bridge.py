"""Tests for discovery of the internal bridge app."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.toctoc.bridge import BridgeClient, BridgeError, LocalBridgeClient
from custom_components.toctoc.livekit import LiveKitError, async_integrated_credentials


async def test_internal_bridge_discovery(hass: HomeAssistant) -> None:
    hass.config.components.add("hassio")
    discovery = SimpleNamespace(
        service="toctoc",
        addon="local_toctoc_app",
        config={"url": "http://local-toctoc-app:8790", "secret": "secret"},
    )
    supervisor = SimpleNamespace(discovery=SimpleNamespace(list=AsyncMock(return_value=[discovery])))
    with (
        patch("homeassistant.components.hassio.handler.get_supervisor_client", return_value=supervisor),
        patch.object(BridgeClient, "_request", AsyncMock(return_value={"interphones": {}})) as request,
    ):
        client = LocalBridgeClient(hass, async_get_clientsession(hass))
        assert await client.health() == {"interphones": {}}
        assert request.await_args.args == ("GET", "/sante", None)


@pytest.mark.parametrize(
    "discoveries",
    [
        [],
        [SimpleNamespace(service="toctoc", addon="local_toctoc_pont", config={"url": "http://local-toctoc-pont:8790", "secret": "secret"})],
        [SimpleNamespace(service="other", addon="local_toctoc_app", config={"url": "http://local-toctoc-app:8790", "secret": "secret"})],
        [SimpleNamespace(service="toctoc", addon="local_toctoc_app", config={"url": "http://elsewhere:8790", "secret": "secret"})],
        [SimpleNamespace(service="toctoc", addon="local_toctoc_app", config={"url": "http://local-toctoc-app:8790", "secret": ""})],
    ],
)
async def test_internal_bridge_rejects_missing_or_invalid_discovery(
    hass: HomeAssistant, discoveries: list
) -> None:
    hass.config.components.add("hassio")
    supervisor = SimpleNamespace(discovery=SimpleNamespace(list=AsyncMock(return_value=discoveries)))
    with patch("homeassistant.components.hassio.handler.get_supervisor_client", return_value=supervisor):
        client = LocalBridgeClient(hass, async_get_clientsession(hass))
        with pytest.raises(BridgeError):
            await client.health()


async def test_integrated_livekit_discovery_validates_app_address(hass: HomeAssistant) -> None:
    hass.config.components.add("hassio")
    discovery = SimpleNamespace(
        service="toctoc",
        addon="local_toctoc_app",
        config={"livekit": {"url": "ws://local-toctoc-app:7880", "api_key": "key", "api_secret": "secret"}},
    )
    supervisor = SimpleNamespace(discovery=SimpleNamespace(list=AsyncMock(return_value=[discovery])))
    with patch("homeassistant.components.hassio.handler.get_supervisor_client", return_value=supervisor):
        assert await async_integrated_credentials(hass) == ("ws://local-toctoc-app:7880", "key", "secret")
        discovery.config["livekit"]["url"] = "ws://elsewhere:7880"
        with pytest.raises(LiveKitError):
            await async_integrated_credentials(hass)
