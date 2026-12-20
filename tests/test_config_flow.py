"""Tests of the configuration forms."""

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.toctoc.const import (
    CONF_FACE_TRACKING_DEBUG,
    CONF_FACE_TRACKING_MOBILE,
    CONF_FACE_TRACKING_PC,
    CONF_BRIDGE_DEVELOPER,
    CONF_BRIDGE_SECRET,
    CONF_BRIDGE_URL,
    CONF_GO2RTC_URL,
    CONF_LIVEKIT_URL,
    CONF_LIVEKIT_EXTERNAL,
    CONF_LIVEKIT_INTEGRATED,
    CONF_QUICK_ACTION,
    CONF_QUICK_ACTION_NAME,
    CONF_SELFVIEW_RATIO,
    CONF_TALK_STREAM,
    CONF_TRIGGER_ENTITY,
    DOMAIN,
    SUBENTRY_INTERCOM,
)
from custom_components.toctoc.livekit import LiveKitAuthError, LiveKitError
from custom_components.toctoc.config_flow import _intercom_schema
from custom_components.toctoc.bridge import BridgeClient, LocalBridgeClient
from custom_components.toctoc.bridge_settings import BridgeSettings, async_get_bridge_settings

from .conftest import INTERCOM, SERVER


def test_face_tracking_configuration_defaults_and_saved_values() -> None:
    defaults = _intercom_schema({})(INTERCOM)
    assert defaults[CONF_FACE_TRACKING_MOBILE] is True
    assert defaults[CONF_FACE_TRACKING_PC] is False
    assert defaults[CONF_FACE_TRACKING_DEBUG] is False

    settings = {
        CONF_FACE_TRACKING_MOBILE: False,
        CONF_FACE_TRACKING_PC: True,
        CONF_FACE_TRACKING_DEBUG: True,
    }
    configured = _intercom_schema({**INTERCOM, **settings})({**INTERCOM, **settings})
    assert all(configured[key] == value for key, value in settings.items())


def test_selfview_percentage_default() -> None:
    assert _intercom_schema({})(INTERCOM)[CONF_SELFVIEW_RATIO] == 25


@pytest.mark.parametrize(("percentage", "ratio"), [(10, 0.1), (25, 0.25), (80, 0.8)])
async def test_selfview_percentage_saved_as_ratio(
    hass: HomeAssistant, entry: MockConfigEntry, percentage: int, ratio: float
) -> None:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_INTERCOM), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**INTERCOM, CONF_SELFVIEW_RATIO: percentage}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SELFVIEW_RATIO] == ratio


async def test_selfview_percentage_reconfigure_and_validation_error(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_INTERCOM), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**INTERCOM, CONF_SELFVIEW_RATIO: 33}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    subentry_id = next(subentry_id for subentry_id in entry.subentries if subentry_id != "porte")
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_INTERCOM),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    assert result["data_schema"](INTERCOM)[CONF_SELFVIEW_RATIO] == 33

    incomplete = {**INTERCOM, CONF_SELFVIEW_RATIO: 40, CONF_TALK_STREAM: ""}
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], incomplete)
    assert result["errors"] == {CONF_TALK_STREAM: "stream_required"}
    assert result["data_schema"](INTERCOM)[CONF_SELFVIEW_RATIO] == 40

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**INTERCOM, CONF_SELFVIEW_RATIO: 40}
    )
    assert result["type"] is FlowResultType.ABORT
    assert entry.subentries[subentry_id].data[CONF_SELFVIEW_RATIO] == 0.4


async def test_server_created_after_livekit_accepts_credentials(
    hass: HomeAssistant, livekit: dict[str, AsyncMock]
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SERVER, CONF_LIVEKIT_URL: "wss://livekit.example/", CONF_LIVEKIT_EXTERNAL: True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LIVEKIT_URL] == "wss://livekit.example"
    livekit["list_rooms"].assert_awaited_once()


