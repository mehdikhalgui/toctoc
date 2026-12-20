"""Prepare and monitor the services in the TocToc app."""

import asyncio
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets

from aiohttp import web

import app

LOG = logging.getLogger("toctoc.app")
DATA = Path("/data")
OPTIONS = DATA / "options.json"
RUNTIME_CONFIG = Path("/run/toctoc-livekit.json")


def options():
    return json.loads(OPTIONS.read_text(encoding="utf-8"))


def credentials():
    path = DATA / "livekit_credentials.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {"api_key": "toctoc_" + secrets.token_hex(12), "api_secret": secrets.token_urlsafe(48)}
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file)
    if not data.get("api_key") or not data.get("api_secret"):
        raise ValueError("Identifiants LiveKit invalides")
    return data


def prepare():
    config = options()
    app.shared_secret()
    if not config["livekit_enabled"]:
        return
    try:
        node_ip = str(ipaddress.IPv4Address(config["livekit_node_ip"]))
    except ipaddress.AddressValueError as err:
        raise ValueError("Renseigner l'adresse IPv4 annoncée par LiveKit") from err
    auth = credentials()
    server = {
        "port": 7880,
        "bind_addresses": ["0.0.0.0"],
        "rtc": {"tcp_port": 7881, "udp_port": 7882, "node_ip": node_ip},
        "keys": {auth["api_key"]: auth["api_secret"]},
    }
    fd = os.open(RUNTIME_CONFIG, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(server, file)


async def health(request):
    settings = request.app["settings"]
    for enabled, port in (
        (settings["bridge_enabled"], 8790),
        (settings["livekit_enabled"], 7880),
    ):
        if enabled:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 2)
            except (OSError, TimeoutError):
                raise web.HTTPServiceUnavailable(text=f"Service indisponible sur le port {port}")
            writer.close()
            await writer.wait_closed()
    return web.Response(text="OK")


async def serve():
    settings = options()
    livekit = credentials() if settings["livekit_enabled"] else None
    await app.announce(app.shared_secret(), livekit)
    LOG.info("Services TocToc annoncés au Supervisor")
    application = web.Application()
    application["settings"] = settings
    application.router.add_get("/health", health)
    runner = web.AppRunner(application)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 8791).start()
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if sys.argv[1:] == ["--prepare"]:
        prepare()
    elif not sys.argv[1:]:
        asyncio.run(serve())
    else:
        raise SystemExit("Argument inconnu")
