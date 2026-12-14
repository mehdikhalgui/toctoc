import argparse
import asyncio
import logging
import time
from fractions import Fraction
from getpass import getpass

import aiohttp
import av
import numpy as np
from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import candidate_from_sdp
from livekit import rtc

RATE = 48000
SAMPLES = 960
LOG = logging.getLogger("pont")


class MixerTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self):
        super().__init__()
        self.queues = {}
        self.position = 0
        self.started = None

    def add(self, sid):
        queue = asyncio.Queue(maxsize=5)
        self.queues[sid] = queue
        return queue

    def remove(self, sid):
        self.queues.pop(sid, None)

    async def recv(self):
        if self.started is None:
            self.started = time.monotonic()
        else:
            await asyncio.sleep(max(0, self.started + self.position / RATE - time.monotonic()))
            self.started = max(self.started, time.monotonic() - self.position / RATE - 0.02)

        mixed = np.zeros(SAMPLES, dtype=np.int32)
        for queue in self.queues.values():
            try:
                mixed += queue.get_nowait().astype(np.int32)
            except asyncio.QueueEmpty:
                pass
        pcm = np.clip(mixed, -32768, 32767).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = RATE
        frame.pts = self.position
        frame.time_base = Fraction(1, RATE)
        self.position += SAMPLES
        return frame


async def receive_participant(track, sid, mixer):
    queue = mixer.add(sid)
    stream = rtc.AudioStream.from_track(
        track=track, sample_rate=RATE, num_channels=1, frame_size_ms=20
    )
    pending = np.empty(0, dtype=np.int16)
    last_warning = 0.0
    try:
        async for event in stream:
            samples = np.frombuffer(event.frame.data, dtype=np.int16).copy()
            pending = np.concatenate((pending, samples))
            while len(pending) >= SAMPLES:
                chunk, pending = pending[:SAMPLES], pending[SAMPLES:]
                if queue.full():
                    queue.get_nowait()
                    now = time.monotonic()
                    if now - last_warning >= 5:
                        LOG.warning("Audio en retard pour %s : anciennes trames abandonnées", sid)
                        last_warning = now
                queue.put_nowait(chunk)
    finally:
        mixer.remove(sid)
        await stream.aclose()


async def read_signaling(ws, pc, answered):
    pending_candidates = []
    async for msg in ws:
        if msg.type == aiohttp.WSMsgType.ERROR:
            raise RuntimeError(f"Signalisation Frigate interrompue : {ws.exception()}")
        if msg.type != aiohttp.WSMsgType.TEXT:
            continue
        data = msg.json()
        kind = data.get("type")
        value = data.get("value", "")
        if kind == "error":
            raise RuntimeError(f"Erreur WebRTC Frigate : {value}")
        if kind == "webrtc/answer":
            await pc.setRemoteDescription(RTCSessionDescription(sdp=value, type="answer"))
            for candidate in pending_candidates:
                await pc.addIceCandidate(candidate)
            answered.set()
        elif kind == "webrtc/candidate" and value:
            candidate = candidate_from_sdp(value.removeprefix("candidate:"))
            candidate.sdpMid = "0"
            if answered.is_set():
                await pc.addIceCandidate(candidate)
            else:
                pending_candidates.append(candidate)
    raise ConnectionError("Connexion de signalisation Frigate fermée")


async def connect_go2rtc(session, base_url, stream, on_track=None, outgoing=None, kinds=()):
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    connected = asyncio.Event()
    answered = asyncio.Event()

    @pc.on("connectionstatechange")
    def state_changed():
        LOG.info("Flux %s : connexion %s", stream, pc.connectionState)
        if pc.connectionState == "connected":
            connected.set()

    if on_track:
        pc.on("track", on_track)
        for kind in kinds:
            pc.addTransceiver(kind, direction="recvonly")
    if outgoing:
        pc.addTransceiver(outgoing, direction="sendonly")

    ws = await session.ws_connect(f"{base_url.rstrip('/')}/live/webrtc/api/ws", params={"src": stream})
    reader = asyncio.create_task(read_signaling(ws, pc, answered))
    try:
        await pc.setLocalDescription(await pc.createOffer())
        await ws.send_json({"type": "webrtc/offer", "value": pc.localDescription.sdp})
        answer_wait = asyncio.create_task(answered.wait())
        done, _ = await asyncio.wait(
            {reader, answer_wait}, timeout=15, return_when=asyncio.FIRST_COMPLETED
        )
        answer_wait.cancel()
        if reader in done:
            await reader
        if not answered.is_set():
            raise TimeoutError(f"Pas de réponse WebRTC pour {stream}")
        await asyncio.wait_for(connected.wait(), timeout=15)
        if outgoing and not any(
            transceiver.currentDirection in ("sendonly", "sendrecv")
            for transceiver in pc.getTransceivers()
            if transceiver.sender.track is outgoing
        ):
            raise RuntimeError(f"Le flux {stream} n'accepte pas le canal de parole")
        return pc, ws, reader
    except BaseException:
        reader.cancel()
        await ws.close()
        await pc.close()
        raise


