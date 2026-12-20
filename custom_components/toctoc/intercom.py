"""Call lifecycle of one intercom."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import secrets
from typing import Any
from urllib.parse import urlencode

from homeassistant.auth.models import User
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
    split_entity_id,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util, slugify

from .bridge import BridgeClient, BridgeError, LocalBridgeClient
from .capture import DATA_CAPTURES
from .const import (
    ANSWER_MEET,
    ANSWER_QUERY,
    BRIDGE_CONNECTING,
    BRIDGE_ERROR,
    BRIDGE_FEED_STATES,
    BRIDGE_IDENTITY,
    BRIDGE_READY,
    BRIDGE_ROOM_STATES,
    BRIDGE_TOKEN_RENEW,
    BRIDGE_TOKEN_TTL,
    BRIDGE_UNREACHABLE,
    CAPTURE_WAIT,
    CONF_ANSWER_WITH,
    CONF_AUDIO_STREAM,
    CONF_CAMERA_ENTITY,
    CONF_FACE_TRACKING_DEBUG,
    CONF_FACE_TRACKING_MOBILE,
    CONF_FACE_TRACKING_PC,
    CONF_GO2RTC_URL,
    CONF_HAS_SCREEN,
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
    DEFAULT_RING_TIMEOUT,
    DEFAULT_SELFVIEW_RATIO,
    DOMAIN,
    EVENT_ANSWERED,
    EVENT_DECLINED,
    EVENT_ENDED,
    EVENT_MISSED,
    EVENT_STARTED,
    JOIN_TOKEN_TTL,
    LIVEKIT_MEET_URL,
    MAX_CALL_DURATION,
    MEET_TOKEN_TTL,
    PANEL_URL_PATH,
    POLL_INTERVAL,
    QUICK_ACTION_SERVICES,
    DEFAULT_REFRESH_IMAGE_INTERVAL,
    RESULT_CANCELLED,
    RESULT_DECLINED,
    RESULT_ENDED,
    RESULT_MISSED,
    SELFVIEW_BOTTOM_RIGHT,
    SIGNAL_UPDATE,
    STATE_IDLE,
    STATE_IN_CALL,
    STATE_RINGING,
    VIEWER_TOKEN_TTL,
)
from .livekit import LiveKitClient, LiveKitError
from .phones import Phone, Phones, Ring

_LOGGER = logging.getLogger(__name__)

# Entities whose state is the timestamp of the last press: any new value is a press.
TIMESTAMP_DOMAINS = {"event", "button", "input_button"}
USER_IDENTITY_PREFIX = "ha-"
VIEWER_IDENTITY_PREFIX = "apercu-"


def _check_person(user: User) -> None:
    if user.system_generated or not user.is_active:
        raise HomeAssistantError("Seuls les utilisateurs Home Assistant peuvent rejoindre un appel")


def user_id_of(identity: str) -> str:
    """HA user id of a participant identity `ha-<user id>-<device>`."""
    return identity.removeprefix(USER_IDENTITY_PREFIX).split("-")[0]


def quick_action_name(config: Mapping[str, Any]) -> str:
    """Title of the quick action button."""
    return config.get(CONF_QUICK_ACTION_NAME) or config[CONF_QUICK_ACTION]


@dataclass
class Call:
    """A call created by one trigger, in the intercom's permanent room."""

    started: datetime
    # Identifies the call, and is the random part of its notification button identifiers.
    key: str = field(default_factory=lambda: secrets.token_hex(4).upper())
    # LiveKit identities given a token for this call: only they answer it.
    identities: set[str] = field(default_factory=set)
    deadline: datetime | None = None
    answered: datetime | None = None
    answered_by: str | None = None
    participants: list[str] = field(default_factory=list)
    unsubs: list[CALLBACK_TYPE] = field(default_factory=list)
    ring_timer: CALLBACK_TYPE | None = None
    presses: int = 1
    # User id -> number of presses covered by their refusal.
    declined: dict[str, int] = field(default_factory=dict)
    capture: str | None = None
    capture_task: asyncio.Task[None] | None = None
    phones: list[Phone] = field(default_factory=list)
    phones_task: asyncio.Task[None] | None = None

    def is_declined(self, user_id: str) -> bool:
        """Whether this user refused every press so far."""
        return self.declined.get(user_id, 0) >= self.presses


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
        # Permanent LiveKit room: the bridge stays in it, every call of this intercom takes place in it.
        self.room = f"{DOMAIN}-{slugify(self.name)}-{self.id[:4].lower()}"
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
                self.config.get(CONF_QUICK_ACTION) and quick_action_name(self.config),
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
        # Video and room kept open by the bridge for this intercom (None: not checked yet).
        self.bridge_state: str | None = None
        self.bridge_error: str | None = None
        self.bridge_room_state: str | None = None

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
    def _ring_user_ids(self) -> list[str] | None:
        """Users whose phone was chosen to ring for this intercom, or None if unrestricted."""
        persons = self.config.get(CONF_NOTIFY_PERSONS)
        if not persons:
            return None
        return [
            user_id
            for person in persons
            if (state := self.hass.states.get(person))
            and (user_id := state.attributes.get("user_id"))
        ]

    @callback
    def info(self) -> dict[str, Any]:
        """State shown by the call window, the card and the panel."""
        call = self.call
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "camera": self.config.get(CONF_CAMERA_ENTITY),
            # The bridge sends the go2rtc video during calls; it has priority over the camera.
            "video": bool(
                self.bridge and self.config.get(CONF_GO2RTC_URL) and self.config.get(CONF_VIDEO_STREAM)
            ),
            "screen": self.config.get(CONF_HAS_SCREEN, False),
            "selfview": self.config.get(CONF_SELFVIEW, False),
            "selfview_position": self.config.get(CONF_SELFVIEW_POSITION, SELFVIEW_BOTTOM_RIGHT),
            "selfview_ratio": self.config.get(CONF_SELFVIEW_RATIO, DEFAULT_SELFVIEW_RATIO),
            "face_tracking_mobile": self.config.get(CONF_FACE_TRACKING_MOBILE, True),
            "face_tracking_pc": self.config.get(CONF_FACE_TRACKING_PC, False),
            "face_tracking_debug": self.config.get(CONF_FACE_TRACKING_DEBUG, False),
            "room": self.room,
            "call_id": call.key if call else None,
            "started": call.started.isoformat() if call else None,
            "answered_by": call.answered_by if call else None,
            "presses": call.presses if call else 0,
            "participants": list(call.participants) if call else [],
            # Users who refused every press so far: their windows stay closed.
            "declined": [u for u in call.declined if call.is_declined(u)] if call else [],
            "last_call": self.last_call,
            # None when no person is configured: ring for everyone, as before.
            "ring_users": self._ring_user_ids(),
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
            self._start_capture(call)
            self._notify()
            self._ring_phones(call)
            return False
        now = dt_util.utcnow()
        call = Call(started=now)
        self.call = call
        self._start_ring_timer(call)
        self._start_capture(call)
        call.unsubs += [
            async_call_later(self.hass, MAX_CALL_DURATION, self._on_max_duration),
            async_track_time_interval(
                self.hass, self._async_poll, timedelta(seconds=POLL_INTERVAL)
            ),
        ]
        if self.phones and self.config.get(CONF_REFRESH_IMAGE) and self.config.get(CONF_CAMERA_ENTITY):
            interval = self.config.get(CONF_REFRESH_IMAGE_INTERVAL, DEFAULT_REFRESH_IMAGE_INTERVAL)
            call.unsubs.append(
                async_track_time_interval(
                    self.hass, self._on_refresh, timedelta(seconds=interval)
                )
            )
        _LOGGER.info("%s : appel %s démarré dans la salle %s", self.name, call.key, self.room)
        self._notify(EVENT_STARTED, {"salle": self.room, "appel": call.key})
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
        call.deadline = dt_util.utcnow() + timedelta(seconds=timeout)
        call.ring_timer = async_call_later(self.hass, timeout, self._on_ring_timeout)

    @callback
    def _start_capture(self, call: Call) -> None:
        """Keep an image of the visitor for every notification of this press."""
        camera = self.config.get(CONF_CAMERA_ENTITY)
        if not camera or not self.phones or DATA_CAPTURES not in self.hass.data:
            return
        captures = self.hass.data[DATA_CAPTURES]
        call.capture = None

        async def capture() -> None:
            try:
                image = await async_get_image(self.hass, camera)
            except HomeAssistantError as err:
                _LOGGER.warning("%s : capture de %s impossible : %s", self.name, camera, err)
                return
            call.capture = captures.add(image.content_type, image.content)

        call.capture_task = self.hass.async_create_task(capture(), eager_start=True)

    @callback
    def _ring(self, call: Call) -> Ring:
        """What the notifications show for the current state of the call."""
        return Ring(
            key=call.key,
            presses=call.presses,
            started=call.started,
            deadline=call.deadline or call.started,
            image=call.capture,
        )

    @callback
    def _ring_phones(self, call: Call) -> None:
        if not self.phones:
            return
        phones = self.phones

        async def ring_phones() -> None:
            # The capture is worth a short wait; past it the phone fetches the camera itself.
            if call.capture_task and not call.capture_task.done():
                await asyncio.wait([call.capture_task], timeout=CAPTURE_WAIT)
            call.phones = await phones.ring(
                self._ring(call), lambda user: self._answer_url(call, user)
            )

        self._update_phones(call, ring_phones)

    @callback
    def _on_refresh(self, _now: datetime) -> None:
        """Send a newer camera image to the phones still ringing (Android)."""
        call, phones = self.call, self.phones
        if call is None or call.answered or phones is None:
            return

        async def refresh() -> None:
            if self.call is not call or call.answered:
                return
            ringing = [p for p in call.phones if not call.is_declined(p.user_id)]
            await phones.update(ringing, self._ring(call), live=True)

        self._update_phones(call, refresh)

    @callback
    def _update_phones(self, call: Call, step: Callable[[], Awaitable[None]]) -> None:
        """Run notification steps of a call one after the other."""
        previous = call.phones_task

        async def run() -> None:
            if previous:
                await asyncio.wait([previous])
            await step()

        call.phones_task = self.hass.async_create_task(run(), eager_start=True)

    def _call_payload(self, call: Call) -> dict[str, Any]:
        return {
            "appel": call.key,
            "audio_stream": self.config.get(CONF_AUDIO_STREAM),
            "talk_stream": self.config.get(CONF_TALK_STREAM),
        }

    async def _async_start_bridge(self, call: Call) -> None:
        """Have the bridge open the doorbell audio and talk channel: it is already in the room."""
        assert self.bridge
        try:
            try:
                await self.bridge.start_call(self.id, self._call_payload(call))
            except BridgeError as err:
                if err.status != 409:
                    raise
                # The bridge restarted since the last check: give it the intercom first.
                await self._async_configure()
                await self.bridge.start_call(self.id, self._call_payload(call))
        except BridgeError as err:
            _LOGGER.error("%s : le pont n'a pas ouvert le son de l'appel : %s", self.name, err)

    @property
    def keeps_video_open(self) -> bool:
        """Whether the bridge keeps this intercom's room and video open between calls."""
        return bool(self.bridge and self.config.get(CONF_VIDEO_STREAM))

    async def _async_configure(self, reconnect: bool = False) -> dict[str, Any]:
        """Send the intercom's video settings, room and a new bridge token."""
        assert self.bridge
        config: dict[str, Any] = {
            "go2rtc_url": self.config[CONF_GO2RTC_URL],
            "video_stream": self.config[CONF_VIDEO_STREAM],
            "livekit_url": (
                self.livekit.internal_url or self.livekit.url
                if isinstance(self.bridge, LocalBridgeClient)
                else self.livekit.url
            ),
            "room": self.room,
            # Only in its own room, only camera and microphone, no data messages.
            "token": self.livekit.token(
                BRIDGE_IDENTITY,
                self.room,
                BRIDGE_TOKEN_TTL,
                self.name,
                sources=["camera", "microphone"],
            ),
        }
        if reconnect:
            config["reconnecter"] = True
        return await self.bridge.configure(self.id, config)

    def _needs_config(self, status: Any) -> bool:
        """Whether the bridge lacks the settings, is out of its room or needs a new token."""
        if not isinstance(status, dict):
            return True
        if (status.get("go2rtc_url"), status.get("video_stream")) != (
            self.config[CONF_GO2RTC_URL].rstrip("/"),
            self.config[CONF_VIDEO_STREAM],
        ):
            return True
        room = status.get("salle")
        if not isinstance(room, dict) or room.get("nom") != self.room:
            return True
        left = room.get("jeton_restant")
        return room.get("etat") == "erreur" or not isinstance(left, int) or left < BRIDGE_TOKEN_RENEW

    async def async_sync_bridge(self, intercoms: dict[str, Any] | None) -> None:
        """Keep the bridge in the room with the video, make its audio follow the call, record its status.

        intercoms: the bridge's status per intercom, None if the bridge is unreachable.
        """
        assert self.bridge
        if intercoms is None:
            self._set_bridge_state(BRIDGE_UNREACHABLE, "Pont injoignable", None)
            return
        status = intercoms.get(self.id)
        try:
            if self._needs_config(status):
                status = await self._async_configure()
            elif status.get("salle", {}).get("etat") == "connecte" and not await self._async_check_room():
                _LOGGER.warning("%s : pont absent de la salle %s, il la rejoint", self.name, self.room)
                status = await self._async_configure(reconnect=True)
            call = self.call
            if call is None and status.get("appel"):
                # A call that ended while HA was restarting: free the talk channel.
                await self.bridge.end_call(self.id)
            elif call is not None and status.get("appel") != call.key:
                # The bridge restarted during the call.
                await self.bridge.start_call(self.id, self._call_payload(call))
        except BridgeError as err:
            self._set_bridge_state(BRIDGE_UNREACHABLE, str(err), None)
            return
        room = status.get("salle")
        if not isinstance(room, dict):
            room = {"etat": "erreur", "erreur": "pont sans salle permanente (version trop ancienne ?)"}
        feed_state = BRIDGE_FEED_STATES.get(status.get("etat"), BRIDGE_ERROR)
        room_state = BRIDGE_ROOM_STATES.get(room.get("etat"), BRIDGE_ERROR)
        states = {feed_state, room_state}
        state = next(s for s in (BRIDGE_ERROR, BRIDGE_CONNECTING, BRIDGE_READY) if s in states)
        errors = [status.get("erreur"), room.get("erreur") and f"salle : {room['erreur']}"]
        self._set_bridge_state(state, " ; ".join(e for e in errors if e) or None, room.get("etat"))

    async def _async_check_room(self) -> bool:
        """Whether the bridge is in the room; at rest, also disconnect users left in it."""
        try:
            participants = await self.livekit.list_participants(self.room)
        except LiveKitError as err:
            _LOGGER.debug("%s : participants indisponibles : %s", self.name, err)
            return True
        if self.call is None:
            await self._async_remove_users(participants)
        return any(p.get("identity") == BRIDGE_IDENTITY for p in participants)

    async def _async_remove_users(self, participants: list[dict[str, Any]] | None = None) -> None:
        """Disconnect the users of a finished call; the bridge and the previews stay."""
        try:
            if participants is None:
                participants = await self.livekit.list_participants(self.room)
            for participant in participants:
                identity = participant.get("identity", "")
                if identity.startswith(USER_IDENTITY_PREFIX):
                    await self.livekit.remove_participant(self.room, identity)
        except LiveKitError as err:
            _LOGGER.warning("%s : participants de l'appel non déconnectés : %s", self.name, err)

    @callback
    def _set_bridge_state(self, state: str, error: str | None, room_state: str | None) -> None:
        if (state, error, room_state) == (self.bridge_state, self.bridge_error, self.bridge_room_state):
            return
        if state in (BRIDGE_ERROR, BRIDGE_UNREACHABLE):
            if (state, error) != (self.bridge_state, self.bridge_error):
                _LOGGER.warning("%s : vidéo du pont indisponible (%s)", self.name, error or state)
        elif self.bridge_state in (BRIDGE_ERROR, BRIDGE_UNREACHABLE):
            _LOGGER.info("%s : vidéo du pont rétablie", self.name)
        self.bridge_state, self.bridge_error, self.bridge_room_state = state, error, room_state
        for listener in list(self._update_listeners):
            listener()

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
            participants = await self.livekit.list_participants(self.room)
        except LiveKitError as err:
            _LOGGER.debug("%s : participants indisponibles : %s", self.name, err)
            return
        finally:
            self._polling = False
        if self.call is not call:
            return
        # The room is permanent: only those given a token for this call take part in it
        # (not the bridge, the previews, or someone left over from an earlier call).
        others = [p for p in participants if p.get("identity") in call.identities]
        names = [p.get("name") or p.get("identity", "") for p in others]
        if names == call.participants:
            return
        call.participants = names
        if names and not call.answered:
            call.answered = dt_util.utcnow()
            call.answered_by = names[0]
            _LOGGER.info("%s : appel pris par %s", self.name, call.answered_by)
            self._notify(
                EVENT_ANSWERED, {"par": call.answered_by, "salle": self.room, "appel": call.key}
            )
            if self.phones:
                phones, by = self.phones, call.answered_by
                identity = others[0].get("identity", "")
                user_id = user_id_of(identity)
                self._update_phones(
                    call,
                    lambda: phones.answered(
                        [p for p in call.phones if not call.is_declined(p.user_id)],
                        user_id,
                        self._ring(call),
                        by,
                    ),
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
        _LOGGER.info("%s : appel %s terminé (%s)", self.name, call.key, result)
        event = {RESULT_MISSED: EVENT_MISSED, RESULT_DECLINED: EVENT_DECLINED}.get(result, EVENT_ENDED)
        self._notify(event, {"salle": self.room, "appel": call.key, **self.last_call})
        if self.phones:
            phones = self.phones
            if result == RESULT_MISSED:
                # Those who refused already know: no missed call for them.
                self._update_phones(
                    call,
                    lambda: phones.missed(
                        [p for p in call.phones if not call.is_declined(p.user_id)],
                        self._ring(call),
                    ),
                )
            else:
                self._update_phones(call, lambda: phones.clear(call.phones))
        if self.bridge:
            # The bridge closes the audio and frees the talk channel, but stays in the room.
            try:
                await self.bridge.end_call(self.id)
            except BridgeError as err:
                _LOGGER.warning("%s : fermeture du son de l'appel impossible : %s", self.name, err)
        await self._async_remove_users()

    async def async_decline(self, user_id: str, presses: int | None = None) -> None:
        """A user refuses the call for the presses they have seen (all of them by default).

        Their notifications and windows close; if every person notified refused a call
        nobody answered, it ends.
        """
        call = self.call
        if call is None:
            return
        covered = call.presses if presses is None else max(0, min(presses, call.presses))
        if covered <= call.declined.get(user_id, 0):
            return
        call.declined[user_id] = covered
        if not call.is_declined(user_id):
            # Refused an earlier press: the newer one still rings for them.
            return
        _LOGGER.info("%s : appel refusé par l'utilisateur %s", self.name, user_id)
        recipients = {p.user_id for p in call.phones}
        if not call.answered and recipients and all(call.is_declined(u) for u in recipients):
            await self.async_end(RESULT_DECLINED)
            return
        mine = [p for p in call.phones if p.user_id == user_id]
        if self.phones and mine:
            phones = self.phones
            self._update_phones(call, lambda: phones.clear(mine))
        self._notify()

    async def async_quick_action(self, user_id: str) -> None:
        """Run the intercom's quick action for a person notified of the active call."""
        call = self.call
        entity_id = self.config.get(CONF_QUICK_ACTION)
        if call is None or not entity_id:
            return
        if user_id not in {p.user_id for p in call.phones}:
            _LOGGER.warning("%s : action rapide refusée à l'utilisateur %s", self.name, user_id)
            return
        domain = split_entity_id(entity_id)[0]
        service = QUICK_ACTION_SERVICES.get(domain)
        if service is None:
            _LOGGER.error("%s : %s ne peut pas servir d'action rapide", self.name, entity_id)
            return
        _LOGGER.info("%s : action rapide %s.%s sur %s", self.name, domain, service, entity_id)
        try:
            await self.hass.services.async_call(
                domain,
                service,
                {"entity_id": entity_id},
                blocking=True,
                context=Context(user_id=user_id),
            )
        except HomeAssistantError as err:
            _LOGGER.error("%s : action rapide impossible : %s", self.name, err)
        # Android removes a notification when one of its buttons is used: show it again, silently.
        if self.call is not call or self.phones is None or call.is_declined(user_id):
            return
        phones = self.phones
        mine = [p for p in call.phones if p.user_id == user_id and not p.ios]
        if call.answered:
            by = call.answered_by or ""
            self._update_phones(call, lambda: phones.taken(mine, self._ring(call), by))
        else:
            self._update_phones(call, lambda: phones.update(mine, self._ring(call)))

    def _check_user(self, user: User) -> Call:
        _check_person(user)
        if self.call is None:
            raise HomeAssistantError(f"Aucun appel en cours pour {self.name}")
        return self.call

    def join_info(self, user: User) -> dict[str, str]:
        """Give an authenticated HA user what is needed to join the active call."""
        call = self._check_user(user)
        return {
            "url": self.livekit.url,
            "token": self._token(call, user, JOIN_TOKEN_TTL),
            "room": self.room,
            "meet_url": self._meet_url(call, user),
        }

    def preview_info(self, user: User) -> dict[str, str]:
        """Give an authenticated HA user a token to watch, and speak to, the doorbell at rest.

        The participant stays hidden even once talking: this is not a call, so it is never
        shown to the person outside, does not ring anyone and is not logged in the history.
        It may publish a microphone, and a camera too if the intercom has a screen.
        """
        _check_person(user)
        identity = f"{VIEWER_IDENTITY_PREFIX}{user.id}-{secrets.token_hex(3)}"
        sources = ["microphone", "camera"] if self.config.get(CONF_HAS_SCREEN, False) else ["microphone"]
        return {
            "url": self.livekit.url,
            "token": self.livekit.token(
                identity, self.room, VIEWER_TOKEN_TTL, user.name, hidden=True, sources=sources
            ),
            "room": self.room,
            "bridge": BRIDGE_IDENTITY,
        }

    def _token(self, call: Call, user: User, ttl: int) -> str:
        # One identity per device, so a user can be in the call from two devices.
        identity = f"{USER_IDENTITY_PREFIX}{user.id}-{secrets.token_hex(3)}"
        call.identities.add(identity)
        return self.livekit.token(identity, self.room, ttl, user.name)

    def _answer_url(self, call: Call, user: User) -> str:
        """Link of the Répondre button: the HA call window or LiveKit Meet."""
        if self.config.get(CONF_ANSWER_WITH) == ANSWER_MEET:
            return self._meet_url(call, user)
        return f"/{PANEL_URL_PATH}?" + urlencode({ANSWER_QUERY: self.id})

    def _meet_url(self, call: Call, user: User) -> str:
        """LiveKit Meet link already holding the user's token."""
        return f"{LIVEKIT_MEET_URL}?" + urlencode(
            {"liveKitUrl": self.livekit.url, "token": self._token(call, user, MEET_TOKEN_TTL)}
        )
