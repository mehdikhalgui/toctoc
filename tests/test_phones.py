"""Tests of the ring notifications sent to the recipients' phones."""

from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from freezegun.api import FrozenDateTimeFactory
import jwt
import pytest

from homeassistant.components.camera import Image
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_mock_service,
)
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    WebSocketGenerator,
)

from custom_components.toctoc.const import (
    BRIDGE_IDENTITY,
    CONF_ANSWER_WITH,
    CONF_CAMERA_ENTITY,
    CONF_NOTIFY_DEVICES,
    CONF_NOTIFY_PERSONS,
    CONF_QUICK_ACTION,
    CONF_QUICK_ACTION_NAME,
    CONF_REFRESH_IMAGE,
    CONF_RING_WHEN_SILENT,
)

from .conftest import INTERCOM, SERVER
from .test_intercom import advance, entity_id, joined, ring

TAG = "toctoc-porte"


@pytest.fixture
def users(hass: HomeAssistant) -> dict[str, MockUser]:
    """Mehdi with a phone and a tablet, Xiaomei with a phone."""
    found = {}
    for name in ("Mehdi", "Xiaomei"):
        user = MockUser(name=name).add_to_hass(hass)
        hass.states.async_set(f"person.{name.lower()}", "home", {"user_id": user.id})
        found[name] = user
    return found


@pytest.fixture
def ios_devices() -> set[str]:
    """Phones registered by the iOS companion app, overridden by parametrize."""
    return set()


@pytest.fixture
def phones(
    hass: HomeAssistant, users: dict[str, MockUser], ios_devices: set[str]
) -> dict[str, list[ServiceCall]]:
    """Companion app registrations and their notify services."""
    calls = {}
    for owner, device in (("Mehdi", "Mehdi Phone"), ("Mehdi", "Mehdi Tablette"), ("Xiaomei", "Xiaomei Phone")):
        app = MockConfigEntry(
            domain="mobile_app",
            title=device,
            data={
                "user_id": users[owner].id,
                "device_name": device,
                "os_name": "iOS" if device in ios_devices else "Android",
            },
        )
        app.add_to_hass(hass)
        hass.data[f"test_device_{device}"] = dr.async_get(hass).async_get_or_create(
            config_entry_id=app.entry_id, identifiers={("mobile_app", device)}, name=device
        ).id
        service = "mobile_app_" + device.lower().replace(" ", "_")
        calls[device] = async_mock_service(hass, "notify", service)
    return calls


@pytest.fixture
def options() -> dict:
    """Extra intercom options, overridden by parametrize."""
    return {}


@pytest.fixture
def intercom_data(
    hass: HomeAssistant, phones: dict[str, list[ServiceCall]], options: dict
) -> dict:
    """Notify both people, Mehdi on his phone only."""
    return {
        **INTERCOM,
        CONF_CAMERA_ENTITY: "camera.sonnette",
        CONF_NOTIFY_PERSONS: ["person.mehdi", "person.xiaomei"],
        CONF_NOTIFY_DEVICES: [hass.data["test_device_Mehdi Phone"]],
        **options,
    }


def last(calls: list[ServiceCall]) -> dict:
    return calls[-1].data


def call_key(entry: MockConfigEntry) -> str:
    return entry.runtime_data.intercoms["porte"].call.key


def tap(hass: HomeAssistant, user: MockUser, action: str) -> None:
    """A notification button pressed in the companion app of this user."""
    hass.bus.async_fire(
        "mobile_app_notification_action", {"action": action}, context=Context(user_id=user.id)
    )


