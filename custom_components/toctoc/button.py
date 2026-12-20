"""Ring (test) and hang up buttons of each intercom."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TocTocConfigEntry
from .const import RESULT_ENDED
from .entity import IntercomEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TocTocConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the buttons of each intercom."""
    for intercom in entry.runtime_data.intercoms.values():
        async_add_entities(
            [RingButton(intercom, "ring"), HangUpButton(intercom, "hang_up")],
            config_subentry_id=intercom.id,
        )


class RingButton(IntercomEntity, ButtonEntity):
    """Start a call as if the trigger had been pressed."""

    async def async_press(self) -> None:
        """Ring."""
        await self.intercom.async_ring()


class HangUpButton(IntercomEntity, ButtonEntity):
    """End the active call for everyone."""

    async def async_press(self) -> None:
        """Hang up."""
        await self.intercom.async_end(RESULT_ENDED)
