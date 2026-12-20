"""Interface loaded in every HA page: call window, Interphone card and panel."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.loader import async_get_integration

from .const import DOMAIN, PANEL_URL_PATH, STATIC_URL

_LOGGER = logging.getLogger(__name__)

WWW = Path(__file__).parent / "www"
# Face-crop's detector (face-crop.js): a pinned version of @mediapipe/tasks-vision, fetched once
# on first start rather than committed to the repo (it's an external lib, not our code). Served
# locally afterwards, like livekit-client.umd.js, with no CDN involved once it's on disk.
VENDOR_DIR = WWW / "vendor" / "mediapipe"
VENDOR_FILES = {
    "vision_bundle.mjs": "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/vision_bundle.mjs",
    "vision_wasm_internal.js": (
        "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/wasm/vision_wasm_internal.js"
    ),
    "vision_wasm_internal.wasm": (
        "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/wasm/vision_wasm_internal.wasm"
    ),
    "blaze_face_short_range.tflite": (
        "https://storage.googleapis.com/mediapipe-models/face_detector/"
        "blaze_face_short_range/float16/1/blaze_face_short_range.tflite"
    ),
}


async def _ensure_vendor_files(hass: HomeAssistant) -> None:
    """Download face-crop's detector files if missing, so a fresh install doesn't need them
    committed to the repo. Best-effort: a failure here only disables face-crop, not TocToc."""
    if all((VENDOR_DIR / name).exists() for name in VENDOR_FILES):
        return
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    client = get_async_client(hass)
    for name, url in VENDOR_FILES.items():
        path = VENDOR_DIR / name
        if path.exists():
            continue
        try:
            response = await client.get(url, timeout=30)
            response.raise_for_status()
            path.write_bytes(response.content)
        except Exception as err:  # noqa: BLE001 - any failure just disables face-crop
            _LOGGER.warning("TocToc : échec du téléchargement de %s (%s) ; recadrage visage désactivé", name, err)
            return


async def async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the interface files, load them on every page and add the panel."""
    await _ensure_vendor_files(hass)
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
