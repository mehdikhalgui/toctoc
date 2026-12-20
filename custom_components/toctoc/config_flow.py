"""Config flow: LiveKit server, then one subentry per intercom."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    DeviceSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    ANSWER_HA,
    ANSWER_MEET,
    CONF_ANSWER_WITH,
    CONF_API_KEY,
    CONF_API_SECRET,
    CONF_AUDIO_STREAM,
    CONF_BRIDGE_SECRET,
    CONF_BRIDGE_URL,
    CONF_CAMERA_ENTITY,
    CONF_FACE_TRACKING_DEBUG,
    CONF_FACE_TRACKING_MOBILE,
    CONF_FACE_TRACKING_PC,
    CONF_GO2RTC_URL,
    CONF_HAS_SCREEN,
    CONF_LIVEKIT_URL,
    CONF_NOTIFY_DEVICES,
    CONF_NOTIFY_PERSONS,
    CONF_QUICK_ACTION,
    CONF_QUICK_ACTION_NAME,
    CONF_REFRESH_IMAGE,
    CONF_REFRESH_IMAGE_INTERVAL,
    CONF_RING_TIMEOUT,
    CONF_RING_WHEN_SILENT,
    CONF_SELFVIEW,
    CONF_SELFVIEW_POSITION,
    CONF_SELFVIEW_RATIO,
    CONF_TALK_STREAM,
    CONF_TRIGGER_ENTITY,
    CONF_VIDEO_STREAM,
    DEFAULT_REFRESH_IMAGE_INTERVAL,
    DEFAULT_RING_TIMEOUT,
    DEFAULT_SELFVIEW_RATIO,
    DOMAIN,
    QUICK_ACTION_SERVICES,
    SELFVIEW_BOTTOM_RIGHT,
    SELFVIEW_POSITIONS,
    SUBENTRY_INTERCOM,
)
from .livekit import LiveKitAuthError, LiveKitClient, LiveKitError

URL = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _server_schema(defaults: dict[str, Any]) -> vol.Schema:
    def key(name: str, required: bool = True) -> vol.Marker:
        marker = vol.Required if required else vol.Optional
        if name in defaults:
            return marker(name, description={"suggested_value": defaults[name]})
        return marker(name)

    return vol.Schema(
        {
            key(CONF_LIVEKIT_URL): URL,
            key(CONF_API_KEY): TextSelector(),
            key(CONF_API_SECRET): PASSWORD,
            key(CONF_BRIDGE_URL, False): URL,
            key(CONF_BRIDGE_SECRET, False): PASSWORD,
        }
    )


class TocTocConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure the LiveKit server used by the intercoms."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Intercoms are added as subentries."""
        return {SUBENTRY_INTERCOM: IntercomSubentryFlow}

    async def _validate(self, user_input: dict[str, Any]) -> dict[str, str]:
        url = user_input[CONF_LIVEKIT_URL].rstrip("/")
        user_input[CONF_LIVEKIT_URL] = url
        if not url.startswith(("wss://", "ws://")):
            return {CONF_LIVEKIT_URL: "invalid_url"}
        if user_input.get(CONF_BRIDGE_URL) and not user_input.get(CONF_BRIDGE_SECRET):
            return {CONF_BRIDGE_SECRET: "bridge_secret_required"}
        client = LiveKitClient(
            async_get_clientsession(self.hass),
            url,
            user_input[CONF_API_KEY],
            user_input[CONF_API_SECRET],
        )
        try:
            await client.list_rooms()
        except LiveKitAuthError:
            return {"base": "invalid_auth"}
        except LiveKitError:
            return {"base": "cannot_connect"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the LiveKit server and optional bridge service."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._validate(user_input)
            if not errors:
                await self.async_set_unique_id(user_input[CONF_LIVEKIT_URL])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="TocToc", data=user_input)
        return self.async_show_form(
            step_id="user", data_schema=_server_schema(user_input or {}), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the server settings."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._validate(user_input)
            if not errors:
                await self.async_set_unique_id(user_input[CONF_LIVEKIT_URL])
                self._abort_if_unique_id_mismatch(reason="wrong_server")
                return self.async_update_reload_and_abort(entry, data=user_input)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_server_schema(user_input or dict(entry.data)),
            errors=errors,
        )


