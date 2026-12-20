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

from custom_components.toctoc.bridge import BridgeClient, BridgeError
from custom_components.toctoc.const import (
    BRIDGE_IDENTITY,
    DOMAIN,
    JOIN_TOKEN_TTL,
    MEET_TOKEN_TTL,
    VIEWER_TOKEN_TTL,
)

from .conftest import SERVER

TRIGGER = "binary_sensor.sonnette_visiteur"
# Permanent room of the "Porte" intercom (subentry "porte").
ROOM = "toctoc-porte-port"


async def test_face_tracking_info_defaults_and_configured_values(entry: MockConfigEntry) -> None:
    intercom = entry.runtime_data.intercoms["porte"]
    keys = ("face_tracking_mobile", "face_tracking_pc", "face_tracking_debug")
    assert tuple(intercom.info()[key] for key in keys) == (True, False, False)
    intercom.config = {**intercom.config, **dict(zip(keys, (False, True, True)))}
    assert tuple(intercom.info()[key] for key in keys) == (False, True, True)


def entity_id(hass: HomeAssistant, domain: str, key: str) -> str:
    found = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"porte_{key}")
    assert found
    return found


async def advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def joined(entry: MockConfigEntry, user_id: str = "abc") -> str:
    """Identity of someone given a token for the active call, as by toctoc/join."""
    identity = f"ha-{user_id}-1a2b3c"
    entry.runtime_data.intercoms["porte"].call.identities.add(identity)
    return identity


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
    # Someone left over from an earlier call, and a preview: neither answers the new call.
    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": "ha-ancien-1a2b3c", "name": "Ancien"},
        {"identity": "apercu-abc-1a2b3c", "name": "Mehdi"},
    ]

    await ring(hass)
    state = hass.states.get(sensor)
    assert state.state == "ringing"
    assert state.attributes["salle"] == ROOM
    key = state.attributes["appel"]
    assert hass.states.get(event).attributes["event_type"] == "appel_demarre"
    # The bridge is already in the permanent room: the call only opens its audio.
    bridge["start_call"].assert_awaited_with(
        "porte", {"appel": key, "audio_stream": "sonnette", "talk_stream": "sonnette_brut"}
    )

    # A second press while ringing does not create another call.
    await ring(hass)
    assert hass.states.get(sensor).attributes["appel"] == key
    await advance(hass, freezer, 3)
    assert hass.states.get(sensor).state == "ringing"

    identity = joined(entry)
    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY, "name": "Porte"},
        {"identity": identity, "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)
    state = hass.states.get(sensor)
    assert state.state == "in_call"
    assert state.attributes["repondu_par"] == "Mehdi"
    assert hass.states.get(event).attributes["event_type"] == "appel_repondu"

    # Answered calls are not missed when the ring timeout passes.
    await advance(hass, freezer, 30)
    assert hass.states.get(sensor).state == "in_call"

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": "ha-ancien-1a2b3c"},
    ]
    await advance(hass, freezer, 3)
    state = hass.states.get(sensor)
    assert state.state == "idle"
    assert state.attributes["salle"] is None
    assert state.attributes["dernier_appel"]["resultat"] == "termine"
    assert state.attributes["dernier_appel"]["repondu_par"] == "Mehdi"
    assert hass.states.get(event).attributes["event_type"] == "appel_termine"
    # The room stays for the next call: only its audio closes and the users leave.
    bridge["end_call"].assert_awaited_once_with("porte")
    livekit["remove_participant"].assert_awaited_once_with(ROOM, "ha-ancien-1a2b3c")


def ready(left: int = 3500, call: str | None = None) -> dict:
    """Bridge status of an intercom whose video and room are ready."""
    return {
        "go2rtc_url": "http://frigate:5000",
        "video_stream": "sonnette_sub",
        "etat": "pret",
        "erreur": None,
        "salle": {"nom": ROOM, "etat": "connecte", "erreur": None, "jeton_restant": left},
        "appel": call,
    }


async def test_integrated_livekit_uses_internal_url_only_for_local_bridge(
    entry: MockConfigEntry, bridge: dict[str, AsyncMock]
) -> None:
    intercom = entry.runtime_data.intercoms["porte"]
    intercom.livekit.internal_url = "ws://local-toctoc-pont:7880"
    await intercom._async_configure()
    assert bridge["configure"].await_args.args[1]["livekit_url"] == "ws://local-toctoc-pont:7880"
    intercom.bridge = BridgeClient(intercom.bridge.session, "http://developer:8790", "secret")
    await intercom._async_configure()
    assert bridge["configure"].await_args.args[1]["livekit_url"] == SERVER["livekit_url"]


