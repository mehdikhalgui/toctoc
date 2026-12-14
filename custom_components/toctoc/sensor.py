"""Call state sensor of each intercom."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TocTocConfigEntry
from .const import CALL_STATES
from .entity import IntercomEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TocTocConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one call state sensor per intercom."""
    for intercom in entry.runtime_data.intercoms.values():
        async_add_entities(
            [CallStateSensor(intercom, "call_state")],
            config_subentry_id=intercom.id,
        )


class CallStateSensor(IntercomEntity, SensorEntity):
    """Idle, ringing or in call, with details of the current and last call."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CALL_STATES

    async def async_added_to_hass(self) -> None:
        """Follow the intercom's call state."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.intercom.async_add_update_listener(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> str:
        """Current call state."""
        return self.intercom.state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Details of the active call and of the previous one."""
        call = self.intercom.call
        return {
            "intercom_id": self.intercom.id,
            "salle": call.room if call else None,
            "debut": call.started.isoformat() if call else None,
            "repondu_par": call.answered_by if call else None,
            "participants": list(call.participants) if call else [],
            "dernier_appel": self.intercom.last_call,
        }