async def publish_camera_audio(track, room):
    source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
    local = rtc.LocalAudioTrack.create_audio_track("sonnette-audio", source)
    await room.local_participant.publish_track(
        local, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    LOG.info("Audio de la sonnette publié dans LiveKit")
    while True:
        frame = await track.recv()
        for converted in resampler.resample(frame):
            audio = rtc.AudioFrame(
                converted.to_ndarray().tobytes(), RATE, 1, converted.samples
            )
            await source.capture_frame(audio)


async def publish_camera_video(track, room):
    first = await track.recv()
    width = min(first.width, 640)
    width -= width % 2
    height = max(2, round(first.height * width / first.width / 2) * 2)
    source = rtc.VideoSource(width, height)
    local = rtc.LocalVideoTrack.create_video_track("sonnette-video", source)
    await room.local_participant.publish_track(
        local, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA)
    )
    LOG.info("Vidéo de la sonnette publiée dans LiveKit (%sx%s)", width, height)
    frame = first
    while True:
        pixels = frame.reformat(width=width, height=height, format="rgba").to_ndarray()
        source.capture_frame(rtc.VideoFrame(width, height, rtc.VideoBufferType.RGBA, pixels.tobytes()))
        frame = await track.recv()


async def run(args):
    tasks = set()
    connections = []
    room = None
    mixer = MixerTrack()
    received = set()
    ready = asyncio.Event()
    participant_tasks = {}
    critical_tasks = set()

    def supervise(coro, critical=False):
        task = asyncio.create_task(coro)
        tasks.add(task)
        if critical:
            critical_tasks.add(task)
        return task

    async def probe_track(track):
        await track.recv()
        received.add(track.kind)
        LOG.info("Première trame %s reçue", track.kind)
        if received == {"audio", "video"}:
            ready.set()

    def on_camera_track(track):
        if args.probe:
            supervise(probe_track(track))
        elif track.kind == "audio":
            supervise(publish_camera_audio(track, room), critical=True)
        elif track.kind == "video":
            supervise(publish_camera_video(track, room), critical=True)

    async with aiohttp.ClientSession() as session:
        try:
            if not args.probe:
                token = getpass("Jeton LiveKit du pont (saisie masquée) : ").strip()
                if not token:
                    raise ValueError("Le jeton LiveKit est obligatoire")
                room = rtc.Room()

                @room.on("track_subscribed")
                def subscribed(track, publication, participant):
                    if track.kind == rtc.TrackKind.KIND_AUDIO:
                        LOG.info("Micro reçu : %s", participant.identity)
                        participant_tasks[publication.sid] = supervise(
                            receive_participant(track, publication.sid, mixer)
                        )

                @room.on("track_unsubscribed")
                def unsubscribed(track, publication, participant):
                    task = participant_tasks.pop(publication.sid, None)
                    if task:
                        task.cancel()

                @room.on("disconnected")
                def disconnected(reason):
                    LOG.error("Déconnecté de LiveKit : %s", reason)
                    ready.set()

                await room.connect(args.livekit_url, token)
                LOG.info("Connecté à la salle LiveKit : %s", room.name)

            pc, ws, reader = await connect_go2rtc(
                session, args.frigate_url, args.video_stream,
                on_track=on_camera_track, kinds=("video",)
            )
            connections.append((pc, ws, reader))
            tasks.add(reader)
            pc, ws, reader = await connect_go2rtc(
                session, args.frigate_url, args.audio_stream,
                on_track=on_camera_track, kinds=("audio",)
            )
            connections.append((pc, ws, reader))
            tasks.add(reader)

            if args.probe:
                waiter = supervise(asyncio.wait_for(ready.wait(), timeout=20))
            else:
                pc, ws, reader = await connect_go2rtc(
                    session, args.frigate_url, args.talk_stream, outgoing=mixer
                )
                connections.append((pc, ws, reader))
                tasks.add(reader)
                LOG.info("Pont actif : Ctrl+C pour arrêter et libérer le canal de parole")
                waiter = supervise(ready.wait())

            while True:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    tasks.remove(task)
                    if task.cancelled():
                        continue
                    await task
                    if task is waiter:
                        if args.probe:
                            LOG.info("Test de réception réussi : audio et vidéo")
                        else:
                            raise ConnectionError("La connexion LiveKit a été interrompue")
                        return
                    if task in critical_tasks:
                        raise RuntimeError("Un flux du pont s'est arrêté")
        finally:
            for task in tasks:
                task.cancel()
            for pc, ws, _ in connections:
                await ws.close()
                await pc.close()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if room:
                await room.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Prototype de pont Frigate vers LiveKit")
    parser.add_argument("--frigate-url", default="http://192.168.1.202:5000")
    parser.add_argument("--video-stream", default="sonnette_sub")
    parser.add_argument("--audio-stream", default="sonnette")
    parser.add_argument("--talk-stream", default="sonnette_brut")
    parser.add_argument("--livekit-url", default="wss://livekit.okyto.fr")
    parser.add_argument("--probe", action="store_true", help="tester uniquement la réception audio et vidéo")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("aioice").setLevel(logging.WARNING)
    logging.getLogger("livekit").setLevel(logging.WARNING)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        LOG.info("Pont arrêté")
    except TimeoutError:
        LOG.error("Délai dépassé en attendant la connexion ou les trames audio/vidéo")
        raise SystemExit(1)
    except Exception as exc:
        LOG.error("%s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
