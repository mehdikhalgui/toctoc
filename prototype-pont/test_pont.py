import asyncio
import logging
import time
import unittest
from unittest.mock import patch

import numpy as np
from aiohttp.test_utils import TestClient, TestServer

from pont import (
    START_CODE, SUBSCRIBER_QUEUE, HideLibwebrtc, MixerTrack, SAMPLES, SummarizeDecodeErrors, VideoFeed, VideoInit,
    VideoSample, create_app, finish, force_exit_after, parse_fragment, parse_init, watch_loop,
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
        with patch("pont.time.monotonic", return_value=log_filter.last + 10):
            self.assertFalse(log_filter.filter(record(decode)))
        self.assertTrue(log_filter.filter(record("autre avertissement")))
        with patch("pont.time.monotonic", return_value=log_filter.last + 61):
            with self.assertLogs("pont", logging.INFO) as logs:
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


def call(room, talk_stream="sonnette_brut"):
    return {
        "room": room,
        "token": "jeton",
        "livekit_url": "wss://livekit.example",
        "go2rtc_url": "http://frigate:5000",
        "video_stream": "sonnette_sub",
        "audio_stream": "sonnette",
        "talk_stream": talk_stream,
    }


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = []
        self.cancelled = []

        async def fake_bridge(session, **kwargs):
            self.started.append(kwargs)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.append(kwargs["token"])
                raise

        self.client = TestClient(TestServer(create_app("secret", None, fake_bridge)))
        await self.client.start_server()
        self.auth = {"Authorization": "Bearer secret"}

    async def asyncTearDown(self):
        await self.client.close()

    async def test_rejects_missing_or_wrong_secret(self):
        for headers in ({}, {"Authorization": "Bearer autre"}):
            resp = await self.client.post("/appels", json=call("a"), headers=headers)
            self.assertEqual(resp.status, 401)
        self.assertEqual(self.started, [])

    async def test_rejects_incomplete_call(self):
        payload = call("a")
        del payload["talk_stream"]
        resp = await self.client.post("/appels", json=payload, headers=self.auth)
        self.assertEqual(resp.status, 400)

    async def test_starts_then_stops_a_call(self):
        resp = await self.client.post("/appels", json=call("salle-1"), headers=self.auth)
        self.assertEqual(resp.status, 201)
        await asyncio.sleep(0)
        self.assertEqual(self.started[0]["frigate_url"], "http://frigate:5000")
        resp = await self.client.get("/sante", headers=self.auth)
        self.assertEqual((await resp.json())["appels"], ["salle-1"])

        resp = await self.client.delete("/appels/salle-1", headers=self.auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(self.cancelled, ["jeton"])
        resp = await self.client.delete("/appels/salle-1", headers=self.auth)
        self.assertEqual(resp.status, 404)

    async def test_new_call_on_same_speaker_replaces_previous(self):
        await self.client.post("/appels", json=call("ancienne"), headers=self.auth)
        await asyncio.sleep(0)
        await self.client.post("/appels", json=call("nouvelle"), headers=self.auth)
        resp = await self.client.get("/sante", headers=self.auth)
        self.assertEqual((await resp.json())["appels"], ["nouvelle"])
        self.assertEqual(len(self.cancelled), 1)

    async def test_stop_does_not_wait_for_a_slow_bridge(self):
        release = asyncio.Event()

        async def slow_bridge(session, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                await finish(asyncio.ensure_future(release.wait()))

        client = TestClient(TestServer(create_app("secret", None, slow_bridge)))
        await client.start_server()
        try:
            with patch("pont.STOP_WAIT", 0.1):
                await client.post("/appels", json=call("lente"), headers=self.auth)
                await asyncio.sleep(0)
                resp = await asyncio.wait_for(
                    client.delete("/appels/lente", headers=self.auth), 2
                )
                self.assertEqual(resp.status, 204)
                resp = await asyncio.wait_for(
                    client.post("/appels", json=call("suivante"), headers=self.auth), 2
                )
                self.assertEqual(resp.status, 201)
        finally:
            release.set()
            await client.close()

    async def test_shutdown_stops_slow_calls_together(self):
        release = asyncio.Event()

        async def slow_bridge(session, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                await finish(asyncio.ensure_future(release.wait()))

        client = TestClient(TestServer(create_app("secret", None, slow_bridge)))
        await client.start_server()
        try:
            with patch("pont.STOP_WAIT", 0.3):
                for room in ("a", "b", "c"):
                    await client.post("/appels", json=call(room, talk_stream=room), headers=self.auth)
                await asyncio.sleep(0)
                start = time.monotonic()
                await client.close()
                self.assertLess(time.monotonic() - start, 0.6)
        finally:
            release.set()
            await client.close()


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


class IntercomFeedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = []

        async def fake_bridge(session, **kwargs):
            self.started.append(kwargs)
            await asyncio.Event().wait()

        self.client = TestClient(TestServer(create_app("secret", None, fake_bridge, feed_factory=FakeFeed)))
        await self.client.start_server()
        self.auth = {"Authorization": "Bearer secret"}

    async def asyncTearDown(self):
        await self.client.close()

    async def configure(self, stream="sonnette_sub"):
        return await self.client.put(
            "/interphones/porte", json={"go2rtc_url": "http://frigate:5000", "video_stream": stream}, headers=self.auth
        )

    async def test_calls_use_the_intercom_feed_kept_open(self):
        self.assertEqual((await self.configure()).status, 201)
        self.assertEqual((await self.configure()).status, 200)
        resp = await self.client.get("/sante", headers=self.auth)
        self.assertEqual((await resp.json())["interphones"], {"porte": {"video_stream": "sonnette_sub", "etat": "pret"}})

        await self.client.post("/appels", json={**call("a"), "interphone": "porte"}, headers=self.auth)
        await self.client.post("/appels", json={**call("b", talk_stream="b"), "interphone": "autre"}, headers=self.auth)
        await asyncio.sleep(0)
        self.assertEqual(self.started[0]["feed"].stream, "sonnette_sub")
        self.assertIsNone(self.started[1]["feed"])

    async def test_changed_or_removed_intercom_closes_its_feed(self):
        FakeFeed.created = []
        await self.configure()
        await self.configure("autre_flux")
        self.assertEqual([feed.closed for feed in FakeFeed.created], [True, False])
        resp = await self.client.get("/sante", headers=self.auth)
        self.assertEqual((await resp.json())["interphones"]["porte"]["video_stream"], "autre_flux")

        self.assertEqual((await self.client.delete("/interphones/porte", headers=self.auth)).status, 204)
        self.assertTrue(FakeFeed.created[1].closed)
        self.assertEqual((await self.client.delete("/interphones/porte", headers=self.auth)).status, 404)

    async def test_rejects_incomplete_intercom(self):
        resp = await self.client.put("/interphones/porte", json={"go2rtc_url": "x"}, headers=self.auth)
        self.assertEqual(resp.status, 400)


class ForceExitTests(unittest.TestCase):
    def test_exits_when_shutdown_is_blocked(self):
        codes = []
        with self.assertLogs("pont", logging.WARNING) as logs:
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
        with self.assertLogs("pont", logging.WARNING) as logs:
            time.sleep(0.4)
            await asyncio.sleep(0.1)
        watchdog.cancel()
        self.assertIn("Pont figé", logs.output[0])


if __name__ == "__main__":
    unittest.main()
