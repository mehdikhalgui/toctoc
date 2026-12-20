import asyncio
import base64
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from aiohttp.test_utils import TestClient, TestServer
from aiohttp import web

import app
import manager

from bridge import (
    START_CODE, SUBSCRIBER_QUEUE, HideLibwebrtc, MixerTrack, SAMPLES, SummarizeDecodeErrors, VideoFeed, VideoInit,
    IntercomRoom, VideoSample, create_app, finish, force_exit_after, parse_fragment, parse_init, token_expiry,
    watch_loop,
)


def box(kind, *parts):
    body = b"".join(parts)
    return (8 + len(body)).to_bytes(4, "big") + kind.encode() + body


def full_box(kind, version, flags, *parts):
    return box(kind, bytes([version]) + flags.to_bytes(3, "big"), *parts)


SPS = b"\x67\x64\x00\x29"
PPS = b"\x68\xee"


def init_segment():
    avcc = box("avcC", b"\x01\x64\x00\x29\xff\xe1", len(SPS).to_bytes(2, "big"), SPS,
               b"\x01", len(PPS).to_bytes(2, "big"), PPS)
    avc1 = box("avc1", bytes(24), (640).to_bytes(2, "big"), (480).to_bytes(2, "big"), bytes(50), avcc)
    stsd = full_box("stsd", 0, 0, (1).to_bytes(4, "big"), avc1)
    mdia = box("mdia",
               full_box("mdhd", 0, 0, bytes(8), (90000).to_bytes(4, "big"), bytes(8)),
               box("minf", box("stbl", stsd)))
    trak = box("trak", full_box("tkhd", 0, 3, bytes(8), (1).to_bytes(4, "big"), bytes(68)), mdia)
    mvex = box("mvex", full_box("trex", 0, 0, (1).to_bytes(4, "big"), (1).to_bytes(4, "big"),
                                 (9000).to_bytes(4, "big"), bytes(8)))
    return box("ftyp", b"iso5") + box("moov", trak, mvex)


def fragment(frames, decode_time=0):
    """Fragment MP4 dont chaque image est une liste de NAL (longueur sur 4 octets)."""
    payloads = [b"".join(len(nal).to_bytes(4, "big") + nal for nal in nals) for nals in frames]
    def build(offset):
        entries = b"".join(len(p).to_bytes(4, "big") for p in payloads)
        trun = full_box("trun", 0, 0x201, len(payloads).to_bytes(4, "big"), offset.to_bytes(4, "big"), entries)
        traf = box("traf", full_box("tfhd", 0, 0x20000, (1).to_bytes(4, "big")),
                   full_box("tfdt", 1, 0, decode_time.to_bytes(8, "big")), trun)
        return box("moof", full_box("mfhd", 0, 0, (1).to_bytes(4, "big")), traf)
    moof = build(0)
    moof = build(len(moof) + 8)
    return moof + box("mdat", *payloads)


