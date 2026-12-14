import argparse
import asyncio
import hmac
import logging
import os
import time
from fractions import Fraction
from getpass import getpass

import aiohttp
import av
import numpy as np
from aiohttp import web
from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import candidate_from_sdp
from livekit import rtc

RATE = 48000
SAMPLES = 960
LOG = logging.getLogger("pont")


class HideLibwebrtc(logging.Filter):
    """Masque les messages internes de libwebrtc relayés par le logger livekit."""

    def filter(self, record):
        return not (isinstance(record.args, tuple) and record.args[:1] == ("libwebrtc",))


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


class Level:
    """Journalise toutes les 5 s le niveau crête d'un flux audio, pour voir s'il porte du son."""

    def __init__(self, name):
        self.name = name
        self.peak = 0
        self.last = time.monotonic()

    def add(self, samples):
        if samples.size:
            self.peak = max(self.peak, int(np.abs(samples.astype(np.int32)).max()))
        now = time.monotonic()
        if now - self.last >= 5:
            level = "silence" if self.peak < 100 else f"{100 * self.peak / 32768:.0f} %"
            LOG.info("Niveau %s : %s", self.name, level)
            self.peak = 0
            self.last = now


async def receive_participant(track, sid, mixer, name):
    queue = mixer.add(sid)
    level = Level(f"micro {name}")
    stream = rtc.AudioStream.from_track(
        track=track, sample_rate=RATE, num_channels=1, frame_size_ms=20
    )
    pending = np.empty(0, dtype=np.int16)
    last_warning = 0.0
    try:
        async for event in stream:
            samples = np.frombuffer(event.frame.data, dtype=np.int16).copy()
            level.add(samples)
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
    level = Level("sonnette")
    while True:
        frame = await track.recv()
        for converted in resampler.resample(frame):
            samples = converted.to_ndarray()
            level.add(samples)
            audio = rtc.AudioFrame(samples.tobytes(), RATE, 1, converted.samples)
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


async def run_bridge(session, *, livekit_url, token, frigate_url, video_stream,
                     audio_stream, talk_stream, probe=False):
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
        if probe:
            supervise(probe_track(track))
        elif track.kind == "audio":
            supervise(publish_camera_audio(track, room), critical=True)
        elif track.kind == "video":
            supervise(publish_camera_video(track, room), critical=True)

    try:
        if not probe:
            room = rtc.Room()

            @room.on("track_subscribed")
            def subscribed(track, publication, participant):
                if track.kind == rtc.TrackKind.KIND_AUDIO:
                    LOG.info("Micro reçu : %s", participant.identity)
                    participant_tasks[publication.sid] = supervise(
                        receive_participant(track, publication.sid, mixer, participant.identity)
                    )

            @room.on("track_unsubscribed")
            def unsubscribed(track, publication, participant):
                task = participant_tasks.pop(publication.sid, None)
                if task:
                    task.cancel()

            @room.on("disconnected")
            def disconnected(reason):
                LOG.info("Déconnecté de LiveKit : %s", reason)
                ready.set()

            await room.connect(livekit_url, token)
            LOG.info("Connecté à la salle LiveKit : %s", room.name)

        pc, ws, reader = await connect_go2rtc(
            session, frigate_url, video_stream,
            on_track=on_camera_track, kinds=("video",)
        )
        connections.append((pc, ws, reader))
        tasks.add(reader)
        pc, ws, reader = await connect_go2rtc(
            session, frigate_url, audio_stream,
            on_track=on_camera_track, kinds=("audio",)
        )
        connections.append((pc, ws, reader))
        tasks.add(reader)

        if probe:
            waiter = supervise(asyncio.wait_for(ready.wait(), timeout=20))
        else:
            pc, ws, reader = await connect_go2rtc(
                session, frigate_url, talk_stream, outgoing=mixer
            )
            connections.append((pc, ws, reader))
            tasks.add(reader)
            LOG.info("Pont actif dans la salle %s", room.name)
            waiter = supervise(ready.wait())

        while True:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                tasks.remove(task)
                if task.cancelled():
                    continue
                await task
                if task is waiter:
                    if probe:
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


async def run(args):
    token = None
    if not args.probe:
        token = getpass("Jeton LiveKit du pont (saisie masquée) : ").strip()
        if not token:
            raise ValueError("Le jeton LiveKit est obligatoire")
    async with aiohttp.ClientSession() as session:
        await run_bridge(
            session,
            livekit_url=args.livekit_url,
            token=token,
            frigate_url=args.frigate_url,
            video_stream=args.video_stream,
            audio_stream=args.audio_stream,
            talk_stream=args.talk_stream,
            probe=args.probe,
        )


