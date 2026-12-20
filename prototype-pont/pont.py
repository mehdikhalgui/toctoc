import argparse
import asyncio
import base64
import hmac
import json
import logging
import os
import signal
import struct
import threading
import time
from dataclasses import dataclass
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
CONNECT_TIMEOUT = 15
CLOSE_TIMEOUT = 3
STOP_WAIT = 5
SHUTDOWN_WAIT = 10
# Ctrl+C : au-delà, la fermeture LiveKit est abandonnée et le processus s'arrête aussitôt.
SHUTDOWN_GRACE = 0.4
# Salle permanente : attente entre deux essais de connexion, et durée maximale d'un appel.
ROOM_RETRY = (1, 2, 5, 10, 30)
MAX_CALL = 2 * 3600
# Flux vidéo permanent : silence toléré avant de se reconnecter, et attente entre deux essais.
FEED_STALL = 10
FEED_RETRY = (1, 2, 5, 10, 30)
# Images gardées depuis la dernière image clé (go2rtc en envoie environ une par seconde).
GOP_LIMIT = 300
SUBSCRIBER_QUEUE = 120
# Seul le H.264 est demandé : go2rtc n'envoie alors que la vidéo.
MSE_CODECS = "avc1.640029,avc1.64002A,avc1.640033,avc1.4D401F,avc1.42E01E"
START_CODE = b"\x00\x00\x00\x01"
LOG = logging.getLogger("pont")


class HideLibwebrtc(logging.Filter):
    """Masque les messages internes de libwebrtc relayés par le logger livekit."""

    def filter(self, record):
        return not (isinstance(record.args, tuple) and record.args[:1] == ("libwebrtc",))


class SummarizeDecodeErrors(logging.Filter):
    """Remplace les erreurs de décodage d'aiortc par un résumé périodique.

    Une image illisible (paquet perdu) est jetée et aiortc redemande aussitôt une image clé.
    """

    def __init__(self, interval=60):
        super().__init__()
        self.interval = interval
        self.count = 0
        self.last = time.monotonic()

    def filter(self, record):
        if "failed to decode" not in str(record.msg):
            return True
        self.count += 1
        now = time.monotonic()
        if now - self.last >= self.interval:
            LOG.info("Vidéo : %s images illisibles ignorées depuis %.0f s", self.count, now - self.last)
            self.count = 0
            self.last = now
        return False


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
        # aclose() attend la fin du flux natif, qui peut prendre des minutes quand la salle a disparu.
        try:
            await asyncio.wait_for(stream.aclose(), CLOSE_TIMEOUT)
        except TimeoutError:
            LOG.info("Flux du micro %s fermé sans attendre LiveKit", name)


async def finish(task):
    """Attend la fin d'une tâche, même si l'appelant est annulé entre-temps."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass
    return task


@dataclass(frozen=True)
class VideoInit:
    """Description de la piste H.264 tirée du segment d'initialisation MP4 de go2rtc."""

    track_id: int
    timescale: int
    width: int
    height: int
    length_size: int
    parameter_sets: bytes
    default_duration: int = 0


@dataclass(frozen=True)
class VideoSample:
    """Une image H.264 complète, en Annex B (prête pour un décodeur ou LiveKit)."""

    data: bytes
    key: bool
    time: float
    init: VideoInit


def iter_boxes(data, start=0, end=None):
    """Boîtes MP4 entre start et end : (type, début, début du contenu, fin)."""
    end = len(data) if end is None else end
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8].decode("latin-1")
        header = 8
        if size == 1:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise ValueError(f"Boîte MP4 {kind!r} invalide")
        yield kind, pos, pos + header, pos + size
        pos += size


def find_box(data, path, start=0, end=None):
    """Contenu (début, fin) de la première boîte trouvée au bout du chemin, sinon None."""
    for kind, _, body, box_end in iter_boxes(data, start, end):
        if kind == path[0]:
            if len(path) == 1:
                return body, box_end
            found = find_box(data, path[1:], body, box_end)
            if found:
                return found
    return None


def parse_avcc(avcc):
    """Taille des longueurs de NAL et SPS/PPS (Annex B) d'une boîte avcC."""
    length_size = (avcc[4] & 3) + 1
    sets = []
    pos = 5
    for count_mask in (0x1F, 0xFF):
        count = avcc[pos] & count_mask
        pos += 1
        for _ in range(count):
            size = int.from_bytes(avcc[pos:pos + 2], "big")
            sets.append(START_CODE + avcc[pos + 2:pos + 2 + size])
            pos += 2 + size
    return length_size, b"".join(sets)


