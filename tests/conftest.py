"""Fixtures for TocToc tests."""

from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import ConfigEntryState, ConfigSubentryData
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.toctoc.const import (
    CONF_API_KEY,
    CONF_API_SECRET,
    CONF_AUDIO_STREAM,
    CONF_BRIDGE_SECRET,
    CONF_BRIDGE_URL,
    CONF_GO2RTC_URL,
    CONF_LIVEKIT_URL,
    CONF_RING_TIMEOUT,
    CONF_TALK_STREAM,
    CONF_TRIGGER_ENTITY,
    CONF_VIDEO_STREAM,
    DOMAIN,
    SUBENTRY_INTERCOM,
)

SERVER = {
    CONF_LIVEKIT_URL: "wss://livekit.example",
    CONF_API_KEY: "cle",
    CONF_API_SECRET: "secret-livekit-assez-long-pour-hs256",
    CONF_BRIDGE_URL: "http://bridge:8790",
    CONF_BRIDGE_SECRET: "secret-bridge",
}
INTERCOM = {
    "name": "Porte",
    CONF_TRIGGER_ENTITY: "binary_sensor.sonnette_visiteur",
    CONF_RING_TIMEOUT: 30,
    CONF_GO2RTC_URL: "http://frigate:5000",
    CONF_VIDEO_STREAM: "sonnette_sub",
    CONF_AUDIO_STREAM: "sonnette",
    CONF_TALK_STREAM: "sonnette_brut",
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load custom_components/toctoc."""


@pytest.fixture
def livekit() -> Generator[dict[str, AsyncMock]]:
    """Fake LiveKit server API."""
    base = "custom_components.toctoc.livekit.LiveKitClient"
    with (
        patch(f"{base}.list_rooms", AsyncMock(return_value=[])) as rooms,
        patch(f"{base}.list_participants", AsyncMock(return_value=[])) as participants,
        patch(f"{base}.remove_participant", AsyncMock()) as remove,
    ):
        yield {"list_rooms": rooms, "list_participants": participants, "remove_participant": remove}


@pytest.fixture
def bridge() -> Generator[dict[str, AsyncMock]]:
    """Fake bridge service."""
    base = "custom_components.toctoc.bridge.BridgeClient"
    with (
        patch(f"{base}.start_call", AsyncMock()) as start_call,
        patch(f"{base}.end_call", AsyncMock()) as end_call,
        patch(f"{base}.health", AsyncMock(return_value={"appels": [], "interphones": {}})) as health,
        patch(
            f"{base}.configure",
            AsyncMock(return_value={"etat": "connexion", "salle": {"etat": "connexion"}}),
        ) as configure,
        patch(f"{base}.remove", AsyncMock()) as remove,
    ):
        yield {
            "start_call": start_call,
            "end_call": end_call,
            "health": health,
            "configure": configure,
            "remove": remove,
        }


@pytest.fixture
def intercom_data() -> dict:
    """Configuration of the intercom created by the entry fixture."""
    return INTERCOM


@pytest.fixture
async def entry(
    hass: HomeAssistant,
    livekit: dict[str, AsyncMock],
    bridge: dict[str, AsyncMock],
    intercom_data: dict,
) -> AsyncGenerator[MockConfigEntry]:
    """A loaded entry with one intercom."""
    hass.states.async_set(INTERCOM[CONF_TRIGGER_ENTITY], "off")
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data=SERVER,
        unique_id=SERVER[CONF_LIVEKIT_URL],
        subentries_data=[
            ConfigSubentryData(
                data=intercom_data,
                subentry_id="porte",
                subentry_type=SUBENTRY_INTERCOM,
                title="Porte",
                unique_id=None,
            )
        ],
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    # Includes the first bridge check.
    await hass.async_block_till_done(wait_background_tasks=True)
    yield config_entry
    if config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()