async def test_new_server_defaults_to_integrated_services(
    hass: HomeAssistant, livekit: dict[str, AsyncMock]
) -> None:
    credentials = ("ws://local-toctoc-pont:7880", "internal-key", "internal-secret-at-least-32-characters")
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    values = flow["data_schema"]({CONF_LIVEKIT_URL: SERVER[CONF_LIVEKIT_URL]})
    assert values[CONF_LIVEKIT_EXTERNAL] is False
    assert values[CONF_BRIDGE_DEVELOPER] is False
    with patch("custom_components.toctoc.config_flow.async_integrated_credentials", AsyncMock(return_value=credentials)):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LIVEKIT_INTEGRATED] is True
    assert CONF_LIVEKIT_EXTERNAL not in result["data"]
    assert (await (await async_get_bridge_settings(hass)).async_load())[CONF_BRIDGE_DEVELOPER] is False


async def test_reconfigure_displays_existing_modes(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    values = flow["data_schema"]({CONF_LIVEKIT_URL: SERVER[CONF_LIVEKIT_URL]})
    assert values[CONF_LIVEKIT_EXTERNAL] is True
    assert values[CONF_BRIDGE_DEVELOPER] is False
    hass.config_entries.flow.async_abort(flow["flow_id"])

    settings = await async_get_bridge_settings(hass)
    await settings.async_save({**await settings.async_load(), CONF_BRIDGE_DEVELOPER: True})
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    values = flow["data_schema"]({CONF_LIVEKIT_URL: SERVER[CONF_LIVEKIT_URL]})
    assert values[CONF_BRIDGE_DEVELOPER] is True


async def test_validation_error_preserves_selected_external_modes(hass: HomeAssistant) -> None:
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            **SERVER,
            CONF_LIVEKIT_EXTERNAL: True,
            CONF_BRIDGE_DEVELOPER: True,
            CONF_BRIDGE_URL: "",
        },
    )
    assert result["errors"] == {CONF_BRIDGE_URL: "bridge_url_required"}
    values = result["data_schema"]({CONF_LIVEKIT_URL: SERVER[CONF_LIVEKIT_URL]})
    assert values[CONF_LIVEKIT_EXTERNAL] is True
    assert values[CONF_BRIDGE_DEVELOPER] is True


async def test_switch_to_integrated_livekit_preserves_entry_and_external_credentials(
    hass: HomeAssistant, entry: MockConfigEntry, livekit: dict[str, AsyncMock]
) -> None:
    credentials = ("ws://local-toctoc-pont:7880", "internal-key", "internal-secret-at-least-32-characters")
    before_id = entry.entry_id
    with (
        patch("custom_components.toctoc.config_flow.async_integrated_credentials", AsyncMock(return_value=credentials)),
        patch("custom_components.toctoc.async_integrated_credentials", AsyncMock(return_value=credentials)),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {
                CONF_LIVEKIT_URL: "wss://new.example",
                CONF_LIVEKIT_EXTERNAL: False,
            },
        )
        assert result["type"] is FlowResultType.ABORT
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.entry_id == before_id
        assert "porte" in entry.subentries
        assert entry.unique_id == "wss://new.example"
        assert entry.data["api_key"] == SERVER["api_key"]
        assert entry.data["api_secret"] == SERVER["api_secret"]
        assert entry.runtime_data.livekit.internal_url == credentials[0]
        assert entry.runtime_data.livekit.api_key == credentials[1]
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        values = flow["data_schema"]({CONF_LIVEKIT_URL: SERVER[CONF_LIVEKIT_URL]})
        assert values[CONF_LIVEKIT_EXTERNAL] is False
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_LIVEKIT_URL: SERVER[CONF_LIVEKIT_URL], CONF_LIVEKIT_EXTERNAL: True}
        )
        assert result["type"] is FlowResultType.ABORT
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.livekit.api_key == SERVER["api_key"]
        assert entry.runtime_data.livekit.internal_url is None
        assert "porte" in entry.subentries