def parse_init(data):
    """Lit le segment d'initialisation (ftyp + moov) envoyé par go2rtc en MSE."""
    moov = find_box(data, ("moov",))
    if moov is None:
        raise ValueError("Segment d'initialisation MP4 sans moov")
    durations = {}
    mvex = find_box(data, ("mvex",), *moov)
    for kind, _, body, _ in iter_boxes(data, *mvex) if mvex else ():
        if kind == "trex":
            track_id, _, duration = struct.unpack_from(">III", data, body + 4)
            durations[track_id] = duration
    for kind, _, body, end in iter_boxes(data, *moov):
        if kind != "trak":
            continue
        tkhd = find_box(data, ("tkhd",), body, end)
        mdhd = find_box(data, ("mdia", "mdhd"), body, end)
        stsd = find_box(data, ("mdia", "minf", "stbl", "stsd"), body, end)
        if not (tkhd and mdhd and stsd):
            continue
        track_id = struct.unpack_from(">I", data, tkhd[0] + (20 if data[tkhd[0]] == 1 else 12))[0]
        timescale = struct.unpack_from(">I", data, mdhd[0] + (20 if data[mdhd[0]] == 1 else 12))[0]
        for entry, _, entry_body, entry_end in iter_boxes(data, stsd[0] + 8, stsd[1]):
            if entry not in ("avc1", "avc3"):
                continue
            width, height = struct.unpack_from(">HH", data, entry_body + 24)
            # Les boîtes filles suivent les 78 octets fixes de la VisualSampleEntry.
            avcc = find_box(data, ("avcC",), entry_body + 78, entry_end)
            if avcc is None:
                raise ValueError("Piste H.264 sans avcC")
            length_size, parameter_sets = parse_avcc(data[avcc[0]:avcc[1]])
            return VideoInit(
                track_id, timescale, width, height, length_size, parameter_sets,
                durations.get(track_id, 0),
            )
    raise ValueError("Aucune piste H.264 dans le flux go2rtc")


def to_annexb(payload, length_size):
    """Convertit une image AVCC (NAL précédés de leur longueur) en Annex B.

    Retourne (données, image clé IDR, SPS présent).
    """
    nals = []
    idr = sps = False
    pos = 0
    while pos + length_size <= len(payload):
        size = int.from_bytes(payload[pos:pos + length_size], "big")
        pos += length_size
        nal = payload[pos:pos + size]
        pos += size
        if not nal:
            continue
        kind = nal[0] & 0x1F
        idr |= kind == 5
        sps |= kind == 7
        nals.append(START_CODE + nal)
    return b"".join(nals), idr, sps


def parse_fragment(data, init):
    """Images H.264 d'un fragment MP4 (moof + mdat) envoyé par go2rtc en MSE."""
    samples = []
    for kind, moof_start, body, end in iter_boxes(data):
        if kind != "moof":
            continue
        for traf_kind, _, traf, traf_end in iter_boxes(data, body, end):
            if traf_kind == "traf":
                samples += _parse_traf(data, moof_start, traf, traf_end, init)
    return samples


def _parse_traf(data, moof_start, start, end, init):
    u32 = lambda pos: struct.unpack_from(">I", data, pos)[0]  # noqa: E731
    base = moof_start
    duration, size, track_id, decode_time = init.default_duration, 0, None, 0
    runs = []
    for kind, _, body, _ in iter_boxes(data, start, end):
        flags = int.from_bytes(data[body + 1:body + 4], "big")
        if kind == "tfhd":
            track_id = u32(body + 4)
            pos = body + 8
            if flags & 0x1:
                base = struct.unpack_from(">Q", data, pos)[0]
                pos += 8
            if flags & 0x2:
                pos += 4
            if flags & 0x8:
                duration = u32(pos)
                pos += 4
            if flags & 0x10:
                size = u32(pos)
        elif kind == "tfdt":
            decode_time = struct.unpack_from(">Q" if data[body] == 1 else ">I", data, body + 4)[0]
        elif kind == "trun":
            runs.append((body, flags))
    if track_id != init.track_id:
        return []
    samples = []
    data_pos = base
    for body, flags in runs:
        count = u32(body + 4)
        pos = body + 8
        if flags & 0x1:
            data_pos = base + struct.unpack_from(">i", data, pos)[0]
            pos += 4
        if flags & 0x4:
            pos += 4
        for _ in range(count):
            sample_duration, sample_size, offset = duration, size, 0
            if flags & 0x100:
                sample_duration = u32(pos)
                pos += 4
            if flags & 0x200:
                sample_size = u32(pos)
                pos += 4
            if flags & 0x400:
                pos += 4
            if flags & 0x800:
                offset = struct.unpack_from(">i" if data[body] else ">I", data, pos)[0]
                pos += 4
            payload = data[data_pos:data_pos + sample_size]
            if len(payload) < sample_size:
                raise ValueError("Image H.264 tronquée dans le fragment MP4")
            data_pos += sample_size
            frame, idr, has_sps = to_annexb(payload, init.length_size)
            if idr and not has_sps:
                frame = init.parameter_sets + frame
            samples.append(VideoSample(frame, idr, (decode_time + offset) / init.timescale, init))
            decode_time += sample_duration
    return samples


class FeedSubscription:
    """Images d'un flux vidéo destinées à un appel, en commençant par la dernière image clé."""

    def __init__(self, replay):
        self.queue = asyncio.Queue()
        self.waiting_key = False
        for sample in replay:
            self.queue.put_nowait(sample)

    def push(self, sample):
        if self.queue.qsize() >= SUBSCRIBER_QUEUE:
            # Appel en retard : il reprend à la prochaine image clé plutôt que d'accumuler.
            while not self.queue.empty():
                self.queue.get_nowait()
            self.waiting_key = True
        if self.waiting_key and not sample.key:
            return
        self.waiting_key = False
        self.queue.put_nowait(sample)

    async def get(self):
        return await self.queue.get()

    def behind(self):
        """Des images attendent déjà : celle-ci n'est pas la plus récente."""
        return not self.queue.empty()


