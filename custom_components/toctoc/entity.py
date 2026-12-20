"""Base entity for an intercom."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .intercom import Intercom


class IntercomEntity(Entity):
    """Entity attached to the device of one intercom."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, intercom: Intercom, key: str) -> None:
        self.intercom = intercom
        self._attr_translation_key = key
        self._attr_unique_id = f"{intercom.id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, intercom.id)},
            name=intercom.name,
            manufacturer="TocToc",
            model="Interphone",
        )
