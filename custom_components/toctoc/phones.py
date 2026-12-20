"""Ring notifications sent to the HA companion app of chosen people (Android and iOS)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
import time
from typing import Any

from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util, slugify

from .const import ACTION_DECLINE, ACTION_PREFIX, ACTION_QUICK, MAX_CALL_DURATION, PANEL_URL_PATH

_LOGGER = logging.getLogger(__name__)

MOBILE_APP = "mobile_app"
NOTIFY = "notify"
CLEAR = "clear_notification"
LOUD_CHANNEL = "alarm_stream"
RING_CHANNEL = "Interphone"
INFO_CHANNEL = "TocToc"
ICON = "mdi:doorbell-video"
APPLE_SYSTEMS = {"iOS", "iPadOS", "macOS"}
# The ring notification removes itself a bit after the call becomes missed, in case HA
# could not replace it (restart during a call).
TIMEOUT_MARGIN = 15


def action_id(kind: str, key: str, *extra: int) -> str:
    """Identifier of a notification button handled by TocToc."""
    return "_".join([ACTION_PREFIX, kind, key, *map(str, extra)])


@dataclass(frozen=True)
class Phone:
    """One companion app phone of a recipient, with its personal Répondre link."""

    user_id: str
    service: str
    ios: bool = False
    url: str = ""


@dataclass(frozen=True)
class Ring:
    """What the notifications of a call show."""

    key: str
    presses: int
    started: datetime
    deadline: datetime
    image: str | None = None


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
        quick_action: str | None = None,
    ) -> None:
        self.hass = hass
        self.tag = f"toctoc-{intercom_id}"
        self.name = name
        self.persons = persons
        self.devices = set(devices)
        self.camera = camera
        self.ring_when_silent = ring_when_silent
        # alarm_stream plays on the alarm volume, ignoring silent and Do Not Disturb.
        self.ring_channel = LOUD_CHANNEL if ring_when_silent else RING_CHANNEL
        self.quick_action = quick_action

    async def recipients(self) -> list[tuple[User, list[tuple[str, bool]]]]:
        """Users of the chosen people with their phones' notify services and whether they are Apple."""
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
                (service, entry.data.get("os_name") in APPLE_SYSTEMS)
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

    def _quick_actions(self, ring: Ring) -> list[dict[str, Any]]:
        if not self.quick_action:
            return []
        # The phone must be unlocked first (iOS, Android 12+): no opening the door from the lock screen.
        return [
            {
                "action": action_id(ACTION_QUICK, ring.key),
                "title": self.quick_action,
                "authenticationRequired": True,
            }
        ]

    @staticmethod
    def _data(phone: Phone, url: str, image: str | None, data: dict[str, Any]) -> dict[str, Any]:
        """Add the link and image with each platform's keys."""
        if phone.ios:
            data = {"url": url, **data}
        else:
            data = {"clickAction": url, "notification_icon": ICON, "visibility": "public", **data}
        if image:
            data["image"] = image
        return data

    def _ring_payload(
        self, phone: Phone, ring: Ring, update: bool = False, live: bool = False
    ) -> dict[str, Any]:
        remaining = max(1, round((ring.deadline - dt_util.utcnow()).total_seconds()))
        decline: dict[str, Any] = {
            "action": action_id(ACTION_DECLINE, ring.key, ring.presses),
            "title": "Refuser",
        }
        if phone.ios:
            decline["destructive"] = True
        actions = [
            {"action": "URI", "title": "Répondre", "uri": phone.url},
            decline,
            *self._quick_actions(ring),
        ]
        message = "Appuyer sur Répondre pour rejoindre l'appel."
        if ring.presses > 1:
            message = f"On a sonné {ring.presses} fois. {message}"
        if phone.ios:
            if self.ring_when_silent:
                push: dict[str, Any] = {"sound": {"name": "default", "critical": 1, "volume": 1.0}}
            else:
                push = {"sound": "default", "interruption-level": "time-sensitive"}
            data: dict[str, Any] = {"actions": actions, "push": push}
            # Live camera stream when the notification is expanded.
            if self.camera:
                data["entity_id"] = self.camera
            data = self._data(phone, f"/{PANEL_URL_PATH}", None, data)
        else:
            image = ring.image
            if live and self.camera:
                # A new address each time, or the phone shows the image it already has.
                image = f"/api/camera_proxy/{self.camera}?t={time.time_ns() // 1_000_000}"
            elif not image and self.camera:
                image = f"/api/camera_proxy/{self.camera}"
            data = self._data(
                phone,
                f"/{PANEL_URL_PATH}",
                image,
                {
                    "channel": self.ring_channel,
                    "priority": "high",
                    "ttl": 0,
                    "importance": "high",
                    "actions": actions,
                    "chronometer": True,
                    "when": remaining,
                    "when_relative": True,
                    "timeout": remaining + TIMEOUT_MARGIN,
                },
            )
            if update:
                data["alert_once"] = True
        return {"title": f"On sonne : {self.name}", "message": message, "data": data}

    async def ring(self, ring: Ring, join_url: Callable[[User], str]) -> list[Phone]:
        """Ring every recipient; each gets a link with their own token."""
        phones = [
            Phone(user.id, service, ios, join_url(user))
            for user, services in await self.recipients()
            for service, ios in services
        ]
        await self._send([(phone, self._ring_payload(phone, ring)) for phone in phones])
        return phones

    async def update(self, phones: list[Phone], ring: Ring, live: bool = False) -> None:
        """Show the ring notification again without ringing (Android), with a new image if live."""
        await self._send(
            [(p, self._ring_payload(p, ring, update=True, live=live)) for p in phones if not p.ios]
        )

    def _taken_payload(self, phone: Phone, ring: Ring, by: str) -> dict[str, Any]:
        actions = [{"action": "URI", "title": "Rejoindre", "uri": phone.url}, *self._quick_actions(ring)]
        if phone.ios:
            extra: dict[str, Any] = {"push": {"interruption-level": "passive"}}
        else:
            extra = {"channel": INFO_CHANNEL, "importance": "low", "timeout": MAX_CALL_DURATION}
        return {
            "title": f"Appel pris : {self.name}",
            "message": f"Pris par {by}.",
            "data": self._data(phone, f"/{PANEL_URL_PATH}", ring.image, {**extra, "actions": actions}),
        }

    async def taken(self, phones: list[Phone], ring: Ring, by: str) -> None:
        """Tell these phones who answered, with a button to join."""
        await self._send([(p, self._taken_payload(p, ring, by)) for p in phones])

    async def answered(self, phones: list[Phone], user_id: str | None, ring: Ring, by: str) -> None:
        """Tell the others who answered and clear the answerer's notification."""
        await self._send(
            [
                (p, {"message": CLEAR} if p.user_id == user_id else self._taken_payload(p, ring, by))
                for p in phones
            ]
        )

    async def missed(self, phones: list[Phone], ring: Ring) -> None:
        """Replace the ring notification by a missed call."""
        url = f"/{PANEL_URL_PATH}"
        message = f"Personne n'a répondu à {dt_util.as_local(ring.started):%H:%M}."
        if ring.presses > 1:
            message += f" On a sonné {ring.presses} fois."
        actions = [{"action": "URI", "title": "Voir", "uri": url}]

        def payload(phone: Phone) -> dict[str, Any]:
            extra = {} if phone.ios else {"channel": INFO_CHANNEL}
            return {
                "title": f"Appel manqué : {self.name}",
                "message": message,
                "data": self._data(phone, url, ring.image, {**extra, "actions": actions}),
            }

        await self._send([(p, payload(p)) for p in phones])

    async def clear(self, phones: list[Phone]) -> None:
        """Remove the ring notification."""
        await self._send([(p, {"message": CLEAR}) for p in phones])
