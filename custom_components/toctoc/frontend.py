"""Interface loaded in every HA page: call window, Interphone card and panel."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN, PANEL_URL_PATH, STATIC_URL

WWW = Path(__file__).parent / "www"


async def async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the interface files, load them on every page and add the panel."""
    version = (await async_get_integration(hass, DOMAIN)).version
    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL, str(WWW), cache_headers=False)]
    )
    module_url = f"{STATIC_URL}/toctoc.js?v={version}"
    frontend.add_extra_js_url(hass, module_url)
    frontend.async_register_built_in_panel(
        hass,
        "custom",
        sidebar_title="Interphone",
        sidebar_icon="mdi:doorbell-video",
        frontend_url_path=PANEL_URL_PATH,
        config={
            "_panel_custom": {
                "name": "toctoc-panel",
                "module_url": module_url,
                "embed_iframe": False,
                "trust_external": False,
            }
        },
        require_admin=False,
    )
