"""Tests of the call lifecycle, entities and join API."""

from datetime import timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from freezegun.api import FrozenDateTimeFactory
import jwt
import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.toctoc.bridge import BridgeError
from custom_components.toctoc.const import BRIDGE_IDENTITY, DOMAIN

from .conftest import SERVER

TRIGGER = "binary_sensor.sonnette_visiteur"


def entity_id(hass: HomeAssistant, domain: str, key: str) -> str:
    found = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"porte_{key}")
    assert found
    return found


async def advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def ring(hass: HomeAssistant) -> None:
    hass.states.async_set(TRIGGER, "on")
    await hass.async_block_till_done()
    hass.states.async_set(TRIGGER, "off")
    await hass.async_block_till_done()


async def test_answered_call_ends_when_last_participant_leaves(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    bridge: dict[str, AsyncMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    sensor = entity_id(hass, "sensor", "call_state")
    event = entity_id(hass, "event", "call")
    assert hass.states.get(sensor).state == "idle"

    await ring(hass)
    state = hass.states.get(sensor)
    assert state.state == "ringing"
    room = state.attributes["salle"]
    assert hass.states.get(event).attributes["event_type"] == "appel_demarre"

    payload = bridge["start"].await_args.args[0]
    assert payload["room"] == room
    assert payload["talk_stream"] == "sonnette_brut"
    assert payload["interphone"] == "porte"
    claims = jwt.decode(payload["token"], SERVER["api_secret"], algorithms=["HS256"])
    assert claims["sub"] == BRIDGE_IDENTITY
    assert claims["video"]["room"] == room

    # A second press while ringing does not create another call.
    await ring(hass)
    assert bridge["start"].await_count == 1

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY, "name": "Porte"},
        {"identity": "ha-1", "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)
    state = hass.states.get(sensor)
    assert state.state == "in_call"
    assert state.attributes["repondu_par"] == "Mehdi"
    assert hass.states.get(event).attributes["event_type"] == "appel_repondu"

    # Answered calls are not missed when the ring timeout passes.
    await advance(hass, freezer, 30)
    assert hass.states.get(sensor).state == "in_call"

    livekit["list_participants"].return_value = [{"identity": BRIDGE_IDENTITY}]
    await advance(hass, freezer, 3)
    state = hass.states.get(sensor)
    assert state.state == "idle"
    assert state.attributes["dernier_appel"]["resultat"] == "termine"
    assert state.attributes["dernier_appel"]["repondu_par"] == "Mehdi"
    assert hass.states.get(event).attributes["event_type"] == "appel_termine"
    bridge["stop"].assert_awaited_once_with(room)
    livekit["delete_room"].assert_awaited_once_with(room)


async def test_bridge_keeps_intercom_video_open(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    bridge: dict[str, AsyncMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    sensor = entity_id(hass, "sensor", "bridge_video")
    # The first check pushes the settings the bridge does not have yet.
    bridge["configure"].assert_awaited_once_with("porte", "http://frigate:5000", "sonnette_sub")
    assert hass.states.get(sensor).state == "connecting"

    ready = {"go2rtc_url": "http://frigate:5000", "video_stream": "sonnette_sub", "etat": "pret", "erreur": None}
    bridge["health"].return_value = {"interphones": {"porte": ready}}
    await advance(hass, freezer, 30)
    assert hass.states.get(sensor).state == "ready"
    assert bridge["configure"].await_count == 1

    bridge["health"].side_effect = BridgeError("Pont injoignable")
    await advance(hass, freezer, 30)
    assert hass.states.get(sensor).state == "unreachable"

    # A restarted bridge has forgotten the intercom: it gets the settings again.
    bridge["health"].side_effect = None
    bridge["health"].return_value = {"appels": [], "interphones": {}}
    await advance(hass, freezer, 30)
    assert bridge["configure"].await_count == 2

    assert await hass.config_entries.async_unload(entry.entry_id)
    bridge["remove"].assert_awaited_once_with("porte")


async def test_unanswered_call_is_missed(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    sensor = entity_id(hass, "sensor", "call_state")
    await ring(hass)
    livekit["list_participants"].return_value = [{"identity": BRIDGE_IDENTITY}]

    # A new press while ringing restarts the ring timeout.
    await advance(hass, freezer, 20)
    await ring(hass)
    await advance(hass, freezer, 20)
    assert hass.states.get(sensor).state == "ringing"

    await advance(hass, freezer, 11)

    state = hass.states.get(sensor)
    assert state.state == "idle"
    assert state.attributes["dernier_appel"]["resultat"] == "manque"
    assert hass.states.get(entity_id(hass, "event", "call")).attributes["event_type"] == "appel_manque"


async def test_buttons_ring_and_hang_up(
    hass: HomeAssistant, entry: MockConfigEntry, livekit: dict[str, AsyncMock]
) -> None:
    sensor = entity_id(hass, "sensor", "call_state")
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", "ring")}, blocking=True
    )
    assert hass.states.get(sensor).state == "ringing"
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", "hang_up")}, blocking=True
    )
    state = hass.states.get(sensor)
    assert state.state == "idle"
    assert state.attributes["dernier_appel"]["resultat"] == "annule"
    livekit["delete_room"].assert_awaited_once()


async def test_unload_closes_active_call(
    hass: HomeAssistant, entry: MockConfigEntry, livekit: dict[str, AsyncMock]
) -> None:
    await ring(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    livekit["delete_room"].assert_awaited_once()


async def test_join_over_websocket(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    hass_admin_user: MockUser,
) -> None:
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "toctoc/join", "intercom_id": "porte"})
    response = await client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "no_active_call"

    await ring(hass)
    await client.send_json_auto_id({"type": "toctoc/join", "intercom_id": "porte"})
    response = await client.receive_json()
    assert response["success"]
    result = response["result"]
    claims = jwt.decode(result["token"], SERVER["api_secret"], algorithms=["HS256"])
    assert result["url"] == SERVER["livekit_url"]
    assert claims["sub"].startswith(f"ha-{hass_admin_user.id}-")
    assert claims["video"]["room"] == result["room"]
    assert claims["video"]["roomJoin"] is True

    await client.send_json_auto_id({"type": "toctoc/join", "intercom_id": "inconnu"})
    assert (await client.receive_json())["error"]["code"] == "not_found"


async def test_preview_watches_without_answering(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    hass_ws_client: WebSocketGenerator,
    hass_admin_user: MockUser,
    freezer: FrozenDateTimeFactory,
) -> None:
    sensor = entity_id(hass, "sensor", "call_state")
    client = await hass_ws_client(hass)
    await ring(hass)
    await client.send_json_auto_id({"type": "toctoc/preview", "intercom_id": "porte"})
    result = (await client.receive_json())["result"]
    claims = jwt.decode(result["token"], SERVER["api_secret"], algorithms=["HS256"])
    assert result["bridge"] == BRIDGE_IDENTITY
    assert claims["video"]["room"] == hass.states.get(sensor).attributes["salle"]
    assert claims["video"]["canPublish"] is False
    assert claims["video"]["canPublishData"] is False
    assert claims["video"]["hidden"] is True

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": claims["sub"], "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)
    assert hass.states.get(sensor).state == "ringing"
    await advance(hass, freezer, 30)
    assert hass.states.get(sensor).attributes["dernier_appel"]["resultat"] == "manque"


async def test_subscribe_follows_calls_for_non_admin(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id({"type": "toctoc/subscribe"})
    assert (await client.receive_json())["success"]

    async def intercoms() -> list[dict]:
        return (await client.receive_json())["event"]["intercoms"]

    [porte] = await intercoms()
    assert porte["id"] == "porte"
    assert porte["name"] == "Porte"
    assert porte["state"] == "idle"
    assert porte["room"] is None
    assert porte["video"] is True

    await ring(hass)
    [porte] = await intercoms()
    assert porte["state"] == "ringing"
    assert porte["room"].startswith("toctoc-porte-")

    livekit["list_participants"].return_value = [{"identity": "ha-abc-1a2b3c", "name": "Mehdi"}]
    await advance(hass, freezer, 3)
    [porte] = await intercoms()
    assert porte["state"] == "in_call"
    assert porte["answered_by"] == "Mehdi"
    assert porte["participants"] == ["Mehdi"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await intercoms() == []


async def test_join_service_returns_token_for_calling_user(
    hass: HomeAssistant, entry: MockConfigEntry, hass_read_only_user: MockUser
) -> None:
    sensor = entity_id(hass, "sensor", "call_state")
    await ring(hass)
    result = await hass.services.async_call(
        DOMAIN,
        "join",
        {"entity_id": sensor},
        blocking=True,
        return_response=True,
        context=Context(user_id=hass_read_only_user.id),
    )
    claims = jwt.decode(result["token"], SERVER["api_secret"], algorithms=["HS256"])
    assert claims["sub"].startswith(f"ha-{hass_read_only_user.id}-")
    meet = urlsplit(result["meet_url"])
    assert f"{meet.scheme}://{meet.netloc}{meet.path}" == "https://meet.livekit.io/custom"
    assert parse_qs(meet.query) == {
        "liveKitUrl": [SERVER["livekit_url"]],
        "token": [result["token"]],
    }

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "join", {"entity_id": sensor}, blocking=True, return_response=True
        )