async def test_bridge_stays_in_permanent_room(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    bridge: dict[str, AsyncMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    sensor = entity_id(hass, "sensor", "bridge_video")
    # The first check gives the bridge the video settings, the room and its token.
    bridge["configure"].assert_awaited_once()
    intercom, config = bridge["configure"].await_args.args
    assert intercom == "porte"
    assert config["go2rtc_url"] == "http://frigate:5000"
    assert config["video_stream"] == "sonnette_sub"
    assert config["livekit_url"] == SERVER["livekit_url"]
    assert config["room"] == ROOM
    assert "reconnecter" not in config
    claims = jwt.decode(config["token"], SERVER["api_secret"], algorithms=["HS256"])
    assert claims["sub"] == BRIDGE_IDENTITY
    assert claims["video"]["room"] == ROOM
    assert claims["video"]["canPublishSources"] == ["camera", "microphone"]
    assert claims["video"]["canPublishData"] is False
    assert hass.states.get(sensor).state == "connecting"

    bridge["health"].return_value = {"interphones": {"porte": ready()}}
    livekit["list_participants"].return_value = [{"identity": BRIDGE_IDENTITY}]
    await advance(hass, freezer, 30)
    state = hass.states.get(sensor)
    assert state.state == "ready"
    assert state.attributes["salle"] == ROOM
    assert state.attributes["etat_salle"] == "connecte"
    assert bridge["configure"].await_count == 1

    # At rest, users still in the room are disconnected.
    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": "ha-abc-1a2b3c"},
        {"identity": "apercu-abc-1a2b3c"},
    ]
    await advance(hass, freezer, 30)
    livekit["remove_participant"].assert_awaited_once_with(ROOM, "ha-abc-1a2b3c")

    # The bridge thinks it is connected but LiveKit no longer has it: it reconnects.
    livekit["list_participants"].return_value = []
    await advance(hass, freezer, 30)
    assert bridge["configure"].await_args.args[1]["reconnecter"] is True

    # Half of its token used: the bridge gets a new one.
    livekit["list_participants"].return_value = [{"identity": BRIDGE_IDENTITY}]
    bridge["health"].return_value = {"interphones": {"porte": ready(left=1000)}}
    count = bridge["configure"].await_count
    await advance(hass, freezer, 30)
    assert bridge["configure"].await_count == count + 1
    assert "reconnecter" not in bridge["configure"].await_args.args[1]

    # A call still open in the bridge after HA restarted is closed, freeing the talk channel.
    bridge["health"].return_value = {"interphones": {"porte": ready(call="ABCD")}}
    await advance(hass, freezer, 30)
    bridge["end_call"].assert_awaited_once_with("porte")

    bridge["health"].side_effect = BridgeError("Pont injoignable")
    await advance(hass, freezer, 30)
    assert hass.states.get(sensor).state == "unreachable"

    # A restarted bridge has forgotten the intercom: it gets the settings again.
    bridge["health"].side_effect = None
    bridge["health"].return_value = {"appels": [], "interphones": {}}
    count = bridge["configure"].await_count
    await advance(hass, freezer, 30)
    assert bridge["configure"].await_count == count + 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    bridge["remove"].assert_awaited_once_with("porte")


async def test_call_reopens_audio_in_restarted_bridge(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    bridge: dict[str, AsyncMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    bridge["health"].return_value = {"interphones": {"porte": ready()}}
    livekit["list_participants"].return_value = [{"identity": BRIDGE_IDENTITY}]
    # The bridge restarted since the last check: it gets the intercom, then the call.
    configured = bridge["configure"].await_count
    restarted = [True]

    async def start_call(*_args: object) -> None:
        if restarted.pop() if restarted else False:
            raise BridgeError("HTTP 409", 409)

    bridge["start_call"].side_effect = start_call
    await ring(hass)
    assert bridge["configure"].await_count > configured
    assert bridge["start_call"].await_count >= 2
    key = entry.runtime_data.intercoms["porte"].call.key

    # Restarted again during the call: the next check opens the audio once more.
    count = bridge["start_call"].await_count
    await advance(hass, freezer, 30)
    assert bridge["start_call"].await_count == count + 1
    assert bridge["start_call"].await_args.args[1]["appel"] == key

    bridge["health"].return_value = {"interphones": {"porte": ready(call=key)}}
    await advance(hass, freezer, 30)
    assert bridge["start_call"].await_count == count + 1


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


async def test_unload_closes_active_call(
    hass: HomeAssistant, entry: MockConfigEntry, bridge: dict[str, AsyncMock]
) -> None:
    await ring(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    bridge["end_call"].assert_awaited_once_with("porte")
    bridge["remove"].assert_awaited_once_with("porte")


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
    assert result["room"] == claims["video"]["room"] == ROOM
    assert claims["video"]["roomJoin"] is True
    assert claims["exp"] - claims["nbf"] == JOIN_TOKEN_TTL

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
    # The bridge is always in the room: the video can be watched with no call.
    await client.send_json_auto_id({"type": "toctoc/preview", "intercom_id": "porte"})
    result = (await client.receive_json())["result"]
    claims = jwt.decode(result["token"], SERVER["api_secret"], algorithms=["HS256"])
    assert result["bridge"] == BRIDGE_IDENTITY
    assert result["room"] == claims["video"]["room"] == ROOM
    assert claims["video"]["canPublish"] is True
    assert claims["video"]["canPublishSources"] == ["microphone"]
    assert claims["video"]["canPublishData"] is False
    assert claims["video"]["hidden"] is True
    assert claims["exp"] - claims["nbf"] == VIEWER_TOKEN_TTL

    await ring(hass)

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
    assert porte["room"] == ROOM
    assert porte["call_id"] is None
    assert porte["video"] is True

    await ring(hass)
    [porte] = await intercoms()
    assert porte["state"] == "ringing"
    assert porte["room"] == ROOM
    assert porte["call_id"] == entry.runtime_data.intercoms["porte"].call.key

    livekit["list_participants"].return_value = [{"identity": joined(entry), "name": "Mehdi"}]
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
    query = parse_qs(meet.query)
    assert query["liveKitUrl"] == [SERVER["livekit_url"]]
    # The link may be opened later than the window joins: its own, longer token.
    meet_claims = jwt.decode(query["token"][0], SERVER["api_secret"], algorithms=["HS256"])
    assert meet_claims["sub"].startswith(f"ha-{hass_read_only_user.id}-")
    assert meet_claims["exp"] - meet_claims["nbf"] == MEET_TOKEN_TTL

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "join", {"entity_id": sensor}, blocking=True, return_response=True
        )
