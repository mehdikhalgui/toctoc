"""Tests of the ring notifications sent to the recipients' phones."""

from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from freezegun.api import FrozenDateTimeFactory
import jwt
import pytest

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_mock_service,
)

from custom_components.toctoc.const import (
    BRIDGE_IDENTITY,
    CONF_CAMERA_ENTITY,
    CONF_NOTIFY_DEVICES,
    CONF_NOTIFY_PERSONS,
)

from .conftest import INTERCOM, SERVER
from .test_intercom import advance, entity_id, ring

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
def phones(hass: HomeAssistant, users: dict[str, MockUser]) -> dict[str, list[ServiceCall]]:
    """Companion app registrations and their notify services."""
    calls = {}
    for owner, device in (("Mehdi", "Mehdi Phone"), ("Mehdi", "Mehdi Tablette"), ("Xiaomei", "Xiaomei Phone")):
        app = MockConfigEntry(
            domain="mobile_app",
            title=device,
            data={"user_id": users[owner].id, "device_name": device},
        )
        app.add_to_hass(hass)
        hass.data[f"test_device_{device}"] = dr.async_get(hass).async_get_or_create(
            config_entry_id=app.entry_id, identifiers={("mobile_app", device)}, name=device
        ).id
        service = "mobile_app_" + device.lower().replace(" ", "_")
        calls[device] = async_mock_service(hass, "notify", service)
    return calls


@pytest.fixture
def intercom_data(hass: HomeAssistant, phones: dict[str, list[ServiceCall]]) -> dict:
    """Notify both people, Mehdi on his phone only."""
    return {
        **INTERCOM,
        CONF_CAMERA_ENTITY: "camera.sonnette",
        CONF_NOTIFY_PERSONS: ["person.mehdi", "person.xiaomei"],
        CONF_NOTIFY_DEVICES: [hass.data["test_device_Mehdi Phone"]],
    }


def last(calls: list[ServiceCall]) -> dict:
    return calls[-1].data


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
    for device, owner in (("Mehdi Phone", "Mehdi"), ("Xiaomei Phone", "Xiaomei")):
        data = last(phones[device])["data"]
        assert data["tag"] == TAG
        assert data["channel"] == "alarm_stream"
        assert data["image"] == "/api/camera_proxy/camera.sonnette"
        answer = data["actions"][0]
        assert answer["title"] == "Répondre"
        token = parse_qs(urlsplit(answer["uri"]).query)["token"][0]
        claims = jwt.decode(token, SERVER["api_secret"], algorithms=["HS256"])
        assert claims["sub"] == f"ha-{users[owner].id}"

    livekit["list_participants"].return_value = [
        {"identity": BRIDGE_IDENTITY},
        {"identity": f"ha-{users['Mehdi'].id}", "name": "Mehdi"},
    ]
    await advance(hass, freezer, 3)

    assert last(phones["Mehdi Phone"]) == {"message": "clear_notification", "data": {"tag": TAG}}
    taken = last(phones["Xiaomei Phone"])
    assert taken["message"] == "Pris par Mehdi."
    assert taken["data"]["tag"] == TAG
    assert "actions" not in taken["data"]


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

    await ring(hass)
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", "hang_up")}, blocking=True
    )
    await hass.async_block_till_done()
    assert last(phones["Xiaomei Phone"])["message"] == "clear_notification"
