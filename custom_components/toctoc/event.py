"""Call events of each intercom, usable in automations."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TocTocConfigEntry
from .const import EVENT_TYPES
from .entity import IntercomEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TocTocConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one call event entity per intercom."""
    for intercom in entry.runtime_data.intercoms.values():
        async_add_entities([CallEvent(intercom, "call")], config_subentry_id=intercom.id)


class CallEvent(IntercomEntity, EventEntity):
    """Fires appel_demarre, appel_repondu, appel_termine, appel_manque and appel_refuse."""

    _attr_event_types = EVENT_TYPES

    async def async_added_to_hass(self) -> None:
        """Relay the intercom's call events."""
        await super().async_added_to_hass()
        self.async_on_remove(self.intercom.async_add_event_listener(self._on_event))

    @callback
    def _on_event(self, event_type: str, data: dict[str, Any]) -> None:
        self._trigger_event(event_type, data)
        self.async_write_ha_state()
