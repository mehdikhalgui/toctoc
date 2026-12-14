"""Client for the doorbell bridge service (pont)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout

BRIDGE_TIMEOUT = ClientTimeout(total=10)


class BridgeError(Exception):
    """The bridge service could not be reached or refused the request."""


class BridgeClient:
    """Ask the bridge to join or leave a call room."""

    def __init__(self, session: ClientSession, url: str, secret: str) -> None:
        self.session = session
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {secret}"}

    async def start(self, payload: dict[str, Any]) -> None:
        """Start bridging a doorbell into a room."""
        await self._request("POST", "/appels", payload)

    async def stop(self, room: str) -> None:
        """Stop bridging a room; an unknown room is not an error."""
        await self._request("DELETE", f"/appels/{quote(room, safe='')}")

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> None:
        try:
            async with self.session.request(
                method,
                f"{self.url}{path}",
                json=payload,
                headers=self.headers,
                timeout=BRIDGE_TIMEOUT,
            ) as resp:
                if resp.status == 404 and method == "DELETE":
                    return
                if resp.status >= 400:
                    raise BridgeError(f"Pont : HTTP {resp.status} sur {method} {path}")
        except (ClientError, TimeoutError) as err:
            raise BridgeError(f"Pont injoignable : {err}") from err
