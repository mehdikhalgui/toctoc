"""Start the bridge as a Home Assistant app and announce its internal endpoint."""

import asyncio
import logging
import os
from pathlib import Path
import secrets
import sys

import aiohttp

import bridge

LOG = logging.getLogger("bridge")
DATA = Path("/data")
SUPERVISOR = "http://supervisor"
PORT = 8790


def shared_secret():
    path = DATA / "bridge_secret"
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        secret = secrets.token_urlsafe(32)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(secret)
        return secret


async def announce(secret, livekit=None):
    socket = os.environ.get("SUPERVISOR_SOCKET")
    connector = aiohttp.UnixConnector(path=socket) if socket else None
    headers = {} if socket else {"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}"}
    base = "http://localhost" if socket else SUPERVISOR
    async with aiohttp.ClientSession(headers=headers, connector=connector) as session:
        async with session.get(f"{base}/addons/self/info") as response:
            response.raise_for_status()
            app = (await response.json())["data"]
        config = {"url": f"http://{app['hostname']}:{PORT}", "secret": secret}
        if livekit is not None:
            config["livekit"] = {
                **livekit,
                "url": f"ws://{app['hostname']}:7880",
            }
        async with session.post(
            f"{base}/discovery", json={"service": "toctoc", "config": config}
        ) as response:
            response.raise_for_status()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    secret = shared_secret()
    if not secret:
        raise ValueError("Le secret interne du pont est vide")
    os.environ["TOCTOC_BRIDGE_SECRET"] = secret
    sys.argv = ["bridge.py", "--serve", "--port", str(PORT)]
    bridge.main()


if __name__ == "__main__":
    main()
