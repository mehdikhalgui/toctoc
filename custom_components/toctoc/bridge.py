"""Client for the doorbell bridge service (pont)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout
from homeassistant.core import HomeAssistant

BRIDGE_TIMEOUT = ClientTimeout(total=10)


class BridgeError(Exception):
    """The bridge service could not be reached or refused the request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


async def async_app_discoveries(hass: HomeAssistant) -> list:
    """Get discovery messages from the TocToc app."""
    if "hassio" not in hass.config.components:
        raise BridgeError("Application TocToc indisponible : Supervisor absent")
    from aiohasupervisor import SupervisorError
    from homeassistant.components.hassio.handler import get_supervisor_client

    try:
        discoveries = await get_supervisor_client(hass).discovery.list()
    except SupervisorError as err:
        raise BridgeError(f"Découverte de l'application impossible : {err}") from err
    return [
        discovery for discovery in discoveries
        if discovery.service == "toctoc" and discovery.addon.endswith("_toctoc_pont")
    ]


class BridgeClient:
    """Keep each intercom's room and video in the bridge, and open its audio during calls."""

    def __init__(self, session: ClientSession, url: str, secret: str) -> None:
        self.session = session
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {secret}"}

    async def configure(self, intercom_id: str, config: dict[str, Any]) -> dict[str, Any]:
        """Have the bridge keep the intercom's video open and stay in its room; returns its status."""
        return await self._request("PUT", self._path(intercom_id), config)

    async def remove(self, intercom_id: str) -> None:
        """Let the bridge leave the room and close the video; an unknown intercom is not an error."""
        await self._request("DELETE", self._path(intercom_id))

    async def start_call(self, intercom_id: str, call: dict[str, Any]) -> None:
        """Open the doorbell audio and talk channel in the intercom's room."""
        await self._request("PUT", f"{self._path(intercom_id)}/appel", call)

    async def end_call(self, intercom_id: str) -> None:
        """Close the call's audio; the bridge stays in the room. No call is not an error."""
        await self._request("DELETE", f"{self._path(intercom_id)}/appel")

    async def health(self) -> dict[str, Any]:
        """Active calls and status of the video and room kept for each intercom."""
        return await self._request("GET", "/sante")

    @staticmethod
    def _path(intercom_id: str) -> str:
        return f"/interphones/{quote(intercom_id, safe='')}"

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            async with self.session.request(
                method,
                f"{self.url}{path}",
                json=payload,
                headers=self.headers,
                timeout=BRIDGE_TIMEOUT,
            ) as resp:
                if resp.status == 404 and method == "DELETE":
                    return {}
                if resp.status >= 400:
                    raise BridgeError(f"Pont : HTTP {resp.status} sur {method} {path}", resp.status)
                if resp.content_type != "application/json":
                    return {}
                data = await resp.json()
                return data if isinstance(data, dict) else {}
        except (ClientError, TimeoutError, ValueError) as err:
            raise BridgeError(f"Pont injoignable : {err}") from err


class LocalBridgeClient(BridgeClient):
    """Resolve the internal bridge app through Supervisor discovery."""

    def __init__(self, hass: HomeAssistant, session: ClientSession) -> None:
        super().__init__(session, "", "")
        self.hass = hass

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        configs: set[tuple[str, str]] = set()
        for discovery in await async_app_discoveries(self.hass):
            url, secret = discovery.config.get("url"), discovery.config.get("secret")
            expected = f"http://{discovery.addon.replace('_', '-')}:8790"
            if url != expected or not isinstance(secret, str) or not secret:
                raise BridgeError("Configuration interne du pont invalide")
            configs.add((url, secret))
        if len(configs) != 1:
            raise BridgeError("Application pont absente ou découverte ambiguë")
        url, secret = configs.pop()
        client = BridgeClient(self.session, url, secret)
        return await client._request(method, path, payload)