async def test_ring_then_answer_updates_each_phone(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    users: dict[str, MockUser],
    phones: dict[str, list[ServiceCall]],
    freezer: FrozenDateTimeFactory,
) -> None:
    await ring(hass)

    assert phones["Mehdi Tablette"] == []
    for device in ("Mehdi Phone", "Xiaomei Phone"):
        data = last(phones[device])["data"]
        assert data["tag"] == TAG
        assert data["channel"] == "Interphone"
        assert data["image"] == "/api/camera_proxy/camera.sonnette"
        answer, decline = data["actions"]
        assert answer["title"] == "Répondre"
        assert data["clickAction"] == "/toctoc"
        assert answer["uri"] == "/toctoc?repondre=porte"
        assert decline["title"] == "Refuser"
        assert decline["action"] == f"TOCTOC_REFUSER_{call_key(entry)}_1"
        assert "uri" not in decline
        assert (data["chronometer"], data["when"], data["when_relative"]) == (True, 30, True)
        assert data["timeout"] == 45
        assert data["visibility"] == "public"

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": joined(entry, users["Mehdi"].id), "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)

    assert last(phones["Mehdi Phone"]) == {"message": "clear_notification", "data": {"tag": TAG}}
    taken = last(phones["Xiaomei Phone"])
    assert taken["message"] == "Pris par Mehdi."
    assert taken["data"]["tag"] == TAG
    assert taken["data"]["channel"] == "TocToc"
    assert [a["title"] for a in taken["data"]["actions"]] == ["Rejoindre"]
    assert taken["data"]["clickAction"] == "/toctoc"
    assert taken["data"]["actions"][0]["uri"] == "/toctoc?repondre=porte"

    livekit["list_participants"].return_value = [{"identity": BRIDGE_IDENTITY}]
    await advance(hass, freezer, 3)
    assert last(phones["Xiaomei Phone"])["message"] == "clear_notification"


@pytest.mark.parametrize("options", [{CONF_RING_WHEN_SILENT: True}])
async def test_ring_when_silent_uses_alarm_stream(
    hass: HomeAssistant, entry: MockConfigEntry, phones: dict[str, list[ServiceCall]]
) -> None:
    await ring(hass)

    assert last(phones["Mehdi Phone"])["data"]["channel"] == "alarm_stream"


@pytest.mark.parametrize("options", [{CONF_ANSWER_WITH: "meet"}])
@pytest.mark.parametrize("ios_devices", [set(), {"Xiaomei Phone"}])
async def test_answer_with_livekit_meet_gives_personal_token(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    users: dict[str, MockUser],
    phones: dict[str, list[ServiceCall]],
    ios_devices: set[str],
    freezer: FrozenDateTimeFactory,
) -> None:
    await ring(hass)

    for device, owner in (("Mehdi Phone", "Mehdi"), ("Xiaomei Phone", "Xiaomei")):
        data = last(phones[device])["data"]
        assert data["url" if device in ios_devices else "clickAction"] == "/toctoc"
        uri = data["actions"][0]["uri"]
        assert uri.startswith("https://meet.livekit.io/custom?")
        token = parse_qs(urlsplit(uri).query)["token"][0]
        claims = jwt.decode(token, SERVER["api_secret"], algorithms=["HS256"])
        assert claims["sub"].startswith(f"ha-{users[owner].id}-")

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": joined(entry, users["Mehdi"].id), "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)
    taken = last(phones["Xiaomei Phone"])["data"]
    assert taken["url" if "Xiaomei Phone" in ios_devices else "clickAction"] == "/toctoc"
    assert taken["actions"][0]["uri"] == uri


async def test_unanswered_call_becomes_missed_and_hang_up_clears(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    phones: dict[str, list[ServiceCall]],
    freezer: FrozenDateTimeFactory,
) -> None:
    await ring(hass)
    await advance(hass, freezer, 31)
    missed = last(phones["Xiaomei Phone"])
    assert missed["title"] == "Appel manqué : Porte"
    assert missed["data"]["tag"] == TAG
    assert missed["data"]["actions"] == [{"action": "URI", "title": "Voir", "uri": "/toctoc"}]

    await ring(hass)
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", "hang_up")}, blocking=True
    )
    await hass.async_block_till_done()
    assert last(phones["Xiaomei Phone"])["message"] == "clear_notification"