CALL_FIELDS = ("room", "token", "livekit_url", "go2rtc_url", "video_stream", "audio_stream", "talk_stream")


def create_app(secret, session, bridge=run_bridge):
    """Service HTTP piloté par l'intégration Home Assistant."""
    calls = {}

    @web.middleware
    async def require_secret(request, handler):
        expected = f"Bearer {secret}"
        if not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
            raise web.HTTPUnauthorized()
        return await handler(request)

    async def stop_call(room):
        entry = calls.pop(room, None)
        if entry:
            entry["task"].cancel()
            await asyncio.gather(entry["task"], return_exceptions=True)
        return entry is not None

    def finished(room, task):
        if calls.get(room, {}).get("task") is task:
            calls.pop(room)
        if task.cancelled():
            LOG.info("Appel %s : pont arrêté", room)
        elif task.exception():
            LOG.info("Appel %s : pont terminé (%s)", room, task.exception())

    async def start(request):
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON invalide")
        if not isinstance(data, dict) or not all(
            isinstance(data.get(name), str) and data[name] for name in CALL_FIELDS
        ):
            raise web.HTTPBadRequest(text=f"Champs obligatoires : {', '.join(CALL_FIELDS)}")
        room = data["room"]
        if room in calls:
            return web.json_response({"room": room, "status": "deja_actif"})
        speaker = (data["go2rtc_url"], data["talk_stream"])
        for other, entry in list(calls.items()):
            if entry["speaker"] == speaker:
                LOG.info("Canal de parole déjà utilisé par %s : ancien appel arrêté", other)
                await stop_call(other)
        task = asyncio.create_task(
            bridge(
                session,
                livekit_url=data["livekit_url"],
                token=data["token"],
                frigate_url=data["go2rtc_url"],
                video_stream=data["video_stream"],
                audio_stream=data["audio_stream"],
                talk_stream=data["talk_stream"],
            )
        )
        calls[room] = {"task": task, "speaker": speaker}
        task.add_done_callback(lambda t: finished(room, t))
        LOG.info("Appel %s : démarrage du pont", room)
        return web.json_response({"room": room, "status": "demarre"}, status=201)

    async def stop(request):
        if not await stop_call(request.match_info["room"]):
            raise web.HTTPNotFound()
        return web.Response(status=204)

    async def health(request):
        return web.json_response({"appels": sorted(calls)})

    async def shutdown(app):
        for room in list(calls):
            await stop_call(room)

    app = web.Application(middlewares=[require_secret])
    app.router.add_post("/appels", start)
    app.router.add_delete("/appels/{room}", stop)
    app.router.add_get("/sante", health)
    app.on_shutdown.append(shutdown)
    return app


async def serve(args):
    secret = os.environ.get("TOCTOC_PONT_SECRET") or getpass(
        "Secret partagé avec Home Assistant (saisie masquée) : "
    ).strip()
    if not secret:
        raise ValueError("Le secret partagé est obligatoire")
    async with aiohttp.ClientSession() as session:
        runner = web.AppRunner(create_app(secret, session))
        await runner.setup()
        await web.TCPSite(runner, args.host, args.port).start()
        LOG.info("Service pont à l'écoute sur %s:%s : Ctrl+C pour arrêter", args.host, args.port)
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Prototype de pont Frigate vers LiveKit")
    parser.add_argument("--frigate-url", default="http://192.168.1.202:5000")
    parser.add_argument("--video-stream", default="sonnette_sub")
    parser.add_argument("--audio-stream", default="sonnette")
    parser.add_argument("--talk-stream", default="sonnette_brut")
    parser.add_argument("--livekit-url", default="wss://livekit.okyto.fr")
    parser.add_argument("--probe", action="store_true", help="tester uniquement la réception audio et vidéo")
    parser.add_argument("--serve", action="store_true", help="attendre les appels envoyés par Home Assistant")
    parser.add_argument("--host", default="0.0.0.0", help="adresse d'écoute du mode --serve")
    parser.add_argument("--port", type=int, default=8790, help="port d'écoute du mode --serve")
    parser.add_argument("--logs-webrtc", action="store_true", help="afficher les messages internes de libwebrtc")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("aioice").setLevel(logging.WARNING)
    logging.getLogger("livekit").setLevel(logging.WARNING)
    if not args.logs_webrtc:
        logging.getLogger("livekit").addFilter(HideLibwebrtc())
    try:
        asyncio.run(serve(args) if args.serve else run(args))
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