class VideoFeed:
    """Vidéo d'un interphone lue en continu chez go2rtc (MSE), prête dès qu'un appel arrive.

    Le flux se reconnecte tout seul ; il garde les images depuis la dernière image clé pour
    qu'un appel affiche une image tout de suite.
    """

    def __init__(self, session, base_url, stream):
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.stream = stream
        self.gop = []
        self.subscriptions = set()
        self.state = "connexion"
        self.error = None
        self.codec = None
        self.last = None
        self.task = None

    def start(self):
        self.task = asyncio.create_task(self._run(), name=f"flux-{self.stream}")
        return self

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.wait({self.task}, timeout=CLOSE_TIMEOUT)

    def matches(self, base_url, stream):
        return self.base_url == base_url.rstrip("/") and self.stream == stream

    def subscribe(self):
        subscription = FeedSubscription(self.gop)
        self.subscriptions.add(subscription)
        return subscription

    def unsubscribe(self, subscription):
        self.subscriptions.discard(subscription)

    def status(self):
        return {
            "go2rtc_url": self.base_url,
            "video_stream": self.stream,
            "etat": self.state,
            "erreur": self.error,
            "codec": self.codec,
            "derniere_image": round(time.monotonic() - self.last, 1) if self.last else None,
        }

    async def _run(self):
        attempt = 0
        while True:
            try:
                await self._read()
                problem = "flux fermé par go2rtc"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                problem = str(exc) or type(exc).__name__
            if self.state == "pret":
                attempt = 0
            delay = FEED_RETRY[min(attempt, len(FEED_RETRY) - 1)]
            attempt += 1
            if self.state != "erreur" or problem != self.error:
                LOG.warning("Flux vidéo %s indisponible (%s) : nouvel essai dans %s s", self.stream, problem, delay)
            self.state, self.error, self.gop = "erreur", problem, []
            await asyncio.sleep(delay)

    async def _read(self):
        init = None
        async with self.session.ws_connect(
            f"{self.base_url}/live/mse/api/ws", params={"src": self.stream}
        ) as ws:
            await ws.send_json({"type": "mse", "value": MSE_CODECS})
            while True:
                try:
                    msg = await asyncio.wait_for(ws.receive(), FEED_STALL)
                except TimeoutError:
                    raise TimeoutError(f"aucune image depuis {FEED_STALL} s") from None
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = msg.json()
                    if data.get("type") == "error":
                        raise RuntimeError(f"go2rtc : {data.get('value')}")
                    if data.get("type") == "mse":
                        self.codec = data.get("value")
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    if find_box(msg.data, ("moov",)):
                        init = parse_init(msg.data)
                    elif init is None:
                        raise ValueError("Fragment vidéo reçu avant l'initialisation")
                    for sample in parse_fragment(msg.data, init):
                        self._add(sample)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    raise ConnectionError(f"flux interrompu : {ws.exception()}")
                else:
                    return

    def _add(self, sample):
        if sample.key:
            self.gop = [sample]
        elif not self.gop:
            return
        elif len(self.gop) < GOP_LIMIT:
            self.gop.append(sample)
        self.last = time.monotonic()
        if self.state != "pret":
            LOG.info("Flux vidéo %s prêt (%sx%s)", self.stream, sample.init.width, sample.init.height)
            self.state, self.error = "pret", None
        for subscription in self.subscriptions:
            subscription.push(sample)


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
        LOG.info("Flux audio %s : connexion %s", stream, pc.connectionState)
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


async def publish_camera_audio(track, room, room_ready, published=None):
    source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
    await room_ready.wait()
    local = rtc.LocalAudioTrack.create_audio_track("sonnette-audio", source)
    publishing = asyncio.ensure_future(room.local_participant.publish_track(
        local, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    ))
    try:
        publication = await asyncio.shield(publishing)
    except asyncio.CancelledError:
        # Interrompue, la publication aboutirait sans que le SDK connaisse la piste (KeyError) :
        # on la laisse finir pour qu'elle soit retirée avec les autres.
        await asyncio.wait({publishing}, timeout=CLOSE_TIMEOUT)
        if published is not None and publishing.done() and not publishing.cancelled() \
                and publishing.exception() is None:
            published.append(publishing.result())
        raise
    if published is not None:
        published.append(publication)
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


async def publish_feed_video(feed, room, room_ready):
    """Publie la vidéo du flux permanent, en commençant par les images depuis la dernière image clé.

    La vidéo est décodée puis réencodée : LiveKit envoie ainsi une image clé à chaque nouvel abonné
    sans attendre celle de la caméra (le H.264 transmis tel quel n'était pas affiché par LiveKit).
    """
    subscription = feed.subscribe()
    try:
        await room_ready.wait()
        await _publish_recoded(subscription, room)
    finally:
        feed.unsubscribe(subscription)


