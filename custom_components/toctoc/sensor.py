"""Call state sensor of each intercom."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TocTocConfigEntry
from .const import BRIDGE_STATES, CALL_STATES
from .entity import IntercomEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TocTocConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one call state sensor per intercom, and the bridge video state when it has one."""
    for intercom in entry.runtime_data.intercoms.values():
        entities: list[SensorEntity] = [CallStateSensor(intercom, "call_state")]
        if intercom.keeps_video_open:
            entities.append(BridgeVideoSensor(intercom, "bridge_video"))
        async_add_entities(entities, config_subentry_id=intercom.id)


class BridgeVideoSensor(IntercomEntity, SensorEntity):
    """Whether the bridge is in the intercom's room with its video, ready for the next call."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = BRIDGE_STATES
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_added_to_hass(self) -> None:
        """Follow the bridge checks."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.intercom.async_add_update_listener(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> str | None:
        """Video state in the bridge; unknown until the first check."""
        return self.intercom.bridge_state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why the video is not ready, and the bridge's permanent room."""
        return {
            "erreur": self.intercom.bridge_error,
            "salle": self.intercom.room,
            "etat_salle": self.intercom.bridge_room_state,
        }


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
            "salle": self.intercom.room if call else None,
            "appel": call.key if call else None,
            "debut": call.started.isoformat() if call else None,
            "repondu_par": call.answered_by if call else None,
            "participants": list(call.participants) if call else [],
            "dernier_appel": self.intercom.last_call,
        }
