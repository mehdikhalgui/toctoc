"""Call lifecycle of one intercom."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import secrets
from typing import Any
from urllib.parse import urlencode

from homeassistant.auth.models import User
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util, slugify

from .bridge import BridgeClient, BridgeError
from .const import (
    ANSWER_MEET,
    ANSWER_QUERY,
    BRIDGE_IDENTITY,
    BRIDGE_TOKEN_TTL,
    CONF_ANSWER_WITH,
    CONF_AUDIO_STREAM,
    CONF_CAMERA_ENTITY,
    CONF_GO2RTC_URL,
    CONF_HAS_SCREEN,
    CONF_NOTIFY_DEVICES,
    CONF_NOTIFY_PERSONS,
    CONF_RING_TIMEOUT,
    CONF_RING_WHEN_SILENT,
    CONF_TALK_STREAM,
    CONF_TRIGGER_ENTITY,
    CONF_VIDEO_STREAM,
    DEFAULT_RING_TIMEOUT,
    DOMAIN,
    EVENT_ANSWERED,
    EVENT_ENDED,
    EVENT_MISSED,
    EVENT_STARTED,
    LIVEKIT_MEET_URL,
    MAX_CALL_DURATION,
    PANEL_URL_PATH,
    PARTICIPANT_TOKEN_TTL,
    POLL_INTERVAL,
    RESULT_CANCELLED,
    RESULT_ENDED,
    RESULT_MISSED,
    SIGNAL_UPDATE,
    STATE_IDLE,
    STATE_IN_CALL,
    STATE_RINGING,
)
from .livekit import LiveKitClient, LiveKitError
from .phones import Phone, Phones

_LOGGER = logging.getLogger(__name__)

# Entities whose state is the timestamp of the last press: any new value is a press.
TIMESTAMP_DOMAINS = {"event", "button", "input_button"}
USER_IDENTITY_PREFIX = "ha-"
# Pages showing the image while it rings: they do not answer the call.
VIEWER_IDENTITY_PREFIX = "apercu-"


def user_id_of(identity: str) -> str:
    """HA user id of a participant identity `ha-<user id>-<device>`."""
    return identity.removeprefix(USER_IDENTITY_PREFIX).split("-")[0]


@dataclass
class Call:
    """A call created by one trigger."""

    room: str
    started: datetime
    answered: datetime | None = None
    answered_by: str | None = None
    participants: list[str] = field(default_factory=list)
    unsubs: list[CALLBACK_TYPE] = field(default_factory=list)
    ring_timer: CALLBACK_TYPE | None = None
    presses: int = 1
    phones: list[Phone] = field(default_factory=list)
    phones_task: asyncio.Task[None] | None = None


def is_press(event: Event[EventStateChangedData]) -> bool:
    """Tell whether a state change of the trigger entity means someone rang."""
    old, new = event.data["old_state"], event.data["new_state"]
    if old is None or new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    if new.domain in TIMESTAMP_DOMAINS:
        return old.state != STATE_UNAVAILABLE and new.state != old.state
    return new.state == STATE_ON and old.state != STATE_ON


class Intercom:
    """One configured intercom and its current call."""

    def __init__(
        self,
        hass: HomeAssistant,
        subentry: ConfigSubentry,
        livekit: LiveKitClient,
        bridge: BridgeClient | None,
    ) -> None:
        self.hass = hass
        self.id = subentry.subentry_id
        self.name = subentry.title
        self.config = subentry.data
        self.livekit = livekit
        self.bridge = bridge if self.config.get(CONF_GO2RTC_URL) else None
        self.phones = (
            Phones(
                hass,
                self.id,
                self.name,
                self.config[CONF_NOTIFY_PERSONS],
                self.config.get(CONF_NOTIFY_DEVICES, []),
                self.config.get(CONF_CAMERA_ENTITY),
                self.config.get(CONF_RING_WHEN_SILENT, False),
            )
            if self.config.get(CONF_NOTIFY_PERSONS)
            else None
        )
        self.call: Call | None = None
        self.last_call: dict[str, Any] | None = None
        self._update_listeners: list[Callable[[], None]] = []
        self._event_listeners: list[Callable[[str, dict[str, Any]], None]] = []
        self._unsub_trigger: CALLBACK_TYPE | None = None
        self._polling = False

    @property
    def state(self) -> str:
        """Current call state."""
        if self.call is None:
            return STATE_IDLE
        return STATE_IN_CALL if self.call.answered else STATE_RINGING

    @callback
    def async_add_update_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Be told when the call state changes."""
        self._update_listeners.append(listener)
        return lambda: self._update_listeners.remove(listener)

    @callback
    def async_add_event_listener(
        self, listener: Callable[[str, dict[str, Any]], None]
    ) -> CALLBACK_TYPE:
        """Be told of call events."""
        self._event_listeners.append(listener)
        return lambda: self._event_listeners.remove(listener)

    @callback
    def _notify(self, event_type: str | None = None, data: dict[str, Any] | None = None) -> None:
        for listener in list(self._update_listeners):
            listener()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        if event_type:
            for event_listener in list(self._event_listeners):
                event_listener(event_type, data or {})

    @callback
    def info(self) -> dict[str, Any]:
        """State shown by the call window, the card and the panel."""
        call = self.call
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "camera": self.config.get(CONF_CAMERA_ENTITY),
            "screen": self.config.get(CONF_HAS_SCREEN, False),
            "room": call.room if call else None,
            "started": call.started.isoformat() if call else None,
            "answered_by": call.answered_by if call else None,
            "presses": call.presses if call else 0,
            "participants": list(call.participants) if call else [],
            "last_call": self.last_call,
        }

    @callback
    def async_start(self) -> None:
        """Listen to the trigger entity."""
        self._unsub_trigger = async_track_state_change_event(
            self.hass, self.config[CONF_TRIGGER_ENTITY], self._on_trigger
        )

    async def async_shutdown(self) -> None:
        """Stop listening and close any active call."""
        if self._unsub_trigger:
            self._unsub_trigger()
            self._unsub_trigger = None
        await self.async_end(RESULT_CANCELLED)

    @callback
    def _on_trigger(self, event: Event[EventStateChangedData]) -> None:
        if is_press(event):
            self.hass.async_create_task(self.async_ring(), eager_start=True)

    async def async_ring(self) -> bool:
        """Start a call, or ring again everywhere if the call is still ringing."""
        call = self.call
        if call is not None:
            if call.answered:
                _LOGGER.debug("%s : appel en cours, nouvel appui ignoré", self.name)
                return False
            call.presses += 1
            _LOGGER.info("%s : nouvel appui, l'appel sonne à nouveau", self.name)
            self._start_ring_timer(call)
            self._notify()
            self._ring_phones(call)
            return False
        now = dt_util.utcnow()
        call = Call(room=f"{DOMAIN}-{slugify(self.name)}-{now:%Y%m%d%H%M%S}", started=now)
        self.call = call
        self._start_ring_timer(call)
        call.unsubs += [
            async_call_later(self.hass, MAX_CALL_DURATION, self._on_max_duration),
            async_track_time_interval(
                self.hass, self._async_poll, timedelta(seconds=POLL_INTERVAL)
            ),
        ]
        _LOGGER.info("%s : appel démarré dans la salle %s", self.name, call.room)
        self._notify(EVENT_STARTED, {"salle": call.room})
        self._ring_phones(call)
        if self.bridge:
            await self._async_start_bridge(call)
        return True

    @callback
    def _start_ring_timer(self, call: Call) -> None:
        """(Re)start the delay after which an unanswered call is missed."""
        if call.ring_timer:
            call.ring_timer()
        timeout = self.config.get(CONF_RING_TIMEOUT, DEFAULT_RING_TIMEOUT)
        call.ring_timer = async_call_later(self.hass, timeout, self._on_ring_timeout)

    @callback
    def _ring_phones(self, call: Call) -> None:
        if not self.phones:
            return
        phones = self.phones

        async def ring_phones() -> None:
            call.phones = await phones.ring(lambda user: self._answer_url(call, user))

        self._update_phones(call, ring_phones)

    @callback
    def _update_phones(self, call: Call, step: Callable[[], Awaitable[None]]) -> None:
        """Run notification steps of a call one after the other."""
        previous = call.phones_task

        async def run() -> None:
            if previous:
                await asyncio.wait([previous])
            await step()

        call.phones_task = self.hass.async_create_task(run(), eager_start=True)

    async def _async_start_bridge(self, call: Call) -> None:
        assert self.bridge
        try:
            await self.bridge.start(
                {
                    "room": call.room,
                    "token": self.livekit.token(
                        BRIDGE_IDENTITY, call.room, BRIDGE_TOKEN_TTL, self.name
                    ),
                    "livekit_url": self.livekit.url,
                    "go2rtc_url": self.config[CONF_GO2RTC_URL],
                    "video_stream": self.config.get(CONF_VIDEO_STREAM),
                    "audio_stream": self.config.get(CONF_AUDIO_STREAM),
                    "talk_stream": self.config.get(CONF_TALK_STREAM),
                }
            )
        except BridgeError as err:
            _LOGGER.error("%s : le pont n'a pas rejoint l'appel : %s", self.name, err)

    @callback
    def _on_ring_timeout(self, _now: datetime) -> None:
        if self.call and not self.call.answered:
            self.hass.async_create_task(self.async_end(RESULT_MISSED), eager_start=True)

    @callback
    def _on_max_duration(self, _now: datetime) -> None:
        _LOGGER.warning("%s : durée maximale d'appel atteinte", self.name)
        self.hass.async_create_task(self.async_end(RESULT_ENDED), eager_start=True)

    async def _async_poll(self, _now: datetime | None = None) -> None:
        call = self.call
        if call is None or self._polling:
            return
        self._polling = True
        try:
            participants = await self.livekit.list_participants(call.room)
        except LiveKitError as err:
            _LOGGER.debug("%s : participants indisponibles : %s", self.name, err)
            return
        finally:
            self._polling = False
        if self.call is not call:
            return
        others = [
            p
            for p in participants
            if p.get("identity") != BRIDGE_IDENTITY
            and not p.get("identity", "").startswith(VIEWER_IDENTITY_PREFIX)
        ]
        names = [p.get("name") or p.get("identity", "") for p in others]
        if names == call.participants:
            return
        call.participants = names
        if names and not call.answered:
            call.answered = dt_util.utcnow()
            call.answered_by = names[0]
            _LOGGER.info("%s : appel pris par %s", self.name, call.answered_by)
            self._notify(EVENT_ANSWERED, {"par": call.answered_by, "salle": call.room})
            if self.phones:
                phones, by = self.phones, call.answered_by
                identity = others[0].get("identity", "")
                user_id = user_id_of(identity)
                self._update_phones(
                    call, lambda: phones.answered(call.phones, user_id, by)
                )
        elif not names and call.answered:
            await self.async_end(RESULT_ENDED)
        else:
            self._notify()

    async def async_end(self, result: str) -> None:
        """Close the active call, if any, and record its outcome."""
        call = self.call
        if call is None:
            return
        self.call = None
        for unsub in call.unsubs:
            unsub()
        if call.ring_timer:
            call.ring_timer()
        ended = dt_util.utcnow()
        if result == RESULT_ENDED and not call.answered:
            result = RESULT_CANCELLED
        self.last_call = {
            "debut": call.started.isoformat(),
            "fin": ended.isoformat(),
            "resultat": result,
            "repondu_par": call.answered_by,
            "duree": round((ended - call.answered).total_seconds()) if call.answered else 0,
        }
        _LOGGER.info("%s : appel %s (%s)", self.name, call.room, result)
        self._notify(
            EVENT_MISSED if result == RESULT_MISSED else EVENT_ENDED,
            {"salle": call.room, **self.last_call},
        )
        if self.phones and result in (RESULT_MISSED, RESULT_CANCELLED):
            phones = self.phones
            if result == RESULT_MISSED:
                self._update_phones(call, lambda: phones.missed(call.phones, call.started))
            else:
                self._update_phones(call, lambda: phones.clear(call.phones))
        if self.bridge:
            try:
                await self.bridge.stop(call.room)
            except BridgeError as err:
                _LOGGER.warning("%s : arrêt du pont impossible : %s", self.name, err)
        try:
            await self.livekit.delete_room(call.room)
        except LiveKitError as err:
            _LOGGER.warning("%s : fermeture de la salle impossible : %s", self.name, err)

    def _check_user(self, user: User) -> Call:
        if user.system_generated or not user.is_active:
            raise HomeAssistantError("Seuls les utilisateurs Home Assistant peuvent rejoindre un appel")
        if self.call is None:
            raise HomeAssistantError(f"Aucun appel en cours pour {self.name}")
        return self.call

    def join_info(self, user: User) -> dict[str, str]:
        """Give an authenticated HA user what is needed to join the active call."""
        call = self._check_user(user)
        token = self._token(call, user)
        return {
            "url": self.livekit.url,
            "token": token,
            "room": call.room,
            "meet_url": self._meet_url(call, user, token),
        }

    def preview_info(self, user: User) -> dict[str, str]:
        """Give an authenticated HA user a token to watch the doorbell video, without answering."""
        call = self._check_user(user)
        identity = f"{VIEWER_IDENTITY_PREFIX}{user.id}-{secrets.token_hex(3)}"
        return {
            "url": self.livekit.url,
            "token": self.livekit.token(
                identity, call.room, PARTICIPANT_TOKEN_TTL, user.name, viewer=True
            ),
            "room": call.room,
            "bridge": BRIDGE_IDENTITY,
        }

    def _token(self, call: Call, user: User) -> str:
        # One identity per device, so a user can be in the call from two devices.
        identity = f"{USER_IDENTITY_PREFIX}{user.id}-{secrets.token_hex(3)}"
        return self.livekit.token(identity, call.room, PARTICIPANT_TOKEN_TTL, user.name)

    def _answer_url(self, call: Call, user: User) -> str:
        """Link of the Répondre button: the HA call window or LiveKit Meet."""
        if self.config.get(CONF_ANSWER_WITH) == ANSWER_MEET:
            return self._meet_url(call, user)
        return f"/{PANEL_URL_PATH}?" + urlencode({ANSWER_QUERY: self.id})

    def _meet_url(self, call: Call, user: User, token: str | None = None) -> str:
        """LiveKit Meet link already holding the user's token."""
        return f"{LIVEKIT_MEET_URL}?" + urlencode(
            {"liveKitUrl": self.livekit.url, "token": token or self._token(call, user)}
        )
