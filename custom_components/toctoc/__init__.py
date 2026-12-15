"""TocToc: turn a doorbell into a group intercom backed by LiveKit."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import voluptuous as vol

from homeassistant.auth.models import User
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .bridge import BridgeClient
from .const import (
    CONF_API_KEY,
    CONF_API_SECRET,
    CONF_BRIDGE_SECRET,
    CONF_BRIDGE_URL,
    CONF_LIVEKIT_URL,
    DOMAIN,
    SIGNAL_UPDATE,
    SUBENTRY_INTERCOM,
)
from .frontend import async_register_frontend
from .intercom import Intercom
from .livekit import LiveKitClient

PLATFORMS = [Platform.BUTTON, Platform.EVENT, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_JOIN = "join"


@dataclass
class TocTocData:
    """Runtime data of a TocToc config entry."""

    livekit: LiveKitClient
    intercoms: dict[str, Intercom]


type TocTocConfigEntry = ConfigEntry[TocTocData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the join API, shared by all config entries."""
    websocket_api.async_register_command(hass, ws_join)
    websocket_api.async_register_command(hass, ws_preview)
    websocket_api.async_register_command(hass, ws_subscribe)
    if "frontend" in hass.config.components:
        await async_register_frontend(hass)

    async def join_service(call: ServiceCall) -> ServiceResponse:
        if call.context.user_id is None:
            raise ServiceValidationError("Cette action doit être lancée par un utilisateur")
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise ServiceValidationError("Utilisateur inconnu")
        registry_entry = er.async_get(hass).async_get(call.data[ATTR_ENTITY_ID])
        intercom = registry_entry and find_intercom(hass, registry_entry.config_subentry_id)
        if intercom is None:
            raise ServiceValidationError("Cette entité n'appartient pas à un interphone TocToc")
        return intercom.join_info(user)

    hass.services.async_register(
        DOMAIN,
        SERVICE_JOIN,
        join_service,
        schema=vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id}),
        supports_response=SupportsResponse.ONLY,
    )
    return True


@callback
def find_intercom(hass: HomeAssistant, intercom_id: str | None) -> Intercom | None:
    """Find a loaded intercom by its subentry id."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if intercom_id in entry.runtime_data.intercoms:
            return entry.runtime_data.intercoms[intercom_id]
    return None


@websocket_api.websocket_command(
    {vol.Required("type"): "toctoc/join", vol.Required("intercom_id"): str}
)
@callback
def ws_join(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Give the connected user a token for the intercom's active call."""
    _send_access(hass, connection, msg, Intercom.join_info)


@websocket_api.websocket_command(
    {vol.Required("type"): "toctoc/preview", vol.Required("intercom_id"): str}
)
@callback
def ws_preview(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Give the connected user a token to watch the active call's video without answering."""
    _send_access(hass, connection, msg, Intercom.preview_info)


@callback
def _send_access(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    access: Callable[[Intercom, User], dict[str, str]],
) -> None:
    intercom = find_intercom(hass, msg["intercom_id"])
    if intercom is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Interphone inconnu")
        return
    try:
        connection.send_result(msg["id"], access(intercom, connection.user))
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "no_active_call", str(err))


@callback
def all_intercoms(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Public state of every loaded intercom."""
    return [
        intercom.info()
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        for intercom in entry.runtime_data.intercoms.values()
    ]


@websocket_api.websocket_command({vol.Required("type"): "toctoc/subscribe"})
@callback
def ws_subscribe(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send the intercoms, then again each time one of them changes."""

    @callback
    def send() -> None:
        connection.send_message(
            websocket_api.event_message(msg["id"], {"intercoms": all_intercoms(hass)})
        )

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, SIGNAL_UPDATE, send)
    connection.send_result(msg["id"])
    send()


async def async_setup_entry(hass: HomeAssistant, entry: TocTocConfigEntry) -> bool:
    """Set up the LiveKit server and its intercoms."""
    session = async_get_clientsession(hass)
    livekit = LiveKitClient(
        session,
        entry.data[CONF_LIVEKIT_URL],
        entry.data[CONF_API_KEY],
        entry.data[CONF_API_SECRET],
    )
    bridge = (
        BridgeClient(session, entry.data[CONF_BRIDGE_URL], entry.data.get(CONF_BRIDGE_SECRET, ""))
        if entry.data.get(CONF_BRIDGE_URL)
        else None
    )
    intercoms = {
        subentry_id: Intercom(hass, subentry, livekit, bridge)
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_INTERCOM
    }
    entry.runtime_data = TocTocData(livekit, intercoms)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for intercom in intercoms.values():
        intercom.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    async_dispatcher_send(hass, SIGNAL_UPDATE)
    return True


async def _async_reload(hass: HomeAssistant, entry: TocTocConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: TocTocConfigEntry) -> bool:
    """Close active calls and unload platforms."""
    for intercom in entry.runtime_data.intercoms.values():
        await intercom.async_shutdown()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    # The entry still counts as loaded here: tell the interface once it is gone.
    hass.loop.call_soon(async_dispatcher_send, hass, SIGNAL_UPDATE)
    return unloaded