async def _publish_recoded(subscription, room):
    init = decoder = source = None
    errors = 0
    while True:
        sample = await subscription.get()
        if sample.init is not init:
            init = sample.init
            decoder = av.CodecContext.create("h264", "r")
        try:
            frames = decoder.decode(av.Packet(sample.data))
        except av.error.FFmpegError:
            errors += 1
            if errors in (1, 100) or errors % 1000 == 0:
                LOG.info("Vidéo : %s images illisibles ignorées", errors)
            continue
        # Les images en retard (dont celles depuis la dernière image clé) sont seulement décodées.
        if not frames or subscription.behind():
            continue
        frame = frames[-1]
        if source is None:
            width = min(frame.width, 640)
            width -= width % 2
            height = max(2, round(frame.height * width / frame.width / 2) * 2)
            source = rtc.VideoSource(width, height)
            local = rtc.LocalVideoTrack.create_video_track("sonnette-video", source)
            await room.local_participant.publish_track(
                local, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA, simulcast=False)
            )
            LOG.info("Vidéo de la sonnette publiée dans LiveKit (%sx%s)", width, height)
        pixels = frame.reformat(width=width, height=height, format="yuv420p").to_ndarray()
        source.capture_frame(rtc.VideoFrame(width, height, rtc.VideoBufferType.I420, pixels.tobytes()))


async def run_bridge(session, *, livekit_url, token, frigate_url, video_stream,
                     audio_stream, talk_stream, probe=False, feed=None):
    tasks = set()
    connections = []
    opening = []
    room = None
    connecting = None
    own_feed = None
    mixer = MixerTrack()
    received = set()
    ready = asyncio.Event()
    room_ready = asyncio.Event()
    participant_tasks = {}
    critical_tasks = set()

    def supervise(coro, critical=False):
        task = asyncio.create_task(coro)
        tasks.add(task)
        if critical:
            critical_tasks.add(task)
        return task

    def received_kind(kind):
        received.add(kind)
        LOG.info("Première trame %s reçue", kind)
        if received == {"audio", "video"}:
            ready.set()

    async def probe_track(track):
        await track.recv()
        received_kind(track.kind)

    async def probe_video(subscription):
        try:
            await subscription.get()
        finally:
            feed.unsubscribe(subscription)
        received_kind("video")

    def on_camera_track(track):
        if probe:
            supervise(probe_track(track))
        elif track.kind == "audio":
            supervise(publish_camera_audio(track, room, room_ready), critical=True)

    async def open_connection(stream, **options):
        pc, ws, reader = await connect_go2rtc(session, frigate_url, stream, **options)
        connections.append((pc, ws, reader))
        tasks.add(reader)

    try:
        if feed is None:
            feed = own_feed = VideoFeed(session, frigate_url, video_stream).start()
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

            # LiveKit arrête tout le processus si une connexion est abandonnée en cours de route :
            # un appel annulé laisse la connexion aboutir, puis se déconnecte.
            connecting = asyncio.create_task(
                room.connect(livekit_url, token, rtc.RoomOptions(connect_timeout=CONNECT_TIMEOUT))
            )
            # La vidéo, le son et la parole se préparent pendant la connexion à LiveKit.
            supervise(publish_feed_video(feed, room, room_ready), critical=True)
            opening.append(asyncio.create_task(open_connection(talk_stream, outgoing=mixer)))
        else:
            supervise(probe_video(feed.subscribe()))
        opening.append(asyncio.create_task(
            open_connection(audio_stream, on_track=on_camera_track, kinds=("audio",))
        ))

        if probe:
            waiter = supervise(asyncio.wait_for(ready.wait(), timeout=20))
            await asyncio.gather(*opening)
        else:
            await asyncio.shield(connecting)
            room_ready.set()
            LOG.info("Connecté à la salle LiveKit : %s", room.name)
            await asyncio.gather(*opening)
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
        for task in opening:
            task.cancel()
        if opening:
            # Une connexion qui aboutit malgré tout rejoint la liste à fermer ci-dessous.
            await asyncio.wait(opening, timeout=CLOSE_TIMEOUT)
        for task in tasks:
            task.cancel()
        for pc, ws, _ in connections:
            await ws.close()
            await pc.close()
        if tasks:
            await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT)
        if own_feed:
            await own_feed.close()
        if connecting:
            await finish(connecting)
        if room:
            try:
                await asyncio.wait_for(room.disconnect(), CLOSE_TIMEOUT)
            except TimeoutError:
                LOG.warning("Déconnexion LiveKit trop longue : abandonnée")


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