@pytest.mark.parametrize(
    ("error", "user_input", "expected"),
    [
        (LiveKitAuthError(), {**SERVER, CONF_LIVEKIT_EXTERNAL: True}, {"base": "invalid_auth"}),
        (LiveKitError(), {**SERVER, CONF_LIVEKIT_EXTERNAL: True}, {"base": "cannot_connect"}),
        (None, {**SERVER, CONF_LIVEKIT_URL: "https://livekit.example"}, {CONF_LIVEKIT_URL: "invalid_url"}),
        (None, {**{k: v for k, v in SERVER.items() if k != "bridge_secret"}, CONF_BRIDGE_DEVELOPER: True}, {"bridge_secret": "bridge_secret_required"}),
        (None, {**SERVER, CONF_BRIDGE_DEVELOPER: True, CONF_BRIDGE_URL: ""}, {CONF_BRIDGE_URL: "bridge_url_required"}),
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


async def test_existing_bridge_is_saved_for_developer_mode(
    hass: HomeAssistant, entry: MockConfigEntry, livekit: dict[str, AsyncMock]
) -> None:
    settings = await async_get_bridge_settings(hass)
    assert await settings.async_load() == {
        CONF_BRIDGE_DEVELOPER: False,
        CONF_BRIDGE_URL: SERVER[CONF_BRIDGE_URL],
        CONF_BRIDGE_SECRET: SERVER[CONF_BRIDGE_SECRET],
    }
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {**SERVER, CONF_BRIDGE_DEVELOPER: False}
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done(wait_background_tasks=True)
    assert CONF_BRIDGE_URL not in entry.data
    assert await BridgeSettings(hass).async_load() == {
        CONF_BRIDGE_DEVELOPER: False,
        CONF_BRIDGE_URL: SERVER[CONF_BRIDGE_URL],
        CONF_BRIDGE_SECRET: SERVER[CONF_BRIDGE_SECRET],
    }
    assert isinstance(entry.runtime_data.intercoms["porte"].bridge, LocalBridgeClient)

    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {**SERVER, CONF_BRIDGE_DEVELOPER: True}
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done(wait_background_tasks=True)
    assert type(entry.runtime_data.intercoms["porte"].bridge) is BridgeClient
    assert entry.runtime_data.intercoms["porte"].bridge.url == SERVER[CONF_BRIDGE_URL]

    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            **{k: v for k, v in SERVER.items() if k not in (CONF_BRIDGE_URL, CONF_BRIDGE_SECRET)},
            CONF_BRIDGE_DEVELOPER: False,
            CONF_BRIDGE_URL: "",
            CONF_BRIDGE_SECRET: "",
        },
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done(wait_background_tasks=True)
    assert isinstance(entry.runtime_data.intercoms["porte"].bridge, LocalBridgeClient)
    assert await settings.async_load() == {
        CONF_BRIDGE_DEVELOPER: False,
        CONF_BRIDGE_URL: SERVER[CONF_BRIDGE_URL],
        CONF_BRIDGE_SECRET: SERVER[CONF_BRIDGE_SECRET],
    }


async def test_bridge_mode_applies_to_all_server_entries(
    hass: HomeAssistant, entry: MockConfigEntry, livekit: dict[str, AsyncMock]
) -> None:
    second = MockConfigEntry(
        domain=DOMAIN,
        data={**SERVER, CONF_LIVEKIT_URL: "wss://another.example"},
        unique_id="wss://another.example",
        subentries_data=[
            ConfigSubentryData(
                data=INTERCOM,
                subentry_id="portail",
                subentry_type=SUBENTRY_INTERCOM,
                title="Portail",
                unique_id=None,
            )
        ],
    )
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    try:
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {**SERVER, CONF_BRIDGE_DEVELOPER: True}
        )
        assert result["type"] is FlowResultType.ABORT
        await hass.async_block_till_done(wait_background_tasks=True)
        assert type(entry.runtime_data.intercoms["porte"].bridge) is BridgeClient
        assert type(second.runtime_data.intercoms["portail"].bridge) is BridgeClient
    finally:
        await hass.config_entries.async_unload(second.entry_id)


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