async def test_capture_of_the_visitor_in_ring_and_missed_call(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    phones: dict[str, list[ServiceCall]],
    hass_client: ClientSessionGenerator,
    freezer: FrozenDateTimeFactory,
) -> None:
    with patch(
        "custom_components.toctoc.intercom.async_get_image",
        AsyncMock(return_value=Image("image/jpeg", b"visiteur")),
    ):
        await ring(hass)
        await ring(hass)

    image = last(phones["Xiaomei Phone"])["data"]["image"]
    assert image.startswith("/api/toctoc/capture/")
    assert last(phones["Xiaomei Phone"])["message"].startswith("On a sonné 2 fois.")

    client = await hass_client()
    response = await client.get(image)
    assert response.status == 200
    assert response.content_type == "image/jpeg"
    assert await response.read() == b"visiteur"
    assert (await client.get("/api/toctoc/capture/inconnu")).status == 404

    await advance(hass, freezer, 31)
    missed = last(phones["Xiaomei Phone"])
    assert missed["data"]["image"] == image
    assert "On a sonné 2 fois." in missed["message"]


async def test_ring_falls_back_to_camera_when_capture_fails(
    hass: HomeAssistant, entry: MockConfigEntry, phones: dict[str, list[ServiceCall]]
) -> None:
    with patch(
        "custom_components.toctoc.intercom.async_get_image",
        AsyncMock(side_effect=HomeAssistantError("hors ligne")),
    ):
        await ring(hass)

    assert last(phones["Xiaomei Phone"])["data"]["image"] == "/api/camera_proxy/camera.sonnette"


@pytest.mark.parametrize("ios_devices", [{"Xiaomei Phone"}])
async def test_ios_gets_live_camera_and_time_sensitive_ring(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    users: dict[str, MockUser],
    phones: dict[str, list[ServiceCall]],
    freezer: FrozenDateTimeFactory,
) -> None:
    await ring(hass)

    data = last(phones["Xiaomei Phone"])["data"]
    assert data["url"] == "/toctoc"
    assert data["actions"][0]["uri"] == "/toctoc?repondre=porte"
    assert data["entity_id"] == "camera.sonnette"
    assert data["push"]["interruption-level"] == "time-sensitive"
    assert data["actions"][1]["destructive"] is True
    assert "uri" not in data["actions"][1]
    assert not {"clickAction", "channel", "chronometer", "image"} & data.keys()
    assert "chronometer" in last(phones["Mehdi Phone"])["data"]
    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": joined(entry, users["Mehdi"].id), "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)
    taken = last(phones["Xiaomei Phone"])["data"]
    assert taken["url"] == "/toctoc"
    assert taken["actions"][0]["uri"] == "/toctoc?repondre=porte"


@pytest.mark.parametrize(
    ("ios_devices", "options"), [({"Xiaomei Phone"}, {CONF_RING_WHEN_SILENT: True})]
)
async def test_ios_ring_when_silent_is_critical(
    hass: HomeAssistant, entry: MockConfigEntry, phones: dict[str, list[ServiceCall]]
) -> None:
    await ring(hass)

    assert last(phones["Xiaomei Phone"])["data"]["push"]["sound"]["critical"] == 1


async def test_decline_from_notification_is_per_person(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    users: dict[str, MockUser],
    phones: dict[str, list[ServiceCall]],
) -> None:
    await ring(hass)
    key = call_key(entry)
    sent_to_mehdi = len(phones["Mehdi Phone"])

    tap(hass, users["Xiaomei"], f"TOCTOC_REFUSER_{key}_1")
    await hass.async_block_till_done()
    assert last(phones["Xiaomei Phone"])["message"] == "clear_notification"
    assert len(phones["Mehdi Phone"]) == sent_to_mehdi
    assert hass.states.get(entity_id(hass, "sensor", "call_state")).state == "ringing"

    # A new press rings again for whoever refused the previous ones.
    await ring(hass)
    again = last(phones["Xiaomei Phone"])
    assert again["message"].startswith("On a sonné 2 fois.")
    assert again["data"]["actions"][1]["action"] == f"TOCTOC_REFUSER_{key}_2"

    tap(hass, users["Mehdi"], "TOCTOC_REFUSER_INCONNU_2")
    tap(hass, users["Mehdi"], f"TOCTOC_REFUSER_{key}_2")
    tap(hass, users["Xiaomei"], f"TOCTOC_REFUSER_{key}_1")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, "sensor", "call_state")).state == "ringing"

    tap(hass, users["Xiaomei"], f"TOCTOC_REFUSER_{key}_2")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, "sensor", "call_state")).state == "idle"
    assert hass.states.get(entity_id(hass, "event", "call")).attributes["event_type"] == "appel_refuse"
    for device in ("Mehdi Phone", "Xiaomei Phone"):
        assert last(phones[device])["message"] == "clear_notification"


