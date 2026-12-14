"""Ring notifications sent to the HA companion app of chosen people."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any

from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util, slugify

_LOGGER = logging.getLogger(__name__)

MOBILE_APP = "mobile_app"
NOTIFY = "notify"
CLEAR = "clear_notification"
LOUD_CHANNEL = "alarm_stream"
RING_CHANNEL = "Interphone"
INFO_CHANNEL = "TocToc"


@dataclass
class Phone:
    """One companion app phone of a recipient."""

    user_id: str
    service: str


class Phones:
    """Resolve recipients and keep their ring notification up to date."""

    def __init__(
        self,
        hass: HomeAssistant,
        intercom_id: str,
        name: str,
        persons: list[str],
        devices: list[str],
        camera: str | None,
        ring_when_silent: bool = False,
    ) -> None:
        self.hass = hass
        self.tag = f"toctoc-{intercom_id}"
        self.name = name
        self.persons = persons
        self.devices = set(devices)
        self.camera = camera
        # alarm_stream plays on the alarm volume, ignoring silent and Do Not Disturb.
        self.ring_channel = LOUD_CHANNEL if ring_when_silent else RING_CHANNEL

    async def recipients(self) -> list[tuple[User, list[str]]]:
        """Users of the chosen people with the notify services of their phones."""
        registry = dr.async_get(self.hass)
        chosen_entries = {
            device.config_entry_id
            for device_id in self.devices
            if (device := registry.async_get(device_id))
        }
        found = []
        for person in self.persons:
            state = self.hass.states.get(person)
            user_id = state and state.attributes.get("user_id")
            user = user_id and await self.hass.auth.async_get_user(user_id)
            if not user or not user.is_active:
                _LOGGER.warning("%s : %s n'a pas de compte HA actif", self.name, person)
                continue
            entries = [
                entry
                for entry in self.hass.config_entries.async_entries(MOBILE_APP)
                if entry.data.get("user_id") == user.id
            ]
            # Chosen phones only restrict the people who own at least one of them.
            if any(entry.entry_id in chosen_entries for entry in entries):
                entries = [e for e in entries if e.entry_id in chosen_entries]
            services = [
                service
                for entry in entries
                if self.hass.services.has_service(
                    NOTIFY, service := f"{MOBILE_APP}_{slugify(entry.data.get('device_name', ''))}"
                )
            ]
            if not services:
                _LOGGER.warning("%s : aucun téléphone avec l'app HA pour %s", self.name, person)
            found.append((user, services))
        return found

    async def _send(self, messages: list[tuple[Phone, dict[str, Any]]]) -> None:
        async def send(phone: Phone, payload: dict[str, Any]) -> None:
            payload = {**payload, "data": {"tag": self.tag, **payload.get("data", {})}}
            try:
                await self.hass.services.async_call(NOTIFY, phone.service, payload, blocking=True)
            except HomeAssistantError as err:
                _LOGGER.warning("%s : notification %s impossible : %s", self.name, phone.service, err)

        await asyncio.gather(*(send(phone, payload) for phone, payload in messages))

    async def ring(self, join_url: Callable[[User], str]) -> list[Phone]:
        """Ring every recipient; each gets a link with their own token."""
        messages = []
        for user, services in await self.recipients():
            url = join_url(user)
            data: dict[str, Any] = {
                "channel": self.ring_channel,
                "priority": "high",
                "ttl": 0,
                "importance": "high",
                "clickAction": url,
                "url": url,
                "actions": [{"action": "URI", "title": "Répondre", "uri": url}],
            }
            if self.camera:
                data["image"] = f"/api/camera_proxy/{self.camera}"
            payload = {
                "title": f"On sonne : {self.name}",
                "message": "Appuyer sur Répondre pour rejoindre l'appel.",
                "data": data,
            }
            messages += [(Phone(user.id, service), payload) for service in services]
        await self._send(messages)
        return [phone for phone, _ in messages]

    async def answered(self, phones: list[Phone], user_id: str | None, by: str) -> None:
        """Tell the others who answered and clear the answerer's notification."""
        taken = {
            "title": f"Appel pris : {self.name}",
            "message": f"Pris par {by}.",
            "data": {"channel": INFO_CHANNEL, "importance": "low"},
        }
        await self._send(
            [(p, {"message": CLEAR} if p.user_id == user_id else taken) for p in phones]
        )

    async def missed(self, phones: list[Phone], started: datetime) -> None:
        """Replace the ring notification by a missed call."""
        missed = {
            "title": f"Appel manqué : {self.name}",
            "message": f"Personne n'a répondu à {dt_util.as_local(started):%H:%M}.",
            "data": {"channel": INFO_CHANNEL},
        }
        await self._send([(p, missed) for p in phones])

    async def clear(self, phones: list[Phone]) -> None:
        """Remove the ring notification."""
        await self._send([(p, {"message": CLEAR}) for p in phones])