def token_expiry(token):
    """Expiration (horloge Unix) d'un jeton LiveKit, lue sans vérifier la signature."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def subscribe_microphones(room, subscribed):
    """Abonne (ou désabonne) le pont aux micros publiés dans la salle."""
    for participant in room.remote_participants.values():
        for publication in participant.track_publications.values():
            if publication.kind == rtc.TrackKind.KIND_AUDIO:
                publication.set_subscribed(subscribed)


def exit_now():
    """Arrêt immédiat et propre : une connexion LiveKit en cours ne peut pas être abandonnée."""
    LOG.info("Service pont arrêté")
    for handler in logging.getLogger().handlers:
        handler.flush()
    os._exit(0)


class CallAudio:
    """Flux audio d'un appel dans la salle permanente : son de la sonnette et canal de parole.

    Ils ne sont ouverts que pendant l'appel : en dehors, le canal de parole reste libre pour la sonnette.
    """

    def __init__(self, session, room, call):
        self.session = session
        self.room = room
        self.call = call
        self.mixer = MixerTrack()
        self.receivers = {}

    def add_microphone(self, track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO and publication.sid not in self.receivers:
            LOG.info("Micro reçu : %s", participant.identity)
            self.receivers[publication.sid] = asyncio.create_task(
                receive_participant(track, publication.sid, self.mixer, participant.identity)
            )

    def remove_microphone(self, publication):
        task = self.receivers.pop(publication.sid, None)
        if task:
            task.cancel()

    async def run(self):
        call = self.call
        tasks = set()
        connections = []
        published = []
        ready = asyncio.Event()
        ready.set()

        async def open_connection(stream, **options):
            pc, ws, reader = await connect_go2rtc(self.session, call["go2rtc_url"], stream, **options)
            connections.append((pc, ws, reader))
            tasks.add(reader)

        def on_camera_track(track):
            if track.kind == "audio":
                tasks.add(asyncio.create_task(publish_camera_audio(track, self.room, ready, published)))

        opening = [
            asyncio.create_task(open_connection(call["talk_stream"], outgoing=self.mixer)),
            asyncio.create_task(
                open_connection(call["audio_stream"], on_track=on_camera_track, kinds=("audio",))
            ),
        ]
        try:
            subscribe_microphones(self.room, True)
            await asyncio.gather(*opening)
            LOG.info("Appel %s : flux audio ouverts (sonnette et canal de parole)", call["appel"])
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                await task
            raise ConnectionError("un flux audio s'est arrêté")
        finally:
            for task in opening:
                task.cancel()
            # Une connexion qui aboutit malgré tout rejoint la liste à fermer ci-dessous.
            await asyncio.wait(opening, timeout=CLOSE_TIMEOUT)
            for task in [*tasks, *self.receivers.values()]:
                task.cancel()
            for pc, ws, _ in connections:
                await ws.close()
                await pc.close()
            pending = {*tasks, *self.receivers.values()}
            if pending:
                await asyncio.wait(pending, timeout=CLOSE_TIMEOUT)
            if self.room.isconnected():
                subscribe_microphones(self.room, False)
                for publication in published:
                    try:
                        await asyncio.wait_for(
                            self.room.local_participant.unpublish_track(publication.sid), CLOSE_TIMEOUT
                        )
                    except Exception as exc:  # La salle a pu se fermer entre-temps.
                        LOG.info("Audio de la sonnette non retiré de LiveKit : %s", exc)


class IntercomRoom:
    """Salle LiveKit permanente d'un interphone : le pont y reste et y publie la vidéo en continu.

    La connexion se rétablit toute seule (avec le jeton le plus récent, envoyé par HA ou rafraîchi
    par LiveKit). Les flux audio ne s'ouvrent que pendant un appel.
    """

    def __init__(self, session, intercom, feed, livekit_url, name, token):
        self.session = session
        self.intercom = intercom
        self.feed = feed
        self.livekit_url = livekit_url
        self.name = name
        self.token = token
        self.state = "connexion"
        self.error = None
        self.room = None
        self.connecting = None
        self.call = None
        self.call_task = None
        self.call_audio = None
        self.call_timer = None
        self.stopping = False
        self.wake = asyncio.Event()
        self.restart = asyncio.Event()
        self.task = None

    def start(self):
        self.task = asyncio.create_task(self._run(), name=f"salle-{self.name}")
        return self

    async def close(self, timeout=CLOSE_TIMEOUT):
        self.call = None
        if self.call_timer:
            self.call_timer.cancel()
        if self.task:
            self.task.cancel()
            await asyncio.wait({self.task}, timeout=timeout)

    @property
    def busy(self):
        """Une connexion à LiveKit est en cours : elle ne peut pas être abandonnée."""
        return self.connecting is not None and not self.connecting.done()

    def matches(self, livekit_url, name):
        return (self.livekit_url, self.name) == (livekit_url, name)

    def set_token(self, token):
        self.token = token
        self.wake.set()

    def reconnect(self):
        """Quitte la salle puis la rejoint (HA ne voit pas le pont dans la salle)."""
        self.restart.set()
        self.wake.set()

    def best_token(self):
        tokens = [self.token]
        refreshed = getattr(self.room, "_token", None)
        if refreshed:
            tokens.append(refreshed)
        return max(tokens, key=lambda token: token_expiry(token) or 0)

    def token_left(self):
        expiry = token_expiry(self.best_token())
        return None if expiry is None else expiry - time.time()

    def status(self):
        left = self.token_left()
        return {
            "nom": self.name,
            "etat": self.state,
            "erreur": self.error,
            "jeton_restant": None if left is None else max(0, round(left)),
        }

    @property
    def call_id(self):
        return self.call["appel"] if self.call else None

    def start_call(self, call):
        """Ouvre les flux audio de l'appel, dès que la salle est connectée."""
        previous = self.call_task
        if previous:
            previous.cancel()
        if self.call_timer:
            self.call_timer.cancel()
        self.call = call
        self.call_timer = asyncio.get_running_loop().call_later(MAX_CALL, self._expire, call)
        if self.room and self.state == "connecte":
            self._run_call(self.room, previous)

    async def stop_call(self):
        """Ferme les flux audio de l'appel ; le pont reste dans la salle."""
        had_call = self.call is not None
        self.call = None
        if self.call_timer:
            self.call_timer.cancel()
            self.call_timer = None
        task = self.call_task
        if task:
            task.cancel()
            # HA abandonne au bout de 10 s : la fin de la fermeture continue en arrière-plan.
            await asyncio.wait({task}, timeout=STOP_WAIT)
        return had_call

    def _expire(self, call):
        if self.call is call:
            LOG.warning("Appel %s : durée maximale atteinte, flux audio fermés", call["appel"])
            asyncio.create_task(self.stop_call())

    def _run_call(self, room, previous=None):
        self.call_task = asyncio.create_task(self._call_loop(room, self.call, previous))

    async def _call_loop(self, room, call, previous):
        if previous:
            # Le canal de parole n'accepte qu'une connexion : l'ancienne se ferme d'abord.
            await asyncio.wait({previous}, timeout=STOP_WAIT)
        attempt = 0
        try:
            while self.call is call:
                self.call_audio = CallAudio(self.session, room, call)
                try:
                    await self.call_audio.run()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    delay = ROOM_RETRY[min(attempt, len(ROOM_RETRY) - 1)]
                    attempt += 1
                    LOG.warning(
                        "Appel %s : flux audio interrompus (%s) : nouvel essai dans %s s",
                        call["appel"], str(exc) or type(exc).__name__, delay,
                    )
                    await asyncio.sleep(delay)
                finally:
                    self.call_audio = None
        finally:
            if self.stopping:
                after = "arrêt du service"
            elif self.call is call:
                after = "reprise dès le retour de la salle"
            else:
                after = "pont toujours dans la salle"
            LOG.info("Appel %s : flux audio fermés (%s)", call["appel"], after)

    def _set(self, state, error=None):
        self.state, self.error = state, error

    async def _run(self):
        attempt = 0
        while True:
            left = self.token_left()
            if left is None or left <= 0:
                problem = "jeton LiveKit expiré : en attente de Home Assistant"
                if self.error != problem:
                    LOG.warning("Salle %s : %s", self.name, problem)
                self._set("erreur", problem)
                self.wake.clear()
                await self.wake.wait()
                continue
            self.wake.clear()
            connected = False
            try:
                connected = await self._session()
                problem = "salle LiveKit quittée"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                problem = str(exc) or type(exc).__name__
            if self.restart.is_set():
                self.restart.clear()
                LOG.info("Salle %s : le pont la quitte pour la rejoindre", self.name)
                continue
            if connected:
                attempt = 0
            delay = ROOM_RETRY[min(attempt, len(ROOM_RETRY) - 1)]
            attempt += 1
            if self.state != "erreur" or problem != self.error:
                LOG.warning("Salle %s indisponible (%s) : nouvel essai dans %s s", self.name, problem, delay)
            self._set("erreur", problem)
            # Un nouveau jeton envoyé par HA relance l'essai sans attendre.
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                pass

    async def _session(self):
        """Une connexion à la salle, jusqu'à sa perte. Retourne True si elle a abouti."""
        room = rtc.Room()
        lost = asyncio.Event()
        reasons = []

        @room.on("disconnected")
        def disconnected(reason):
            try:
                reasons.append(rtc.DisconnectReason.Name(reason))
            except (TypeError, ValueError):
                reasons.append(str(reason))
            lost.set()

        @room.on("reconnecting")
        def reconnecting():
            LOG.warning("Salle %s : liaison LiveKit perdue, reconnexion en cours", self.name)
            self._set("connexion", "reconnexion à LiveKit")

        @room.on("reconnected")
        def reconnected():
            LOG.info("Salle %s : liaison LiveKit rétablie", self.name)
            self._set("connecte")

        @room.on("track_published")
        def published(publication, participant):
            if self.call_audio and publication.kind == rtc.TrackKind.KIND_AUDIO:
                publication.set_subscribed(True)

        @room.on("track_subscribed")
        def subscribed(track, publication, participant):
            if self.call_audio:
                self.call_audio.add_microphone(track, publication, participant)

        @room.on("track_unsubscribed")
        def unsubscribed(track, publication, participant):
            if self.call_audio:
                self.call_audio.remove_microphone(publication)

        self._set("connexion")
        self.room = room
        video = None
        # LiveKit arrête tout le processus si une connexion est abandonnée en cours de route.
        self.connecting = asyncio.create_task(room.connect(
            self.livekit_url,
            self.best_token(),
            rtc.RoomOptions(auto_subscribe=False, dynacast=True, connect_timeout=CONNECT_TIMEOUT),
        ))
        try:
            await asyncio.shield(self.connecting)
            self._set("connecte")
            LOG.info("Interphone %s : pont connecté à la salle %s, vidéo publiée en continu", self.intercom, self.name)
            video = asyncio.create_task(self._publish_video(room))
            if self.call:
                self._run_call(room)
            waiters = {video, asyncio.create_task(lost.wait()), asyncio.create_task(self.restart.wait())}
            try:
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters - {video}:
                    waiter.cancel()
            if video in done:
                await video
                raise RuntimeError("publication vidéo arrêtée")
            if lost.is_set():
                raise ConnectionError(f"déconnecté de LiveKit ({', '.join(reasons)})")
            return True
        finally:
            tasks = {task for task in (video, self.call_task) if task and not task.done()}
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT)
            if self.connecting:
                await finish(self.connecting)
            try:
                await asyncio.wait_for(room.disconnect(), CLOSE_TIMEOUT)
            except TimeoutError:
                LOG.warning("Déconnexion LiveKit trop longue : abandonnée")
            except Exception as exc:
                LOG.info("Déconnexion LiveKit : %s", exc)
            if self.room is room:
                self.room = None
            if self.state == "connecte":
                self._set("connexion")

    async def _publish_video(self, room):
        subscription = self.feed.subscribe()
        try:
            await _publish_recoded(subscription, room)
        finally:
            self.feed.unsubscribe(subscription)


