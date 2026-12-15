"""Camera captures taken when someone rings, shown in the notifications."""

from __future__ import annotations

from collections import OrderedDict
import secrets

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.util.hass_dict import HassKey

from .const import CAPTURE_URL, CAPTURES_KEPT, DOMAIN

DATA_CAPTURES: HassKey[Captures] = HassKey(f"{DOMAIN}_captures")


class Captures:
    """The last captures, kept in memory: a notification downloads its image once."""

    def __init__(self) -> None:
        self._images: OrderedDict[str, tuple[str, bytes]] = OrderedDict()

    def add(self, content_type: str, content: bytes) -> str:
        """Keep an image and return its address."""
        name = secrets.token_hex(16)
        self._images[name] = (content_type, content)
        while len(self._images) > CAPTURES_KEPT:
            self._images.popitem(last=False)
        return f"{CAPTURE_URL}/{name}"

    def get(self, name: str) -> tuple[str, bytes] | None:
        """Image kept under this name, if any."""
        return self._images.get(name)


class CaptureView(HomeAssistantView):
    """Serve the captures to logged-in users (the companion app sends its token)."""

    url = CAPTURE_URL + "/{name}"
    name = "api:toctoc:capture"

    def __init__(self, captures: Captures) -> None:
        self.captures = captures

    async def get(self, request: web.Request, name: str) -> web.Response:
        """Send one capture."""
        image = self.captures.get(name)
        if image is None:
            return web.Response(status=404)
        content_type, content = image
        return web.Response(body=content, content_type=content_type)


def async_setup_captures(hass: HomeAssistant) -> Captures:
    """Create the capture store and serve it."""
    captures = hass.data[DATA_CAPTURES] = Captures()
    hass.http.register_view(CaptureView(captures))
    return captures