async def test_decline_from_window(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    phones: dict[str, list[ServiceCall]],
    hass_ws_client: WebSocketGenerator,
    hass_admin_user: MockUser,
) -> None:
    client = await hass_ws_client(hass)
    await ring(hass)
    await ring(hass)
    intercom = entry.runtime_data.intercoms["porte"]

    # Only the first press was seen when refusing: the second one still rings.
    await client.send_json_auto_id({"type": "toctoc/decline", "intercom_id": "porte", "presses": 1})
    assert (await client.receive_json())["success"]
    assert intercom.info()["declined"] == []

    await client.send_json_auto_id({"type": "toctoc/decline", "intercom_id": "porte"})
    assert (await client.receive_json())["success"]
    assert intercom.info()["declined"] == [hass_admin_user.id]
    assert intercom.info()["state"] == "ringing"

    await client.send_json_auto_id({"type": "toctoc/decline", "intercom_id": "inconnu"})
    assert (await client.receive_json())["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "options", [{CONF_QUICK_ACTION: "script.ouvrir_portail", CONF_QUICK_ACTION_NAME: "Ouvrir"}]
)
async def test_quick_action_button(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    livekit: dict[str, AsyncMock],
    users: dict[str, MockUser],
    phones: dict[str, list[ServiceCall]],
    freezer: FrozenDateTimeFactory,
) -> None:
    scripts = async_mock_service(hass, "script", "turn_on")
    await ring(hass)
    key = call_key(entry)
    quick = last(phones["Mehdi Phone"])["data"]["actions"][2]
    assert quick == {
        "action": f"TOCTOC_ACTION_{key}",
        "title": "Ouvrir",
        "authenticationRequired": True,
    }

    outsider = MockUser(name="Voisin").add_to_hass(hass)
    tap(hass, outsider, f"TOCTOC_ACTION_{key}")
    await hass.async_block_till_done()
    assert scripts == []

    tap(hass, users["Mehdi"], f"TOCTOC_ACTION_{key}")
    await hass.async_block_till_done()
    [run] = scripts
    assert run.data == {"entity_id": "script.ouvrir_portail"}
    assert run.context.user_id == users["Mehdi"].id
    # Shown again quietly, Android having removed it on the button press.
    assert last(phones["Mehdi Phone"])["data"]["alert_once"] is True

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": joined(entry, users["Mehdi"].id), "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)
    taken = last(phones["Xiaomei Phone"])["data"]["actions"]
    assert [a["title"] for a in taken] == ["Rejoindre", "Ouvrir"]


@pytest.mark.parametrize("options", [{CONF_REFRESH_IMAGE: True}])
async def test_refresh_image_while_ringing(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    users: dict[str, MockUser],
    phones: dict[str, list[ServiceCall]],
    freezer: FrozenDateTimeFactory,
) -> None:
    await ring(hass)
    tap(hass, users["Mehdi"], f"TOCTOC_REFUSER_{call_key(entry)}_1")
    await hass.async_block_till_done()
    sent_to_mehdi = len(phones["Mehdi Phone"])

    await advance(hass, freezer, 5)
    data = last(phones["Xiaomei Phone"])["data"]
    assert data["alert_once"] is True
    assert data["clickAction"] == "/toctoc"
    assert data["actions"][0]["uri"] == "/toctoc?repondre=porte"
    assert data["image"].startswith("/api/camera_proxy/camera.sonnette?t=")
    assert data["when"] == 25
    assert len(phones["Mehdi Phone"]) == sent_to_mehdi