INTERCOM_FIELDS = ("go2rtc_url", "video_stream", "livekit_url", "room", "token")
CALL_FIELDS = ("appel", "audio_stream", "talk_stream")


def create_app(secret, session, room_factory=IntercomRoom, feed_factory=VideoFeed, exit=exit_now):
    """Service HTTP piloté par l'intégration Home Assistant.

    Chaque interphone a un flux vidéo toujours ouvert et une salle LiveKit permanente ; un appel
    n'ouvre que les flux audio.
    """
    intercoms = {}
    stopping = False

    def required(data, fields):
        if not all(isinstance(data.get(name), str) and data[name] for name in fields):
            raise web.HTTPBadRequest(text=f"Champs obligatoires : {', '.join(fields)}")

    async def read_json(request):
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON invalide")
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="Objet JSON attendu")
        return data

    def status(intercom):
        entry = intercoms[intercom]
        return {**entry["feed"].status(), "salle": entry["room"].status(), "appel": entry["room"].call_id}

    async def close_intercom(intercom):
        entry = intercoms.pop(intercom)
        await asyncio.gather(entry["room"].close(), entry["feed"].close())

    async def configure(request):
        intercom = request.match_info["intercom"]
        data = await read_json(request)
        required(data, INTERCOM_FIELDS)
        entry = intercoms.get(intercom)
        if (
            entry
            and entry["feed"].matches(data["go2rtc_url"], data["video_stream"])
            and entry["room"].matches(data["livekit_url"], data["room"])
        ):
            entry["room"].set_token(data["token"])
            if data.get("reconnecter") is True:
                entry["room"].reconnect()
            return web.json_response(status(intercom))
        if entry:
            await close_intercom(intercom)
        feed = feed_factory(session, data["go2rtc_url"], data["video_stream"]).start()
        room = room_factory(session, intercom, feed, data["livekit_url"], data["room"], data["token"]).start()
        intercoms[intercom] = {"feed": feed, "room": room}
        LOG.info("Interphone %s : flux vidéo %s maintenu ouvert", intercom, data["video_stream"])
        LOG.info("Interphone %s : le pont rejoint la salle permanente %s", intercom, data["room"])
        return web.json_response(status(intercom), status=201)

    async def remove(request):
        intercom = request.match_info["intercom"]
        if intercom not in intercoms:
            raise web.HTTPNotFound()
        await close_intercom(intercom)
        LOG.info("Interphone %s : salle quittée et flux vidéo fermé", intercom)
        return web.Response(status=204)

    async def start_call(request):
        intercom = request.match_info["intercom"]
        data = await read_json(request)
        required(data, CALL_FIELDS)
        entry = intercoms.get(intercom)
        if entry is None:
            raise web.HTTPConflict(text="Interphone non configuré")
        room = entry["room"]
        if room.call_id == data["appel"]:
            return web.json_response({"appel": data["appel"], "status": "deja_actif"})
        speaker = (entry["feed"].base_url, data["talk_stream"])
        for other, other_entry in list(intercoms.items()):
            other_room = other_entry["room"]
            if other != intercom and other_room.call and (
                other_room.call["go2rtc_url"], other_room.call["talk_stream"]
            ) == speaker:
                LOG.info("Canal de parole déjà utilisé par %s : ancien appel arrêté", other_room.call_id)
                await other_room.stop_call()
        room.start_call({
            "appel": data["appel"],
            "go2rtc_url": entry["feed"].base_url,
            "audio_stream": data["audio_stream"],
            "talk_stream": data["talk_stream"],
        })
        LOG.info("Appel %s : ouverture des flux audio dans la salle %s", data["appel"], room.name)
        return web.json_response({"appel": data["appel"], "status": "demarre"}, status=201)

    async def stop_call(request):
        entry = intercoms.get(request.match_info["intercom"])
        if not entry or not await entry["room"].stop_call():
            raise web.HTTPNotFound()
        return web.Response(status=204)

    @web.middleware
    async def require_secret(request, handler):
        expected = f"Bearer {secret}"
        if not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
            raise web.HTTPUnauthorized()
        return await handler(request)

    async def health(request):
        return web.json_response({
            "appels": sorted(intercom for intercom, entry in intercoms.items() if entry["room"].call),
            "interphones": {intercom: status(intercom) for intercom in intercoms},
        })

    async def shutdown(app):
        nonlocal stopping
        stopping = True
        rooms = [entry["room"] for entry in intercoms.values()]
        if any(room.busy for room in rooms):
            # Attendre la fin de la connexion prendrait jusqu'à CONNECT_TIMEOUT secondes.
            exit()
        for room in rooms:
            room.stopping = True
        await asyncio.gather(*(close_intercom(intercom) for intercom in list(intercoms)))

    app = web.Application(middlewares=[require_secret])
    app.router.add_put("/interphones/{intercom}", configure)
    app.router.add_delete("/interphones/{intercom}", remove)
    app.router.add_put("/interphones/{intercom}/appel", start_call)
    app.router.add_delete("/interphones/{intercom}/appel", stop_call)
    app.router.add_get("/sante", health)
    app.on_shutdown.append(shutdown)
    return app


