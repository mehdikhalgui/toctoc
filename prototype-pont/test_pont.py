import asyncio
import logging
import unittest

import numpy as np
from aiohttp.test_utils import TestClient, TestServer

from pont import HideLibwebrtc, MixerTrack, SAMPLES, create_app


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


if __name__ == "__main__":
    unittest.main()
