"""Tests of the configuration forms."""

from unittest.mock import AsyncMock

import pytest

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.toctoc.const import (
    CONF_GO2RTC_URL,
    CONF_LIVEKIT_URL,
    CONF_QUICK_ACTION,
    CONF_QUICK_ACTION_NAME,
    CONF_TALK_STREAM,
    CONF_TRIGGER_ENTITY,
    DOMAIN,
    SUBENTRY_INTERCOM,
)
from custom_components.toctoc.livekit import LiveKitAuthError, LiveKitError

from .conftest import INTERCOM, SERVER


async def test_server_created_after_livekit_accepts_credentials(
    hass: HomeAssistant, livekit: dict[str, AsyncMock]
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SERVER, CONF_LIVEKIT_URL: "wss://livekit.example/"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LIVEKIT_URL] == "wss://livekit.example"
    livekit["list_rooms"].assert_awaited_once()


@pytest.mark.parametrize(
    ("error", "user_input", "expected"),
    [
        (LiveKitAuthError(), SERVER, {"base": "invalid_auth"}),
        (LiveKitError(), SERVER, {"base": "cannot_connect"}),
        (None, {**SERVER, CONF_LIVEKIT_URL: "https://livekit.example"}, {CONF_LIVEKIT_URL: "invalid_url"}),
        (None, {k: v for k, v in SERVER.items() if k != "bridge_secret"}, {"bridge_secret": "bridge_secret_required"}),
    ],
)
async def test_server_errors(
    hass: HomeAssistant,
    livekit: dict[str, AsyncMock],
    error: Exception | None,
    user_input: dict,
    expected: dict,
) -> None:
    livekit["list_rooms"].side_effect = error
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(user_input))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == expected


async def test_intercom_added_as_subentry_and_set_up(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_INTERCOM), context={"source": SOURCE_USER}
    )
    incomplete = {**INTERCOM, "name": "Portail", CONF_TRIGGER_ENTITY: "event.bouton"}
    del incomplete[CONF_TALK_STREAM]
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], incomplete)
    assert result["errors"] == {CONF_TALK_STREAM: "stream_required"}

    no_bridge = {k: v for k, v in incomplete.items() if k != CONF_GO2RTC_URL}
    hass.states.async_set("lock.portail", "locked", {"friendly_name": "Serrure portail"})
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**no_bridge, CONF_QUICK_ACTION: "lock.portail"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    subentry_id = next(
        sid for sid, sub in entry.subentries.items() if sub.title == "Portail"
    )
    assert entry.subentries[subentry_id].data[CONF_QUICK_ACTION_NAME] == "Serrure portail"
    entities = [
        e
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.config_subentry_id == subentry_id
    ]
    assert {e.domain for e in entities} == {"sensor", "event", "button"}
    sensor = next(e.entity_id for e in entities if e.domain == "sensor")
    assert hass.states.get(sensor).state == "idle"