async def watch_loop(interval=1.0, threshold=2.0):
    """Signale les moments où la boucle du pont reste bloquée : appels et flux sont alors figés."""
    loop = asyncio.get_running_loop()
    while True:
        start = loop.time()
        await asyncio.sleep(interval)
        late = loop.time() - start - interval
        if late >= threshold:
            LOG.warning("Pont figé pendant %.0f s : appels et flux suspendus", late)


def log_unhandled_exception(loop, context):
    """Journalise toute exception non récupérée dans une tâche de fond (watchdog, flux, ...).

    Sans ce handler, asyncio ne la signale (via "Task exception was never retrieved")
    qu'au passage du ramasse-miettes, parfois bien plus tard, voire jamais si la tâche
    reste référencée : le pont semble alors s'être arrêté sans aucune trace.
    """
    exc = context.get("exception")
    LOG.error("Exception non gérée dans une tâche de fond : %s", context.get("message"), exc_info=exc)


def disable_quick_edit():
    """Sous Windows, un clic dans la console met en pause le programme qui y écrit : on l'empêche."""
    if os.name != "nt":
        return
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.GetStdHandle(-10)
    mode = ctypes.c_uint32()
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        quick_edit, extended_flags = 0x40, 0x80
        kernel32.SetConsoleMode(handle, (mode.value & ~quick_edit) | extended_flags)