class AppTests(unittest.IsolatedAsyncioTestCase):
    def test_launches_bridge_with_shared_secret(self):
        with (
            patch.object(app, "shared_secret", return_value="secret"),
            patch.object(app.bridge, "main") as main,
            patch.dict(app.os.environ, {}, clear=False),
            patch.object(app.sys, "argv", []),
        ):
            app.main()
            main.assert_called_once_with()
            self.assertEqual(app.os.environ["TOCTOC_BRIDGE_SECRET"], "secret")
            self.assertEqual(app.sys.argv, ["bridge.py", "--serve", "--port", "8790"])

    async def test_registers_and_reuses_internal_discovery(self):
        requests = []
        supervisor = web.Application()

        async def info(request):
            return web.json_response({"data": {"slug": "local_toctoc_app", "hostname": "local-toctoc-app"}})

        async def create_discovery(request):
            data = await request.json()
            requests.append(data)
            return web.json_response({"data": {"uuid": "id"}})

        supervisor.router.add_get("/addons/self/info", info)
        supervisor.router.add_post("/discovery", create_discovery)
        server = TestServer(supervisor)
        await server.start_server()
        try:
            with patch.object(app, "SUPERVISOR", str(server.make_url("/")).rstrip("/")), patch.dict(
                app.os.environ, {"SUPERVISOR_TOKEN": "supervisor-token"}
            ):
                await app.announce("secret")
                await app.announce("secret")
            expected = {
                "service": "toctoc",
                "config": {"url": "http://local-toctoc-app:8790", "secret": "secret"},
            }
            self.assertEqual(requests, [expected, expected])
        finally:
            await server.close()

    def test_internal_secret_survives_restart(self):
        with TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            self.assertTrue(app.shared_secret())
            self.assertEqual(app.shared_secret(), app.shared_secret())

    def test_livekit_credentials_and_configuration_survive_restart(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            settings = data / "options.json"
            runtime = data / "livekit.json"
            settings.write_text(json.dumps({
                "bridge_enabled": True, "livekit_enabled": True, "livekit_node_ip": "203.0.113.1"
            }), encoding="utf-8")
            with (
                patch.object(app, "DATA", data),
                patch.object(manager, "DATA", data),
                patch.object(manager, "OPTIONS", settings),
                patch.object(manager, "RUNTIME_CONFIG", runtime),
            ):
                manager.prepare()
                first = manager.credentials()
                manager.prepare()
                self.assertEqual(manager.credentials(), first)
                config = json.loads(runtime.read_text(encoding="utf-8"))
                self.assertEqual(config["rtc"]["node_ip"], "203.0.113.1")
                self.assertEqual(config["keys"], {first["api_key"]: first["api_secret"]})

    def test_livekit_requires_a_valid_advertised_address(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            settings = data / "options.json"
            settings.write_text(json.dumps({
                "bridge_enabled": True, "livekit_enabled": True, "livekit_node_ip": ""
            }), encoding="utf-8")
            with patch.object(app, "DATA", data), patch.object(manager, "OPTIONS", settings):
                with self.assertRaises(ValueError):
                    manager.prepare()

    async def test_health_checks_only_enabled_services(self):
        request = SimpleNamespace(app={"settings": {"bridge_enabled": False, "livekit_enabled": False}})
        with patch.object(manager.asyncio, "open_connection", side_effect=OSError("down")) as connect:
            response = await manager.health(request)
            self.assertEqual(response.status, 200)
            connect.assert_not_called()
            request.app["settings"]["livekit_enabled"] = True
            with self.assertRaises(web.HTTPServiceUnavailable):
                await manager.health(request)
            connect.assert_called_once_with("127.0.0.1", 7880)


class Mp4Tests(unittest.TestCase):
    def test_reads_init_and_fragment_as_annexb(self):
        init = parse_init(init_segment())
        self.assertEqual((init.track_id, init.timescale, init.width, init.height), (1, 90000, 640, 480))
        self.assertEqual(init.length_size, 4)
        self.assertEqual(init.parameter_sets, START_CODE + SPS + START_CODE + PPS)

        idr, delta = b"\x65\x88\x80", b"\x41\x9a\x00"
        samples = parse_fragment(fragment([[idr], [b"\x06\x05", delta]], decode_time=90000), init)
        self.assertEqual([s.key for s in samples], [True, False])
        # Une image clé sans SPS/PPS les reçoit, pour être décodable seule.
        self.assertEqual(samples[0].data, init.parameter_sets + START_CODE + idr)
        self.assertEqual(samples[1].data, START_CODE + b"\x06\x05" + START_CODE + delta)
        self.assertEqual([s.time for s in samples], [1.0, 1.1])


def sample(key, init=None):
    return VideoSample(b"", key, 0.0, init)


class VideoFeedTests(unittest.TestCase):
    def test_new_subscription_starts_from_last_keyframe(self):
        feed = VideoFeed(None, "http://frigate:5000/", "sonnette_sub")
        init = VideoInit(1, 90000, 640, 480, 4, b"")
        frames = [sample(False, init), sample(True, init), sample(False, init), sample(True, init), sample(False, init)]
        for frame in frames:
            feed._add(frame)
        self.assertEqual(feed.state, "pret")
        subscription = feed.subscribe()
        self.assertEqual([subscription.queue.get_nowait() for _ in range(2)], frames[3:])
        self.assertTrue(feed.matches("http://frigate:5000", "sonnette_sub"))

    def test_late_subscription_drops_backlog_until_next_keyframe(self):
        feed = VideoFeed(None, "http://frigate:5000", "sonnette_sub")
        init = VideoInit(1, 90000, 640, 480, 4, b"")
        subscription = feed.subscribe()
        feed._add(sample(True, init))
        for _ in range(SUBSCRIBER_QUEUE):
            feed._add(sample(False, init))
        self.assertTrue(subscription.waiting_key)
        self.assertTrue(subscription.queue.empty())
        key = sample(True, init)
        feed._add(key)
        self.assertIs(subscription.queue.get_nowait(), key)
        self.assertFalse(subscription.behind())


class LogFilterTests(unittest.TestCase):
    def test_hides_only_libwebrtc_messages(self):
        def record(target):
            return logging.LogRecord(
                "livekit", logging.WARNING, __file__, 1, "%s:%s:%s - %s",
                (target, 67, "module", "message"), None,
            )

        log_filter = HideLibwebrtc()
        self.assertFalse(log_filter.filter(record("libwebrtc")))
        self.assertTrue(log_filter.filter(record("livekit_ffi::room_apis::server")))

    def test_summarizes_video_decode_errors(self):
        def record(msg):
            return logging.LogRecord("aiortc.rtcrtpreceiver", logging.WARNING, __file__, 1, msg, (), None)

        decode = "RTCRtpReceiver(%s) failed to decode %s frame: %s"
        log_filter = SummarizeDecodeErrors(interval=60)
        with patch("bridge.time.monotonic", return_value=log_filter.last + 10):
            self.assertFalse(log_filter.filter(record(decode)))
        self.assertTrue(log_filter.filter(record("autre avertissement")))
        with patch("bridge.time.monotonic", return_value=log_filter.last + 61):
            with self.assertLogs("bridge", logging.INFO) as logs:
                self.assertFalse(log_filter.filter(record(decode)))
        self.assertIn("2 images illisibles", logs.output[0])
        self.assertEqual(log_filter.count, 0)


class MixerTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixes_simultaneous_participants_and_clips(self):
        mixer = MixerTrack()
        first = mixer.add("first")
        second = mixer.add("second")
        first.put_nowait(np.full(SAMPLES, 22000, dtype=np.int16))
        second.put_nowait(np.full(SAMPLES, 22000, dtype=np.int16))

        frame = await mixer.recv()
        samples = frame.to_ndarray().reshape(-1)
        self.assertTrue(np.all(samples == 32767))

    async def test_removing_participant_leaves_silence(self):
        mixer = MixerTrack()
        queue = mixer.add("leaving")
        queue.put_nowait(np.full(SAMPLES, 1234, dtype=np.int16))
        mixer.remove("leaving")

        frame = await mixer.recv()
        self.assertTrue(np.all(frame.to_ndarray() == 0))


def jwt(exp):
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS256'})}.{part({'exp': exp, 'sub': 'toctoc-bridge'})}.signature"


def intercom(room="toctoc-porte-ab12", token="jeton", stream="sonnette_sub"):
    return {
        "go2rtc_url": "http://frigate:5000",
        "video_stream": stream,
        "livekit_url": "wss://livekit.example",
        "room": room,
        "token": token,
    }


def call(appel="A1", talk_stream="sonnette_brut"):
    return {"appel": appel, "audio_stream": "sonnette", "talk_stream": talk_stream}


class FakeFeed:
    created = []

    def __init__(self, session, base_url, stream):
        self.base_url, self.stream, self.closed = base_url, stream, False
        self.created.append(self)

    def start(self):
        return self

    async def close(self):
        self.closed = True

    def matches(self, base_url, stream):
        return (self.base_url, self.stream) == (base_url, stream)

    def status(self):
        return {"video_stream": self.stream, "etat": "pret"}


class FakeRoom:
    created = []

    def __init__(self, session, intercom, feed, livekit_url, name, token):
        self.intercom, self.feed, self.livekit_url, self.name = intercom, feed, livekit_url, name
        self.tokens = [token]
        self.call = None
        self.closed = self.busy = self.stopping = False
        self.reconnects = 0
        self.created.append(self)

    def start(self):
        return self

    async def close(self):
        self.closed = True

    def matches(self, livekit_url, name):
        return (self.livekit_url, self.name) == (livekit_url, name)

    def set_token(self, token):
        self.tokens.append(token)

    def reconnect(self):
        self.reconnects += 1

    @property
    def call_id(self):
        return self.call["appel"] if self.call else None

    def start_call(self, call):
        self.call = call

    async def stop_call(self):
        had_call, self.call = self.call is not None, None
        return had_call

    def status(self):
        return {"nom": self.name, "etat": "connecte"}


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeFeed.created, FakeRoom.created = [], []
        self.exits = []
        app = create_app("secret", None, FakeRoom, FakeFeed, exit=lambda: self.exits.append(True))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.auth = {"Authorization": "Bearer secret"}

    async def asyncTearDown(self):
        await self.client.close()

    async def configure(self, name="porte", **options):
        return await self.client.put(f"/interphones/{name}", json=intercom(**options), headers=self.auth)

    async def health(self):
        return await (await self.client.get("/sante", headers=self.auth)).json()

    async def test_rejects_missing_or_wrong_secret(self):
        for headers in ({}, {"Authorization": "Bearer autre"}):
            resp = await self.client.put("/interphones/porte", json=intercom(), headers=headers)
            self.assertEqual(resp.status, 401)
        self.assertEqual(FakeRoom.created, [])

    async def test_rejects_incomplete_intercom_or_call(self):
        payload = intercom()
        del payload["token"]
        resp = await self.client.put("/interphones/porte", json=payload, headers=self.auth)
        self.assertEqual(resp.status, 400)
        await self.configure()
        resp = await self.client.put("/interphones/porte/appel", json={"appel": "A1"}, headers=self.auth)
        self.assertEqual(resp.status, 400)

    async def test_joins_the_permanent_room_and_only_renews_its_token(self):
        self.assertEqual((await self.configure()).status, 201)
        self.assertEqual((await self.configure(token="neuf")).status, 200)
        room = FakeRoom.created[0]
        self.assertEqual((room.name, room.feed, room.tokens), ("toctoc-porte-ab12", FakeFeed.created[0], ["jeton", "neuf"]))
        self.assertEqual(len(FakeRoom.created), 1)
        self.assertEqual((await self.health())["interphones"], {"porte": {
            "video_stream": "sonnette_sub", "etat": "pret",
            "salle": {"nom": "toctoc-porte-ab12", "etat": "connecte"}, "appel": None,
        }})

        await self.client.put("/interphones/porte", json={**intercom(), "reconnecter": True}, headers=self.auth)
        self.assertEqual(room.reconnects, 1)

    async def test_changed_or_removed_intercom_leaves_its_room(self):
        await self.configure()
        self.assertEqual((await self.configure(room="toctoc-entree-ab12")).status, 201)
        await self.configure(room="toctoc-entree-ab12", stream="autre_flux")
        self.assertEqual([room.closed for room in FakeRoom.created], [True, True, False])
        self.assertEqual([feed.closed for feed in FakeFeed.created], [True, True, False])

        self.assertEqual((await self.client.delete("/interphones/porte", headers=self.auth)).status, 204)
        self.assertTrue(FakeRoom.created[2].closed and FakeFeed.created[2].closed)
        self.assertEqual((await self.client.delete("/interphones/porte", headers=self.auth)).status, 404)

    async def test_call_opens_audio_without_leaving_the_room(self):
        resp = await self.client.put("/interphones/porte/appel", json=call(), headers=self.auth)
        self.assertEqual(resp.status, 409)
        await self.configure()
        room = FakeRoom.created[0]

        resp = await self.client.put("/interphones/porte/appel", json=call(), headers=self.auth)
        self.assertEqual(resp.status, 201)
        self.assertEqual(room.call["go2rtc_url"], "http://frigate:5000")
        resp = await self.client.put("/interphones/porte/appel", json=call(), headers=self.auth)
        self.assertEqual((await resp.json())["status"], "deja_actif")
        health = await self.health()
        self.assertEqual((health["appels"], health["interphones"]["porte"]["appel"]), (["porte"], "A1"))

        self.assertEqual((await self.client.delete("/interphones/porte/appel", headers=self.auth)).status, 204)
        self.assertFalse(room.closed)
        self.assertIsNone(room.call)
        self.assertEqual((await self.client.delete("/interphones/porte/appel", headers=self.auth)).status, 404)

    async def test_new_call_on_same_talk_channel_stops_the_other_intercom(self):
        await self.configure()
        await self.configure("garage", room="toctoc-garage-cd34")
        await self.client.put("/interphones/porte/appel", json=call("A1"), headers=self.auth)
        await self.client.put("/interphones/garage/appel", json=call("B1"), headers=self.auth)
        self.assertEqual((await self.health())["appels"], ["garage"])

    async def test_shutdown_does_not_wait_for_a_connection_in_progress(self):
        await self.configure()
        FakeRoom.created[0].busy = True
        await self.client.close()
        self.assertEqual(self.exits, [True])

    async def test_shutdown_leaves_rooms(self):
        await self.configure()
        await self.client.close()
        self.assertEqual(self.exits, [])
        self.assertTrue(FakeRoom.created[0].closed and FakeRoom.created[0].stopping)


class IntercomRoomTests(unittest.IsolatedAsyncioTestCase):
    def room(self, token):
        return IntercomRoom(None, "porte", None, "wss://livekit.example", "toctoc-porte-ab12", token)

    def test_reads_token_expiry(self):
        self.assertEqual(token_expiry(jwt(1234)), 1234)
        self.assertIsNone(token_expiry("pas-un-jeton"))

    async def test_uses_the_token_refreshed_by_livekit_when_it_lasts_longer(self):
        room = self.room(jwt(time.time() + 60))
        room.room = SimpleNamespace(_token=jwt(time.time() + 3600))
        self.assertGreater(room.token_left(), 3000)
        self.assertEqual(room.status()["jeton_restant"], round(room.token_left()))

    async def test_waits_for_home_assistant_when_the_token_has_expired(self):
        room = self.room(jwt(time.time() - 1))
        sessions = []

        async def session():
            sessions.append(room.token)
            await asyncio.Event().wait()

        room._session = session
        with self.assertLogs("bridge", logging.WARNING):
            room.start()
            await asyncio.sleep(0.01)
        self.assertEqual((room.state, sessions), ("erreur", []))
        room.set_token(jwt(time.time() + 3600))
        await asyncio.sleep(0.01)
        self.assertEqual(len(sessions), 1)
        await room.close()

    async def test_reconnects_after_losing_the_room(self):
        room = self.room(jwt(time.time() + 3600))
        attempts = []

        async def session():
            attempts.append(time.monotonic())
            if len(attempts) < 3:
                raise ConnectionError("coupure")
            await asyncio.Event().wait()

        room._session = session
        with patch("bridge.ROOM_RETRY", (0.01,)), self.assertLogs("bridge", logging.WARNING) as logs:
            room.start()
            await asyncio.sleep(0.2)
        self.assertEqual(len(attempts), 3)
        self.assertIn("coupure", logs.output[0])
        await room.close()

    async def test_call_waits_for_the_room_and_is_capped(self):
        room = self.room(jwt(time.time() + 3600))
        with patch("bridge.MAX_CALL", 0.05), self.assertLogs("bridge", logging.WARNING) as logs:
            room.start_call({"appel": "A1"})
            self.assertIsNone(room.call_task)
            self.assertEqual(room.call_id, "A1")
            await asyncio.sleep(0.1)
        self.assertIsNone(room.call)
        self.assertIn("durée maximale", logs.output[0])
        self.assertFalse(await room.stop_call())


class ForceExitTests(unittest.TestCase):
    def test_exits_when_shutdown_is_blocked(self):
        codes = []
        with self.assertLogs("bridge", logging.WARNING) as logs:
            force_exit_after(0.05, exit=codes.append).join(1)
        self.assertEqual(codes, [1])
        self.assertIn("fermeture forcée", logs.output[0])

class FinishTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_caller_still_waits_for_the_task(self):
        release = asyncio.Event()
        task = asyncio.ensure_future(release.wait())
        waiter = asyncio.ensure_future(finish(task))
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        release.set()
        await waiter
        self.assertTrue(task.done())


class WatchLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_reports_a_blocked_loop(self):
        watchdog = asyncio.ensure_future(watch_loop(interval=0.05, threshold=0.2))
        await asyncio.sleep(0.1)
        with self.assertLogs("bridge", logging.WARNING) as logs:
            time.sleep(0.4)
            await asyncio.sleep(0.1)
        watchdog.cancel()
        self.assertIn("Pont figé", logs.output[0])


if __name__ == "__main__":
    unittest.main()
