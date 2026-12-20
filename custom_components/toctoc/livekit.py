"""Minimal LiveKit client: access tokens and RoomService API (Twirp over HTTP)."""

from __future__ import annotations

import time
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from homeassistant.core import HomeAssistant
import jwt

from .bridge import BridgeError, async_app_discoveries

API_TIMEOUT = ClientTimeout(total=10)


class LiveKitError(Exception):
    """LiveKit server unreachable or returned an error."""


class LiveKitAuthError(LiveKitError):
    """LiveKit rejected the API key or secret."""


async def async_integrated_credentials(hass: HomeAssistant) -> tuple[str, str, str]:
    """Resolve the enabled app server and its credentials through Supervisor."""
    try:
        discoveries = await async_app_discoveries(hass)
    except BridgeError as err:
        raise LiveKitError(str(err)) from err
    configs: set[tuple[str, str, str]] = set()
    for discovery in discoveries:
        info = discovery.config.get("livekit")
        if info is None:
            continue
        if not isinstance(info, dict):
            raise LiveKitError("Configuration LiveKit interne invalide")
        url, key, secret = info.get("url"), info.get("api_key"), info.get("api_secret")
        expected = f"ws://{discovery.addon.replace('_', '-')}:7880"
        if url != expected or not isinstance(key, str) or not key or not isinstance(secret, str) or not secret:
            raise LiveKitError("Configuration LiveKit interne invalide")
        configs.add((url, key, secret))
    if len(configs) != 1:
        raise LiveKitError("Serveur LiveKit intégré absent ou découverte ambiguë")
    return configs.pop()


def create_token(
    api_key: str,
    api_secret: str,
    identity: str,
    video: dict[str, Any],
    ttl: int,
    name: str | None = None,
) -> str:
    """Create a signed LiveKit access token."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": api_key,
        "sub": identity,
        "nbf": now,
        "exp": now + ttl,
        "video": video,
    }
    if name:
        claims["name"] = name
    return jwt.encode(claims, api_secret, algorithm="HS256")


def api_url(livekit_url: str) -> str:
    """Convert the client WebSocket URL into the HTTP API base URL."""
    url = livekit_url.rstrip("/")
    if url.startswith("wss://"):
        return "https://" + url.removeprefix("wss://")
    if url.startswith("ws://"):
        return "http://" + url.removeprefix("ws://")
    return url


class LiveKitClient:
    """Access a LiveKit server with the integration's API credentials."""

    def __init__(
        self, session: ClientSession, url: str, api_key: str, api_secret: str,
        *, internal_url: str | None = None,
    ) -> None:
        self.session = session
        self.url = url
        self.api_key = api_key
        self.api_secret = api_secret
        self.internal_url = internal_url

    def token(
        self,
        identity: str,
        room: str,
        ttl: int,
        name: str | None = None,
        *,
        viewer: bool = False,
        hidden: bool | None = None,
        sources: list[str] | None = None,
    ) -> str:
        """Create a token allowing a participant to join one room.

        A viewer only receives media, and is hidden from the other participants by default.
        With sources, the participant may only publish those (camera, microphone...)
        and sends no data messages. `hidden` overrides the default hidden state on its own,
        so a participant can publish (e.g. a microphone) while staying hidden from the others.
        """
        grants: dict[str, Any] = {
            "roomJoin": True,
            "room": room,
            "canPublish": not viewer,
            "canSubscribe": True,
            "canPublishData": not viewer and sources is None,
        }
        if hidden if hidden is not None else viewer:
            grants["hidden"] = True
        if sources is not None:
            grants["canPublishSources"] = sources
        return create_token(self.api_key, self.api_secret, identity, grants, ttl, name)

    async def _call(
        self, method: str, video: dict[str, Any], body: dict[str, Any]
    ) -> dict[str, Any] | None:
        token = create_token(self.api_key, self.api_secret, "toctoc-ha", video, 60)
        try:
            async with self.session.post(
                f"{api_url(self.internal_url or self.url)}/twirp/livekit.RoomService/{method}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=API_TIMEOUT,
            ) as resp:
                if resp.status == 401:
                    raise LiveKitAuthError("Clé ou secret API LiveKit refusé")
                if resp.status == 404:
                    return None
                if resp.status >= 400:
                    raise LiveKitError(f"LiveKit {method} : HTTP {resp.status}")
                return await resp.json(content_type=None)
        except (ClientError, TimeoutError) as err:
            raise LiveKitError(f"LiveKit injoignable : {err}") from err

    async def list_rooms(self) -> list[dict[str, Any]]:
        """List active rooms; used to validate credentials."""
        data = await self._call("ListRooms", {"roomList": True}, {})
        return (data or {}).get("rooms", [])

    async def list_participants(self, room: str) -> list[dict[str, Any]]:
        """List participants of a room; an unknown room has none."""
        data = await self._call(
            "ListParticipants", {"roomAdmin": True, "room": room}, {"room": room}
        )
        return (data or {}).get("participants", [])

    async def remove_participant(self, room: str, identity: str) -> None:
        """Disconnect one participant; one already gone is not an error."""
        await self._call(
            "RemoveParticipant",
            {"roomAdmin": True, "room": room},
            {"room": room, "identity": identity},
        )
