"""Tests of the LiveKit client and trigger detection."""

import pytest

from homeassistant.core import Event, HomeAssistant, State
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.toctoc.intercom import is_press
from custom_components.toctoc.livekit import LiveKitAuthError, LiveKitClient

API = "https://livekit.example/twirp/livekit.RoomService"


@pytest.mark.parametrize(
    ("entity_id", "old", "new", "expected"),
    [
        ("binary_sensor.visiteur", "off", "on", True),
        ("binary_sensor.visiteur", "on", "off", False),
        ("binary_sensor.visiteur", "unavailable", "on", True),
        ("binary_sensor.visiteur", "on", "unavailable", False),
        ("event.bouton", "unknown", "2026-12-14T19:00:00+00:00", True),
        ("event.bouton", "2026-12-14T19:00:00+00:00", "2026-12-14T19:01:00+00:00", True),
        ("event.bouton", "unavailable", "2026-12-14T19:00:00+00:00", False),
        ("input_button.test", "2026-12-14T19:00:00+00:00", "unavailable", False),
    ],
)
def test_is_press(entity_id: str, old: str, new: str, expected: bool) -> None:
    event = Event(
        "state_changed",
        {"entity_id": entity_id, "old_state": State(entity_id, old), "new_state": State(entity_id, new)},
    )
    assert is_press(event) is expected


async def test_client_maps_http_responses(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    session = aioclient_mock.create_session(hass.loop)
    client = LiveKitClient(session, "wss://livekit.example", "cle", "secret")

    aioclient_mock.post(f"{API}/ListParticipants", status=404)
    assert await client.list_participants("absente") == []

    aioclient_mock.post(f"{API}/ListRooms", status=401)
    with pytest.raises(LiveKitAuthError):
        await client.list_rooms()
    await session.close()


async def test_integrated_server_uses_internal_api_url(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    session = aioclient_mock.create_session(hass.loop)
    client = LiveKitClient(
        session, "wss://public.example", "key", "secret-long-enough-for-this-test-case",
        internal_url="ws://local-toctoc-pont:7880",
    )
    aioclient_mock.post("http://local-toctoc-pont:7880/twirp/livekit.RoomService/ListRooms", json={"rooms": []})
    assert await client.list_rooms() == []
    assert client.url == "wss://public.example"
    await session.close()