def _intercom_schema(defaults: dict[str, Any]) -> vol.Schema:
    def key(name: str, required: bool = False, default: Any = None) -> vol.Marker:
        marker = vol.Required if required else vol.Optional
        current = defaults.get(name, default)
        if current is not None:
            return marker(name, description={"suggested_value": current}, default=current)
        return marker(name)

    return vol.Schema(
        {
            key(CONF_NAME, True): TextSelector(),
            key(CONF_TRIGGER_ENTITY, True): EntitySelector(),
            key(CONF_CAMERA_ENTITY): EntitySelector(EntitySelectorConfig(domain="camera")),
            key(CONF_RING_TIMEOUT, True, DEFAULT_RING_TIMEOUT): NumberSelector(
                NumberSelectorConfig(
                    min=5, max=300, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s"
                )
            ),
            key(CONF_GO2RTC_URL): URL,
            key(CONF_VIDEO_STREAM): TextSelector(),
            key(CONF_AUDIO_STREAM): TextSelector(),
            key(CONF_TALK_STREAM): TextSelector(),
            key(CONF_NOTIFY_PERSONS): EntitySelector(
                EntitySelectorConfig(domain="person", multiple=True)
            ),
            key(CONF_NOTIFY_DEVICES): DeviceSelector(
                DeviceSelectorConfig(integration="mobile_app", multiple=True)
            ),
            key(CONF_ANSWER_WITH, False, ANSWER_HA): SelectSelector(
                SelectSelectorConfig(
                    options=[ANSWER_HA, ANSWER_MEET],
                    translation_key=CONF_ANSWER_WITH,
                    mode=SelectSelectorMode.LIST,
                )
            ),
            key(CONF_RING_WHEN_SILENT, False, False): BooleanSelector(),
            key(CONF_HAS_SCREEN, False, False): BooleanSelector(),
            key(CONF_SELFVIEW, False, False): BooleanSelector(),
            key(CONF_SELFVIEW_POSITION, False, SELFVIEW_BOTTOM_RIGHT): SelectSelector(
                SelectSelectorConfig(
                    options=SELFVIEW_POSITIONS,
                    translation_key=CONF_SELFVIEW_POSITION,
                    mode=SelectSelectorMode.LIST,
                )
            ),
            key(CONF_SELFVIEW_RATIO, False, round(DEFAULT_SELFVIEW_RATIO * 100)): NumberSelector(
                NumberSelectorConfig(
                    min=10, max=80, step=1, mode=NumberSelectorMode.SLIDER,
                    unit_of_measurement="%",
                )
            ),
            key(CONF_FACE_TRACKING_MOBILE, False, True): BooleanSelector(),
            key(CONF_FACE_TRACKING_PC, False, False): BooleanSelector(),
            key(CONF_FACE_TRACKING_DEBUG, False, False): BooleanSelector(),
            key(CONF_QUICK_ACTION): EntitySelector(
                EntitySelectorConfig(domain=list(QUICK_ACTION_SERVICES))
            ),
            key(CONF_QUICK_ACTION_NAME): TextSelector(),
            key(CONF_REFRESH_IMAGE, False, False): BooleanSelector(),
            key(CONF_REFRESH_IMAGE_INTERVAL, False, DEFAULT_REFRESH_IMAGE_INTERVAL): NumberSelector(
                NumberSelectorConfig(
                    min=2, max=30, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s"
                )
            ),
        }
    )


def _validate_intercom(hass: HomeAssistant, user_input: dict[str, Any]) -> dict[str, str]:
    user_input[CONF_RING_TIMEOUT] = int(user_input[CONF_RING_TIMEOUT])
    if user_input.get(CONF_GO2RTC_URL):
        for stream in (CONF_VIDEO_STREAM, CONF_AUDIO_STREAM, CONF_TALK_STREAM):
            if not user_input.get(stream):
                return {stream: "stream_required"}
    if (action := user_input.get(CONF_QUICK_ACTION)) and not user_input.get(CONF_QUICK_ACTION_NAME):
        state = hass.states.get(action)
        user_input[CONF_QUICK_ACTION_NAME] = state.name if state else action
    return {}


class IntercomSubentryFlow(ConfigSubentryFlow):
    """Add or change one intercom."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Describe a new intercom."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_intercom(self.hass, user_input)
            if not errors:
                user_input[CONF_SELFVIEW_RATIO] /= 100
                return self.async_create_entry(title=user_input[CONF_NAME], data=user_input)
        return self.async_show_form(
            step_id="user", data_schema=_intercom_schema(user_input or {}), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change an existing intercom."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_intercom(self.hass, user_input)
            if not errors:
                user_input[CONF_SELFVIEW_RATIO] /= 100
                return self.async_update_and_abort(
                    self._get_entry(),
                    subentry,
                    title=user_input[CONF_NAME],
                    data=user_input,
                )
        defaults = user_input
        if defaults is None:
            defaults = dict(subentry.data)
            if CONF_SELFVIEW_RATIO in defaults:
                defaults[CONF_SELFVIEW_RATIO] = round(defaults[CONF_SELFVIEW_RATIO] * 100)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_intercom_schema(defaults),
            errors=errors,
        )