def force_exit_after(delay, exit=os._exit):
    """Termine le processus si l'arrêt reste bloqué (fermeture LiveKit ou WebRTC figée)."""
    def stop():
        time.sleep(delay)
        LOG.warning("Arrêt bloqué depuis %s s : fermeture forcée", delay)
        for handler in logging.getLogger().handlers:
            handler.flush()
        exit(1)

    thread = threading.Thread(target=stop, name="arret-force", daemon=True)
    thread.start()
    return thread


async def serve(args):
    secret = os.environ.get("TOCTOC_PONT_SECRET") or getpass(
        "Secret partagé avec Home Assistant (saisie masquée) : "
    ).strip()
    if not secret:
        raise ValueError("Le secret partagé est obligatoire")
    disable_quick_edit()
    asyncio.get_running_loop().set_exception_handler(log_unhandled_exception)
    watchdog = asyncio.create_task(watch_loop())
    async with aiohttp.ClientSession() as session:
        runner = web.AppRunner(create_app(secret, session))
        await runner.setup()
        await web.TCPSite(runner, args.host, args.port).start()
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if os.name != "nt" and task is not None:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        LOG.info("Service pont à l'écoute sur %s:%s : Ctrl+C pour arrêter", args.host, args.port)
        try:
            await asyncio.Event().wait()
        finally:
            if os.name != "nt":
                loop.remove_signal_handler(signal.SIGTERM)
            LOG.info("Arrêt du service pont en cours (au plus %s s)", SHUTDOWN_GRACE)
            force_exit_after(SHUTDOWN_WAIT)
            watchdog.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(runner.cleanup()), SHUTDOWN_GRACE)
            except TimeoutError:
                LOG.info("Fermeture LiveKit non terminée : arrêt sans l'attendre")
                exit_now()


def main():
    parser = argparse.ArgumentParser(description="Prototype de pont Frigate vers LiveKit")
    parser.add_argument("--frigate-url", default="http://192.168.1.202:5000")
    parser.add_argument("--video-stream", default="sonnette_sub")
    parser.add_argument("--audio-stream", default="sonnette")
    parser.add_argument("--talk-stream", default="sonnette_brut")
    parser.add_argument("--livekit-url", default="wss://livekit.okyto.fr")
    parser.add_argument("--probe", action="store_true", help="tester uniquement la réception audio et vidéo")
    parser.add_argument("--serve", "--dev", dest="serve", action="store_true", help="attendre les appels envoyés par Home Assistant")
    parser.add_argument("--host", default="0.0.0.0", help="adresse d'écoute du mode --serve")
    parser.add_argument("--port", type=int, default=8790, help="port d'écoute du mode --serve")
    parser.add_argument("--logs-webrtc", action="store_true", help="afficher les messages internes de libwebrtc et chaque erreur de décodage vidéo")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("aioice").setLevel(logging.WARNING)
    logging.getLogger("livekit").setLevel(logging.WARNING)
    if not args.logs_webrtc:
        logging.getLogger("livekit").addFilter(HideLibwebrtc())
        logging.getLogger("aiortc.rtcrtpreceiver").addFilter(SummarizeDecodeErrors())
    try:
        asyncio.run(serve(args) if args.serve else run(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        LOG.info("Arrêt du service pont demandé")
    except TimeoutError:
        LOG.error("Délai dépassé en attendant la connexion ou les trames audio/vidéo")
        raise SystemExit(1)
    except Exception:
        LOG.exception("Arrêt du pont suite à une erreur non gérée")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
