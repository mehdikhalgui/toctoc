"""Shared bridge settings for all TocToc server entries."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from .const import CONF_BRIDGE_DEVELOPER, CONF_BRIDGE_SECRET, CONF_BRIDGE_URL, DOMAIN

_LOGGER = logging.getLogger(__name__)
DATA_BRIDGE_SETTINGS: HassKey[BridgeSettings] = HassKey("toctoc_bridge_settings")


class BridgeSettings:
    """Persist one bridge selection independently of individual interphones and servers."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store[dict[str, Any]] = Store(hass, 1, "toctoc.bridge", private=True)
        self._lock = asyncio.Lock()
        self._data: dict[str, Any] | None = None
        self._persisted = False

    async def async_load(self) -> dict[str, Any]:
        """Load the settings, retaining an existing external bridge for developer mode."""
        async with self._lock:
            if self._data is None:
                data = await self.store.async_load()
                self._persisted = data is not None
                if data is None:
                    old = [
                        entry.data for entry in self.hass.config_entries.async_entries(DOMAIN)
                        if entry.data.get(CONF_BRIDGE_URL)
                    ]
                    if len({(d[CONF_BRIDGE_URL], d.get(CONF_BRIDGE_SECRET, "")) for d in old}) > 1:
                        _LOGGER.warning(
                            "Plusieurs ponts externes existaient : seul le premier est conservé "
                            "dans la configuration développeur globale"
                        )
                    data = {
                        CONF_BRIDGE_DEVELOPER: False,
                        CONF_BRIDGE_URL: old[0][CONF_BRIDGE_URL] if old else "",
                        CONF_BRIDGE_SECRET: old[0].get(CONF_BRIDGE_SECRET, "") if old else "",
                    }
                self._data = data
            return dict(self._data)

    async def async_save(self, data: dict[str, Any]) -> bool:
        """Save settings and report whether loaded entries need to be reloaded."""
        await self.async_load()
        async with self._lock:
            changed = data != self._data
            if not changed and self._persisted:
                return changed
            await self.store.async_save(data)
            self._data = dict(data)
            self._persisted = True
            return changed


async def async_get_bridge_settings(hass: HomeAssistant) -> BridgeSettings:
    """Return the shared settings, including when a config flow runs before setup."""
    settings = hass.data.get(DATA_BRIDGE_SETTINGS)
    if settings is None:
        settings = hass.data[DATA_BRIDGE_SETTINGS] = BridgeSettings(hass)
    await settings.async_load()
    return settings
