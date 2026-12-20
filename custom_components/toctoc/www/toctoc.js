// TocToc: call window on every HA page, Interphone card and Interphone panel.
// Loaded by the integration on every page (extra module) and by the panel.

const STATIC_URL = new URL(".", import.meta.url).href;
const PANEL_PATH = "/toctoc";
const ANSWER_QUERY = "repondre";
const RING_KEY = "toctoc.sonnerie";
const SPEAKER_KEY = "toctoc.hautparleur";
const DISMISSED_KEY = "toctoc.ignores";
const PRESS_GRACE_MS = 1000;
// Wait for the bridge's video before falling back to the camera entity.
const BRIDGE_VIDEO_WAIT_MS = 5000;
// The doorbell rooms stay joined while the page is visible, and a little after it is hidden.
const HIDDEN_CLOSE_MS = 30000;
const RETRY_DELAYS_MS = [1000, 2000, 5000, 10000, 30000];

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const getHass = () => document.querySelector("home-assistant")?.hass;
const hhmm = (iso) =>
  iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";

// Matches the Python side's DEFAULT_SELFVIEW_RATIO; used when an intercom's info has no
// selfview_ratio yet (older backend).
const DEFAULT_SELFVIEW_RATIO = 0.25;

// Shape of the self-view rectangle before a real frame has arrived: the camera's own aspect
// ratio from the last frame we actually saw (it rarely changes on the same device), falling
// back to a plain guess the very first time. Refined every time a fresh frame arrives.
const SELFVIEW_ASPECT_KEY = "toctoc.selfview-aspect";
const DEFAULT_SELFVIEW_ASPECT = "4 / 3";
const getStoredSelfviewAspect = () => localStorage.getItem(SELFVIEW_ASPECT_KEY) || DEFAULT_SELFVIEW_ASPECT;

// On phones, the front camera's raw aspect ratio is a poor fit for a small self-view box: too
// elongated and not framed on the face. Desktop webcams are fine as-is (not touched). Detected
// via pointer:coarse (same condition as the matching CSS media query below) rather than a
// screen-size check, so e.g. a tablet with a mouse keeps the native behavior.
const isMobileDevice = () =>
  window.matchMedia?.("(pointer: coarse)").matches || /Mobi|Android/i.test(navigator.userAgent);
const SELFVIEW_MOBILE_ASPECT = "4 / 5";
// Requesting this aspect ratio straight from getUserMedia (rather than only cropping on
// display) means the phone also *captures and sends* a near-square frame, not a wide one later
// cropped — less bandwidth, no separate "what we show" vs "what we send" logic needed.
const mobileVideoCaptureOptions = () => (isMobileDevice() ? { aspectRatio: 4 / 5 } : undefined);

// The bundled livekit-client has no setCameraEnabled wrapper (only setMicrophoneEnabled is
// present); setTrackEnabled is the lower-level method it normally wraps, and works the same way.
const setCameraEnabled = (room, enabled) =>
  room.localParticipant.setTrackEnabled(
    window.LivekitClient.Track.Source.Camera,
    enabled,
    enabled ? mobileVideoCaptureOptions() : undefined,
  );

async function waitHass() {
  for (;;) {
    const hass = getHass();
    if (hass?.connection && hass.user) return hass;
    await sleep(250);
  }
}

let livekitPromise;
function loadLiveKit() {
  if (window.LivekitClient) return Promise.resolve(window.LivekitClient);
  livekitPromise ??= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = `${STATIC_URL}livekit-client.umd.js`;
    script.onload = () => resolve(window.LivekitClient);
    script.onerror = () => {
      livekitPromise = undefined;
      reject(new Error("bibliothèque LiveKit introuvable"));
    };
    document.head.append(script);
  });
  return livekitPromise;
}

// Ring tones are synthesised: no audio file, and they work once the page had a user gesture.
class Sounds {
  constructor() {
    this.ctx = null;
    this.mode = null;
    this.timer = null;
    this.tones = new Set();
    const unlock = () => this._context();
    for (const name of ["pointerdown", "keydown", "touchstart"]) {
      window.addEventListener(name, unlock, { capture: true, passive: true });
    }
  }

  _context() {
    try {
      this.ctx ??= new AudioContext();
      if (this.ctx.state === "suspended") this.ctx.resume();
    } catch (err) {
      this.ctx = null;
    }
    return this.ctx;
  }

  _tone(freq, start, duration, volume) {
    const osc = this.ctx.createOscillator();
    const gain = this.ctx.createGain();
    osc.frequency.value = freq;
    gain.gain.setValueAtTime(0, start);
    gain.gain.linearRampToValueAtTime(volume, start + 0.02);
    gain.gain.setValueAtTime(volume, start + duration - 0.03);
    gain.gain.linearRampToValueAtTime(0, start + duration);
    osc.connect(gain).connect(this.ctx.destination);
    osc.start(start);
    osc.stop(start + duration);
    this.tones.add(osc);
    osc.onended = () => this.tones.delete(osc);
  }

  _play() {
    const ctx = this._context();
    if (!ctx || ctx.state !== "running") return;
    const t = ctx.currentTime;
    if (this.mode === "ring") {
      for (let i = 0; i < 3; i++) {
        this._tone(880, t + i * 0.5, 0.22, 0.3);
        this._tone(660, t + i * 0.5 + 0.24, 0.22, 0.3);
      }
    } else {
      this._tone(660, t, 0.15, 0.08);
    }
  }

  // "ring" while ringing, "beep" while others are in the call, null for silence.
  set(mode) {
    if (mode === this.mode) return;
    this.mode = mode;
    clearInterval(this.timer);
    this.timer = null;
    // Cut the tones already scheduled so the ring stops at once.
    for (const osc of this.tones) {
      try {
        osc.stop();
      } catch (err) {
        // Not started yet in some browsers: disconnecting silences it.
      }
      osc.disconnect();
    }
    this.tones.clear();
    if (mode) {
      this._play();
      this.timer = setInterval(() => this._play(), mode === "ring" ? 3000 : 6000);
    }
  }
}

class TocToc extends EventTarget {
  constructor() {
    super();
    this.intercoms = new Map();
    this.session = null;
    this.summary = null;
    this.pendingAnswer = null;
    this.shown = new Set();
    this.lastPress = new Map();
    this.previews = new Map();
    this.views = new Set();
    this._previewsQueued = false;
    this._visible = document.visibilityState === "visible";
    this._hiddenTimer = null;
    this.sounds = new Sounds();
    this.dismissed = JSON.parse(sessionStorage.getItem(DISMISSED_KEY) || "[]");
    this.audioBox = document.createElement("div");
    this.audioBox.hidden = true;
    this.window = document.createElement("toctoc-window");
    // A camera that drops mid-stream (unplugged, OS permission revoked…) is retried here once
    // the device list changes back, instead of needing the user to toggle the button again.
    navigator.mediaDevices?.addEventListener?.("devicechange", () => this._recoverCameras());
    this._start();
  }

  get ringHere() {
    return localStorage.getItem(RING_KEY) !== "non";
  }

  set ringHere(value) {
    localStorage.setItem(RING_KEY, value ? "oui" : "non");
    this._update();
  }

  get speakerFirst() {
    return localStorage.getItem(SPEAKER_KEY) !== "non";
  }

  set speakerFirst(value) {
    localStorage.setItem(SPEAKER_KEY, value ? "oui" : "non");
    this._update();
  }

  async _start() {
    const hass = await waitHass();
    this.userId = hass.user?.id;
    document.body.append(this.audioBox, this.window);
    window.addEventListener("location-changed", () => this._onLocation());
    window.addEventListener("popstate", () => this._onLocation());
    document.addEventListener("visibilitychange", () => this._onVisibility());
    this._onLocation();
    try {
      await hass.connection.subscribeMessage((msg) => this._onIntercoms(msg.intercoms), {
        type: "toctoc/subscribe",
      });
      // Loaded ahead, so a call's video does not wait for the library.
      (window.requestIdleCallback ?? setTimeout)(() => loadLiveKit().catch(() => {}));
    } catch (err) {
      console.info("TocToc : intégration non chargée", err);
    }
  }

  _onLocation() {
    const params = new URLSearchParams(location.search);
    const id = params.get(ANSWER_QUERY);
    if (id) {
      this.pendingAnswer = id;
      params.delete(ANSWER_QUERY);
      const query = params.toString();
      history.replaceState(history.state, "", location.pathname + (query ? `?${query}` : ""));
      this._answerPending();
    }
    this._update();
  }

  _onVisibility() {
    clearTimeout(this._hiddenTimer);
    if (document.visibilityState === "visible") {
      this._visible = true;
      this.schedulePreviews();
    } else {
      this._hiddenTimer = setTimeout(() => {
        this._visible = false;
        this.schedulePreviews();
      }, HIDDEN_CLOSE_MS);
    }
  }

  _answerPending() {
    const id = this.pendingAnswer;
    const info = id && this.intercoms.get(id);
    if (!info) return;
    this.pendingAnswer = null;
    if (info.state === "idle") {
      this.summary = { id, text: "L'appel est déjà terminé." };
    } else {
      this.join(id);
    }
  }

  _onIntercoms(list) {
    const previous = this.intercoms;
    this.intercoms = new Map(list.map((info) => [info.id, info]));
    for (const info of list) {
      const before = previous.get(info.id);
      if (before && info.call_id && info.call_id === before.call_id && info.presses > before.presses) {
        this.lastPress.set(info.id, Date.now());
      }
      if (info.state !== "idle" && this.summary?.id === info.id) this.summary = null;
      if (
        before?.state !== "idle" &&
        before &&
        info.state === "idle" &&
        this.shown.has(info.id) &&
        info.last_call?.resultat === "manque"
      ) {
        this.summary = { id: info.id, text: `Appel manqué à ${hhmm(info.last_call.debut)}` };
      }
    }
    const session = this.session;
    if (session) {
      const info = this.intercoms.get(session.id);
      if (!info || info.state === "idle" || info.call_id !== session.callId) {
        this.leave(false);
      }
    }
    this._answerPending();
    this._update();
  }

  // A refusal only covers the presses seen so far: a new press rings again.
  _dismissKey(info, presses = info.presses ?? 1) {
    return `${info.call_id}#${presses}`;
  }

  isDismissed(info) {
    if (info.state === "ringing" && this.userId && (info.declined ?? []).includes(this.userId)) {
      return true;
    }
    return !!info.call_id && this.dismissed.includes(this._dismissKey(info));
  }

  // Intercoms this device rings for, in configuration order.
  alerting() {
    if (!this.ringHere) return [];
    return [...this.intercoms.values()].filter(
      (info) =>
        info.state !== "idle" &&
        !this.isDismissed(info) &&
        this.session?.id !== info.id &&
        // ring_users is null when the intercom notifies everyone; otherwise only those chosen.
        (!info.ring_users || !this.userId || info.ring_users.includes(this.userId))
    );
  }

  dismiss(id) {
    const info = this.intercoms.get(id);
    if (info?.call_id) {
      // A press that came just before the click was probably not seen: keep ringing for it.
      const recent = Date.now() - (this.lastPress.get(id) ?? 0) < PRESS_GRACE_MS;
      const presses = (info.presses ?? 1) - (recent ? 1 : 0);
      const key = this._dismissKey(info, presses);
      this.dismissed = [...this.dismissed.filter((k) => k !== key), key].slice(-20);
      sessionStorage.setItem(DISMISSED_KEY, JSON.stringify(this.dismissed));
      // Refusing a ringing call is for the person: their phones and other windows stop too.
      if (info.state === "ringing") this._decline(id, presses);
    }
    if (this.summary?.id === id) this.summary = null;
    this.shown.delete(id);
    this._update();
  }

  closeSummary() {
    this.summary = null;
    this._update();
  }

  async _decline(id, presses) {
    try {
      const hass = await waitHass();
      await hass.connection.sendMessagePromise({
        type: "toctoc/decline",
        intercom_id: id,
        presses,
      });
    } catch (err) {
      console.warn("TocToc : refus non transmis", err);
    }
  }

  async join(id) {
    if (this.session?.id === id) return;
    if (this.session) await this.leave(false);
    const info = this.intercoms.get(id);
    if (!info || info.state === "idle") return;
    const session = {
      id,
      callId: info.call_id,
      status: "connexion",
      error: null,
      micOn: false,
      micError: null,
      speakerOn: this.speakerFirst,
      camOn: false,
      // Set once the user asks to show the camera, kept true across a dropped/retried device
      // (see camLost) and cleared only by the user turning it back off.
      camWanted: false,
      // The camera was on and disappeared on its own: _recoverCameras() retries it, and the
      // self-view rectangle shows a "lost" icon instead of hiding, while this stays true.
      camLost: false,
      // My own camera track, shown back to me as a self-view PIP (see _showSelfView).
      selfVideo: null,
      audioBlocked: false,
      video: null,
      lk: null,
    };
    this.session = session;
    this._update();
    try {
      const hass = await waitHass();
      const [access, LK] = await Promise.all([
        hass.connection.sendMessagePromise({ type: "toctoc/join", intercom_id: id }),
        loadLiveKit(),
      ]);
      if (this.session !== session) return;
      const room = new LK.Room({
        adaptiveStream: true,
        dynacast: true,
        // Really stop (and release) the mic device on mute instead of just
        // disabling the track, so the OS "microphone in use" indicator clears.
        publishDefaults: { stopMicTrackOnMute: true },
      });
      session.lk = room;
      room
        .on(LK.RoomEvent.TrackSubscribed, (track) => {
          if (track.kind === "video") {
            session.video = track;
          } else if (track.kind === "audio") {
            const element = track.attach();
            element.muted = !session.speakerOn;
            this.audioBox.append(element);
          }
          this._update();
        })
        .on(LK.RoomEvent.TrackUnsubscribed, (track) => {
          if (track.kind === "audio") track.detach().forEach((el) => el.remove());
          if (session.video === track) session.video = null;
          this._update();
        })
        .on(LK.RoomEvent.AudioPlaybackStatusChanged, () => {
          session.audioBlocked = !room.canPlaybackAudio;
          this._update();
        })
        // Catches the camera stopping on its own (device unplugged, permission revoked…). LiveKit
        // itself tries to restart the track and, only if that fails, mutes it instead of
        // unpublishing it (client-sdk-js#2035) — so TrackMuted, not LocalTrackUnpublished, is the
        // signal here. The self-view PIP falls back to its "lost" placeholder, and
        // _recoverCameras() retries once the device list changes back.
        .on(LK.RoomEvent.TrackMuted, (publication, participant) => {
          if (participant === room.localParticipant && publication.source === LK.Track.Source.Camera) {
            session.camOn = false;
            session.selfVideo = null;
            if (session.camWanted) session.camLost = true;
            this._update();
          }
        })
        .on(LK.RoomEvent.Disconnected, () => {
          if (this.session === session) this._clearSession();
        });
      await room.connect(access.url, access.token);
      if (this.session !== session) {
        room.disconnect();
        return;
      }
      session.status = "connecte";
      session.audioBlocked = !room.canPlaybackAudio;
      this._update();
      if (window.isSecureContext && navigator.mediaDevices?.getUserMedia) {
        try {
          await room.localParticipant.setMicrophoneEnabled(true);
          session.micOn = true;
        } catch (err) {
          session.micError = "Micro refusé ou indisponible : vous écoutez sans parler.";
        }
      } else {
        session.micError = "Micro indisponible sans HTTPS : vous écoutez sans parler.";
      }
    } catch (err) {
      if (this.session === session) {
        session.status = "erreur";
        session.error = err?.message || String(err);
        session.lk?.disconnect();
      }
    }
    this._update();
  }

  // Hanging up only leaves: the call ends when the last participant has left.
  async leave(dismiss = true) {
    const session = this.session;
    if (!session) return;
    if (dismiss) this.dismiss(session.id);
    this._clearSession();
    await session.lk?.disconnect();
  }

  _clearSession() {
    const session = this.session;
    this.session = null;
    if (session) {
      session.camWanted = false;
      this._stopFaceCrop(session);
    }
    session?.video?.detach();
    this.audioBox.replaceChildren();
    this._update();
  }

  async toggleMic() {
    const session = this.session;
    if (!session?.lk) return;
    // Optimistic: flips right away so the button feels responsive, then rolls back on failure.
    const wanted = !session.micOn;
    session.micOn = wanted;
    session.micError = null;
    this._update();
    try {
      await session.lk.localParticipant.setMicrophoneEnabled(wanted);
    } catch (err) {
      session.micOn = !wanted;
      session.micError = "Micro refusé ou indisponible : vous écoutez sans parler.";
      this._update();
    }
  }

  // Sound of the call on this device. A browser that blocked autoplay is unlocked by this click.
  async toggleSpeaker() {
    const session = this.session;
    if (!session?.lk) return;
    if (session.audioBlocked) {
      session.speakerOn = true;
      await session.lk.startAudio();
      session.audioBlocked = !session.lk.canPlaybackAudio;
    } else {
      session.speakerOn = !session.speakerOn;
    }
    for (const element of this.audioBox.querySelectorAll("audio")) element.muted = !session.speakerOn;
    this._update();
  }

  // Shows this device's camera to the visitor, for a doorbell with a screen.
  // Optimistic: flips right away so the button feels responsive, then rolls back on failure.
  async toggleCamera() {
    const session = this.session;
    if (!session?.lk) return;
    const wanted = !session.camWanted;
    session.camWanted = wanted;
    session.camLost = false;
    session.camOn = wanted;
    this._update();
    if (wanted) {
      await this._enableCamera(session, session.lk);
    } else {
      this._stopFaceCrop(session);
      try {
        await setCameraEnabled(session.lk, false);
      } catch (err) {
        // Turning it off never fails in a way the UI needs to show.
      }
      session.selfVideo = null;
    }
    this._update();
  }

  // Turns a call's or preview's own camera on, used both for the user's explicit request and
  // for _recoverCameras()'s silent retries. `target` is a call session or a preview (both carry
  // camWanted/camOn/camLost/selfVideo/micError).
  async _enableCamera(target, room) {
    if (!room || target._camBusy) return;
    target._camBusy = true;
    const generation = target._cameraGeneration ?? 0;
    const current = () => (target._cameraGeneration ?? 0) === generation &&
      target.camWanted && target.lk === room;
    let track;
    let published = false;
    try {
      const info = this.intercoms.get(target.id);
      let tracking = isMobileDevice()
        ? info?.face_tracking_mobile ?? true
        : info?.face_tracking_pc ?? true;
      let FaceCropProcessor;
      if (tracking) {
        try {
          ({ FaceCropProcessor } = await import(`${STATIC_URL}face-crop.js`));
        } catch (err) {
          console.warn("TocToc : recadrage visage indisponible", err);
          tracking = false;
        }
      }
      if (!current()) return;
      const existing = room.localParticipant.getTrackPublication(window.LivekitClient.Track.Source.Camera);
      if (existing?.track) {
        track = existing.videoTrack ?? existing.track;
        target._pendingCameraTrack = track;
        let processor = track.getProcessor();
        if (processor && (!tracking || processor.name !== "toctoc-face-crop")) {
          if (!existing.isMuted) await existing.mute();
          await track.stopProcessor();
          target._faceProcessor = null;
          processor = null;
        }
        if (tracking && processor) {
          processor.debug = info?.face_tracking_debug ?? false;
          target._faceProcessor = processor;
        }
        if (!current()) return;
        await track.restartTrack(mobileVideoCaptureOptions());
        if (!current()) return;
        if (tracking && !track.getProcessor()) {
          target._faceProcessor = new FaceCropProcessor({ debug: info?.face_tracking_debug ?? false });
          await track.setProcessor(target._faceProcessor);
        }
        if (!current()) return;
        if (existing.isMuted) await existing.unmute();
        if (!current()) return;
      } else if (tracking) {
        track = await window.LivekitClient.createLocalVideoTrack(mobileVideoCaptureOptions());
        if (!current()) {
          track.stop();
          return;
        }
        target._pendingCameraTrack = track;
        target._faceProcessor = new FaceCropProcessor({ debug: info?.face_tracking_debug ?? false });
        await track.setProcessor(target._faceProcessor);
        if (!current()) return;
        await room.localParticipant.publishTrack(track, { source: window.LivekitClient.Track.Source.Camera });
        published = true;
        if (!current()) {
          await room.localParticipant.unpublishTrack(track, true);
          return;
        }
      } else {
        const publication = await setCameraEnabled(room, true);
        track = publication?.videoTrack ?? null;
        if (!current()) {
          if (track) await setCameraEnabled(room, false);
          return;
        }
      }
      target.camOn = true;
      target.camLost = false;
      target.selfVideo = track;
    } catch (err) {
      if (current()) {
        console.warn("TocToc : caméra indisponible", err);
        target.camOn = false;
        target.selfVideo = null;
        if (!target.camLost) {
          target.camWanted = false;
          target.micError = "Caméra refusée ou indisponible.";
        }
      }
    } finally {
      if (target._pendingCameraTrack === track) target._pendingCameraTrack = null;
      if (track && !current() && !published) track.stop();
      target._camBusy = false;
      if ((target._cameraGeneration ?? 0) !== generation && target.camWanted && target.lk === room) {
        await this._enableCamera(target, room);
      }
    }
  }

  // Cancel pending camera setup and release the face-crop loop.
  _stopFaceCrop(target) {
    target._cameraGeneration = (target._cameraGeneration ?? 0) + 1;
    target._faceProcessor?.stop();
    target._pendingCameraTrack?.stop();
  }

  // Retries a camera that disappeared mid-stream (see LocalTrackUnpublished above), triggered by
  // the device list changing. devicechange can fire a moment before the OS makes the camera
  // usable again, hence the short delay before actually retrying.
  async _recoverCameras() {
    await sleep(500);
    if (this.session?.camLost) {
      await this._enableCamera(this.session, this.session.lk);
      this._update();
    }
    for (const preview of this.previews.values()) {
      if (preview.camLost) {
        await this._enableCamera(preview, preview.lk);
        this.dispatchEvent(new Event("change"));
      }
    }
  }

  // What the floating window shows: the joined call, a ringing intercom or a summary.
  windowIntercom() {
    if (location.pathname.startsWith(PANEL_PATH)) return null;
    if (this.session) return this.session.id;
    return this.alerting()[0]?.id ?? this.summary?.id ?? null;
  }

  _update() {
    const alerting = this.session ? [] : this.alerting();
    for (const info of alerting) this.shown.add(info.id);
    for (const id of [...this.shown]) {
      if (this.intercoms.get(id)?.state === "idle" && this.summary?.id !== id) this.shown.delete(id);
    }
    const ringing = alerting.some((info) => info.state === "ringing");
    this.sounds.set(ringing ? "ring" : alerting.length ? "beep" : null);
    this.dispatchEvent(new Event("change"));
    this.schedulePreviews();
  }

  // Image of the doorbell: a hidden LiveKit connection to the intercom's permanent room, kept
  // open while the page is visible. It only receives the bridge's video while a view shows it:
  // during a call until the call's own video arrives, or at rest on request.
  schedulePreviews() {
    if (this._previewsQueued) return;
    this._previewsQueued = true;
    queueMicrotask(() => {
      this._previewsQueued = false;
      this._syncPreviews();
    });
  }

  _syncPreviews() {
    const wanted = new Set();
    // A view explicitly asking to see the video (not just a ringing call pulling it in):
    // turns the preview's sound on too, the first time it starts being wanted.
    const liveRequested = new Set();
    for (const view of this.views) {
      const info = view.intercomId && this.intercoms.get(view.intercomId);
      if (!info?.video) continue;
      const call = info.state !== "idle";
      if (call ? !(this.session?.id === info.id && this.session.video) : view._live) {
        wanted.add(info.id);
        if (!call && view._live) liveRequested.add(info.id);
      }
    }
    for (const [id, preview] of this.previews) {
      const info = this.intercoms.get(id);
      if (!info?.video || preview.room !== info.room || !(this._visible || wanted.has(id))) {
        this._closePreview(id);
      }
    }
    for (const info of this.intercoms.values()) {
      if (info.video && (this._visible || wanted.has(info.id)) && !this.previews.has(info.id)) {
        this._openPreview(info.id);
      }
    }
    for (const [id, preview] of this.previews) this._wantVideo(preview, wanted.has(id), liveRequested.has(id));
  }

  _openPreview(id) {
    const preview = {
      id,
      room: this.intercoms.get(id).room,
      lk: null,
      bridge: null,
      video: null,
      // The dashboard's talk buttons: the sound of the doorbell follows `wanted` like the video,
      // the microphone and the camera (if the intercom has a screen) are started on request.
      // This participant stays hidden even while talking: it is a preview, not a call.
      audioEls: new Set(),
      // Muted until a view explicitly asks to see the video (dashboard "voir la vidéo"):
      // a ringing call also wants this preview on every popup, and should stay silent
      // until the user actually answers.
      speakerOn: false,
      audioBlocked: false,
      micOn: false,
      micError: null,
      camOn: false,
      // See session.camWanted/camLost above: same meaning, for the standby preview's camera.
      camWanted: false,
      camLost: false,
      wanted: false,
      failed: false,
      timer: null,
      retry: 0,
      retryTimer: null,
    };
    this.previews.set(id, preview);
    this._connectPreview(id, preview);
  }

  async _connectPreview(id, preview) {
    try {
      const hass = await waitHass();
      const [access, LK] = await Promise.all([
        hass.connection.sendMessagePromise({ type: "toctoc/preview", intercom_id: id }),
        loadLiveKit(),
      ]);
      if (this.previews.get(id) !== preview) return;
      const room = new LK.Room({
        adaptiveStream: true,
        // Really stop (and release) the mic device on mute instead of just
        // disabling the track, so the OS "microphone in use" indicator clears.
        publishDefaults: { stopMicTrackOnMute: true },
      });
      preview.lk = room;
      preview.bridge = access.bridge;
      room
        .on(LK.RoomEvent.TrackPublished, (publication, participant) =>
          this._subscribeBridge(preview, publication, participant)
        )
        .on(LK.RoomEvent.TrackSubscribed, (track) => {
          if (track.kind === "video") {
            preview.video = track;
          } else if (track.kind === "audio") {
            const element = track.attach();
            element.muted = !preview.speakerOn;
            preview.audioEls.add(element);
            this.audioBox.append(element);
          }
          this.dispatchEvent(new Event("change"));
        })
        .on(LK.RoomEvent.TrackUnsubscribed, (track) => {
          if (track.kind === "audio") {
            for (const element of track.detach()) {
              preview.audioEls.delete(element);
              element.remove();
            }
          }
          if (preview.video !== track) return;
          preview.video = null;
          this.dispatchEvent(new Event("change"));
        })
        .on(LK.RoomEvent.AudioPlaybackStatusChanged, () => {
          preview.audioBlocked = !room.canPlaybackAudio;
          this.dispatchEvent(new Event("change"));
        })
        // Catches the camera stopping on its own (device unplugged, permission revoked…). LiveKit
        // itself tries to restart the track and, only if that fails, mutes it instead of
        // unpublishing it (client-sdk-js#2035) — so TrackMuted, not LocalTrackUnpublished, is the
        // signal here. The self-view PIP falls back to its "lost" placeholder, and
        // _recoverCameras() retries once the device list changes back.
        .on(LK.RoomEvent.TrackMuted, (publication, participant) => {
          if (participant === room.localParticipant && publication.source === LK.Track.Source.Camera) {
            preview.camOn = false;
            preview.selfVideo = null;
            if (preview.camWanted) preview.camLost = true;
            this.dispatchEvent(new Event("change"));
          }
        })
        .on(LK.RoomEvent.Disconnected, () => {
          // LiveKit gave up reconnecting by itself: start again with a new token.
          if (this.previews.get(id) !== preview || preview.lk !== room) return;
          this._dropPreview(id, preview);
        });
      await room.connect(access.url, access.token, { autoSubscribe: false });
      if (this.previews.get(id) !== preview || preview.lk !== room) {
        room.disconnect();
        return;
      }
      preview.retry = 0;
      preview.audioBlocked = !room.canPlaybackAudio;
      this._subscribeAll(preview);
    } catch (err) {
      console.warn("TocToc : salle de la sonnette injoignable", err);
      if (this.previews.get(id) === preview) this._dropPreview(id, preview);
    }
  }

  // Close a lost connection and try again a little later.
  _dropPreview(id, preview) {
    const room = preview.lk;
    preview.lk = null;
    this._stopFaceCrop(preview);
    room?.disconnect();
    preview.audioEls.clear();
    // A new room starts without the microphone or camera, even if they were on before.
    preview.micOn = false;
    preview.micError = null;
    preview.camOn = false;
    preview.camWanted = false;
    preview.camLost = false;
    preview.audioBlocked = false;
    if (preview.video) {
      preview.video = null;
      this.dispatchEvent(new Event("change"));
    }
    const delay = RETRY_DELAYS_MS[Math.min(preview.retry++, RETRY_DELAYS_MS.length - 1)];
    clearTimeout(preview.retryTimer);
    preview.retryTimer = setTimeout(() => {
      if (this.previews.get(id) === preview) this._connectPreview(id, preview);
    }, delay);
  }

  // The bridge's video follows the view that wants it; its audio comes along for free once
  // subscribed, so the dashboard's talk buttons hear it as soon as the video is requested.
  _subscribeBridge(preview, publication, participant) {
    if (participant.identity === preview.bridge && (publication.kind === "video" || publication.kind === "audio")) {
      publication.setSubscribed(preview.wanted);
    }
  }

  _subscribeAll(preview) {
    if (!preview.lk) return;
    for (const participant of preview.lk.remoteParticipants.values()) {
      for (const publication of participant.trackPublications.values()) {
        this._subscribeBridge(preview, publication, participant);
      }
    }
  }

  // Each time a view starts showing the video, the camera stands in if it does not come in time.
  _wantVideo(preview, wanted, liveRequested = false) {
    if (preview.wanted === wanted) return;
    if (wanted && liveRequested) preview.speakerOn = true;
    preview.wanted = wanted;
    clearTimeout(preview.timer);
    const failed = preview.failed;
    preview.failed = false;
    if (wanted) {
      preview.timer = setTimeout(() => {
        if (!preview.wanted || preview.video) return;
        preview.failed = true;
        this.dispatchEvent(new Event("change"));
      }, BRIDGE_VIDEO_WAIT_MS);
    }
    this._subscribeAll(preview);
    if (failed) this.dispatchEvent(new Event("change"));
  }

  _closePreview(id) {
    const preview = this.previews.get(id);
    if (!preview) return;
    this.previews.delete(id);
    clearTimeout(preview.timer);
    clearTimeout(preview.retryTimer);
    const room = preview.lk;
    preview.lk = null;
    this._stopFaceCrop(preview);
    room?.disconnect();
    for (const element of preview.audioEls) element.remove();
    preview.audioEls.clear();
    if (preview.video || preview.failed) this.dispatchEvent(new Event("change"));
  }

  // Talk buttons of the dashboard's "voir la vidéo" preview: speaker, microphone and, for an
  // intercom with a screen, camera. The participant stays hidden, so this never shows outside.
  async togglePreviewSpeaker(id) {
    const preview = this.previews.get(id);
    if (!preview?.lk) return;
    if (preview.audioBlocked) {
      preview.speakerOn = true;
      await preview.lk.startAudio();
      preview.audioBlocked = !preview.lk.canPlaybackAudio;
    } else {
      preview.speakerOn = !preview.speakerOn;
    }
    for (const element of preview.audioEls) element.muted = !preview.speakerOn;
    this.dispatchEvent(new Event("change"));
  }

  async togglePreviewMic(id) {
    const preview = this.previews.get(id);
    if (!preview?.lk) return;
    // Optimistic: flips right away so the button feels responsive, then rolls back on failure.
    const wanted = !preview.micOn;
    preview.micOn = wanted;
    preview.micError = null;
    this.dispatchEvent(new Event("change"));
    try {
      await preview.lk.localParticipant.setMicrophoneEnabled(wanted);
    } catch (err) {
      preview.micOn = !wanted;
      preview.micError = "Micro refusé ou indisponible : vous écoutez sans parler.";
      this.dispatchEvent(new Event("change"));
    }
  }

  async togglePreviewCamera(id) {
    const preview = this.previews.get(id);
    if (!preview?.lk) return;
    const wanted = !preview.camWanted;
    preview.camWanted = wanted;
    preview.camLost = false;
    preview.camOn = wanted;
    preview.micError = null;
    this.dispatchEvent(new Event("change"));
    if (wanted) {
      await this._enableCamera(preview, preview.lk);
    } else {
      this._stopFaceCrop(preview);
      try {
        await setCameraEnabled(preview.lk, false);
      } catch (err) {
        // Turning it off never fails in a way the UI needs to show.
      }
      preview.selfVideo = null;
    }
    this.dispatchEvent(new Event("change"));
  }

  // Called when the standby "Voir la vidéo" toggle is turned off: the camera button then hides,
  // but without this the device's camera would otherwise keep running and, worse, still show as
  // "on" (camWanted) the next time the video is requested.
  stopPreviewCamera(id) {
    const preview = this.previews.get(id);
    if (preview?.camWanted) this.togglePreviewCamera(id);
  }
}

const VIEW_STYLE = `
  :host { display: block; }
  .head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
  .name { font-size: 1.2em; font-weight: 500; }
  .badge { border-radius: 12px; padding: 2px 10px; font-size: 0.85em; color: #fff; background: var(--disabled-color, #9e9e9e); }
  .badge.ringing { background: var(--error-color, #db4437); animation: blink 1s infinite; }
  .badge.in_call { background: var(--success-color, #43a047); }
  @keyframes blink { 50% { opacity: 0.5; } }
  .media { position: relative; background: #000; border-radius: 8px; overflow: hidden; aspect-ratio: 4 / 3; display: flex; align-items: center; justify-content: center; }
  /* Stays laid out (not display: none) and at opacity 0 while waiting for a frame, so mobile
     browsers that suspend decoding of display:none videos still fire "loadeddata". No transition:
     the moment the track is detached (video off) the browser's empty-video look (broken icon,
     stale frame) must disappear instantly behind the placeholder, not fade into view. */
  .media video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; opacity: 0; }
  .media video.show { opacity: 1; }
  .media .camera { width: 100%; }
  .media .placeholder { color: #888; --mdc-icon-size: 64px; }
  /* My own camera, shown back to me in a corner as soon as I ask for it (mirrored, like a
     selfie) — not only once its video actually arrives. Width is set inline per intercom
     (selfview_ratio); the aspect ratio is also set inline (see _showSelfView), from the stored
     ratio of the camera's last real frame until a new one arrives to refine it, so the box is
     already the right shape before the stream starts. A black background and an icon (webcam /
     webcam-off while there is no frame) stand in for the video the same way ".placeholder" does
     for the main image. */
  .media .selfview { position: absolute; inset: auto; background: #000; border-radius: 6px; overflow: hidden; z-index: 1; display: flex; align-items: center; justify-content: center; }
  /* "display: flex" above beats the browser's own "[hidden] { display: none }" rule (same
     specificity, author stylesheet wins): without this, turning the camera off left the black
     rectangle on screen since the "hidden" attribute stopped actually hiding it. */
  .media .selfview[hidden] { display: none; }
  .media .selfview video { transform: scaleX(-1); }
  .media .selfview .selfview-icon { color: #888; --mdc-icon-size: 32px; }
  .media .selfview.pip-bas-droite { right: 8px; bottom: 8px; }
  .media .selfview.pip-bas-gauche { left: 8px; bottom: 8px; }
  .media .selfview.pip-haut-droite { right: 8px; top: 8px; }
  .media .selfview.pip-haut-gauche { left: 8px; top: 8px; }
  /* Phones only (matches isMobileDevice()'s pointer:coarse check): the front camera's native
     aspect ratio is a poor fit for a small box (too elongated, not framed on the face), so a
     near-square box crops the frame instead of showing it whole. object-position "top" favors
     the face, which is usually in the upper part of a front-camera frame. */
  @media (pointer: coarse) {
    .media .selfview video { object-fit: cover; object-position: center top; }
  }
  .status { margin-top: 8px; font-weight: 500; }
  .detail { color: var(--secondary-text-color); font-size: 0.9em; margin-top: 2px; }
  .detail.error { color: var(--error-color, #db4437); }
  .actions { display: flex; flex-wrap: wrap; justify-content: center; gap: 16px; margin-top: 16px; }
  .actions:empty { display: none; }
  button { flex: none; width: 56px; height: 56px; padding: 0; border: none; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; cursor: pointer; --mdc-icon-size: 28px; color: var(--primary-text-color, #212121); background: var(--secondary-background-color, #e0e0e0); box-shadow: 0 2px 6px rgba(0, 0, 0, 0.2); transition: filter 0.15s; }
  button:hover { filter: brightness(1.1); }
  button:focus-visible { outline: 3px solid var(--primary-color, #03a9f4); outline-offset: 2px; }
  button.answer { color: #fff; background: var(--success-color, #43a047); }
  button.hangup { color: #fff; background: var(--error-color, #db4437); }
  button.highlight { color: #fff; background: var(--primary-color, #03a9f4); }
  button.attention { animation: blink 1s infinite; }
  button:disabled { opacity: 0.35; pointer-events: none; }
  button.answer.attention { animation: pulse 1.2s infinite; }
  @keyframes pulse { 50% { box-shadow: 0 0 0 10px rgba(67, 160, 71, 0.25); } }
  /* Phone in landscape: image on the left with the text under it, buttons in a column on the right. */
  @media (orientation: landscape) and (max-height: 600px) {
    :host([window]) { display: flex; gap: 16px; height: 100%; }
    :host([window]) .main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
    :host([window]) .media { flex: 1; min-height: 0; aspect-ratio: auto; }
    :host([window]) .main > :not(.media) { order: 1; }
    :host([window]) .head { margin: 8px 0 0; }
    :host([window]) .actions { flex-direction: column; flex-wrap: wrap; justify-content: center; align-content: center; margin-top: 0; }
  }
`;

const RESULTS = { manque: "manqué", termine: "terminé", annule: "annulé" };

// One intercom: live image, call state and buttons. Used by the window, the card and the panel.
class TocTocView extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = `
      <style>${VIEW_STYLE}</style>
      <div class="main">
        <div class="head"><span class="name"></span><span class="badge"></span></div>
        <div class="media">
          <video autoplay playsinline muted></video>
          <div class="camera" hidden></div>
          <ha-icon class="placeholder" icon="mdi:doorbell-video"></ha-icon>
          <div class="selfview" hidden>
            <video autoplay playsinline muted></video>
            <ha-icon class="selfview-icon"></ha-icon>
          </div>
        </div>
        <div class="status"></div>
        <div class="detail"></div>
        <div class="detail error" hidden></div>
      </div>
      <div class="actions"></div>`;
    const $ = (selector) => this.shadowRoot.querySelector(selector);
    this.$ = {
      name: $(".name"),
      badge: $(".badge"),
      video: $("video"),
      camera: $(".camera"),
      placeholder: $(".placeholder"),
      selfview: $(".selfview"),
      selfviewVideo: $(".selfview video"),
      selfviewIcon: $(".selfview-icon"),
      status: $(".status"),
      detail: $(".detail"),
      error: $(".detail.error"),
      actions: $(".actions"),
    };
    this._onChange = () => this.render();
    this.windowMode = false;
    // Set by the dedicated intercom dashboard: it alone lets the preview talk (speaker, mic,
    // and camera if there's a screen), the card and the floating window stay video-only.
    this.dashboard = false;
  }

  get intercomId() {
    return this._id;
  }

  set intercomId(id) {
    if (id === this._id) return;
    this._id = id;
    toctoc.schedulePreviews();
    this.render();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._cameraCard) this._cameraCard.hass = hass;
    this.render();
  }

  connectedCallback() {
    toctoc.addEventListener("change", this._onChange);
    toctoc.views.add(this);
    toctoc.schedulePreviews();
    if (this.windowMode) this._hassTimer = setInterval(() => (this.hass = getHass()), 5000);
    this.render();
  }

  disconnectedCallback() {
    toctoc.removeEventListener("change", this._onChange);
    toctoc.views.delete(this);
    // General case for "changer de page": this view is torn down (navigation, card removed...)
    // regardless of the "Masquer la vidéo" button, so make sure its camera doesn't keep running.
    if (this._id) toctoc.stopPreviewCamera(this._id);
    toctoc.schedulePreviews();
    clearInterval(this._hassTimer);
    this._showVideo(null);
    this._showSelfView(false, null, false);
  }

  // Round icon button; the label is the tooltip and the accessible name.
  // Reuses the existing button at this slot instead of recreating it, so a render triggered
  // while the pointer hovers a button (e.g. on every `hass` update) doesn't drop and reapply
  // its :hover style, which made the button flash/blink under the mouse.
  _button(label, icon, cls, action, disabled = false) {
    const actions = this.$.actions;
    let button = actions.children[this._btnIdx];
    if (!button) {
      button = document.createElement("button");
      button.innerHTML = `<ha-icon></ha-icon>`;
      actions.append(button);
    }
    this._btnIdx++;
    if (button.className !== cls) button.className = cls;
    if (button.title !== label) {
      button.title = label;
      button.setAttribute("aria-label", label);
    }
    const iconEl = button.firstElementChild;
    if (iconEl.getAttribute("icon") !== icon) iconEl.setAttribute("icon", icon);
    button.disabled = disabled;
    if (button._clickAction !== action) {
      if (button._clickAction) button.removeEventListener("click", button._clickAction);
      button.addEventListener("click", action);
      button._clickAction = action;
    }
  }

  // Drops any button left over from a previous render that had more of them.
  _trimButtons() {
    const actions = this.$.actions;
    while (actions.children.length > this._btnIdx) actions.lastElementChild.remove();
  }

  _showVideo(track) {
    const video = this.$.video;
    if (video._track === track) return;
    // Drop to opacity 0 before detaching, so the old track's last frame or the browser's
    // empty-video look never gets painted, even for a single frame.
    video.classList.remove("show");
    video._track?.detach(video);
    video.removeEventListener("loadeddata", video._onFrameReady);
    video._track = track;
    // A freshly attached track has no decoded frame yet: the browser would otherwise show its
    // own empty-video UI (black on desktop, a big play glyph on mobile) until one arrives. Keep
    // the placeholder up and the video at opacity 0 (not display: none, which can make some
    // mobile browsers suspend decoding and never fire the event) until "loadeddata" confirms a
    // real frame is ready, instead of guessing with a timer.
    this._videoReady = false;
    if (track) {
      track.attach(video);
      video._onFrameReady = () => {
        this._videoReady = true;
        this.render();
      };
      video.addEventListener("loadeddata", video._onFrameReady, { once: true });
    }
  }

  // My own camera, shown as a small picture-in-picture rectangle as soon as I ask for it
  // (`wanted`), not only once the track itself has a frame to show — a black box with an icon
  // stands in until then, the same way the main placeholder does. `lost` switches that icon
  // (webcam-off) when a working camera disappears mid-stream instead of hiding the rectangle.
  // Configured per intercom: whether to show it at all, in which corner, and how wide (as a
  // fraction of the intercom video width); the height follows the camera's own aspect ratio,
  // remembered in localStorage from the last real frame since it rarely changes on one device.
  _showSelfView(wanted, track, lost, position = "bas-droite", ratio = DEFAULT_SELFVIEW_RATIO, tracking = false) {
    const el = this.$.selfview;
    const video = this.$.selfviewVideo;
    if (el._track !== track) {
      video.classList.remove("show");
      el._track?.detach(video);
      video.removeEventListener("loadeddata", video._onFrameReady);
      el._track = track;
      el._ready = false;
      if (track) {
        track.attach(video);
        video._onFrameReady = () => {
          el._ready = true;
          if (video.videoWidth && video.videoHeight && !isMobileDevice() &&
              track.getProcessor?.()?.name !== "toctoc-face-crop") {
            localStorage.setItem(SELFVIEW_ASPECT_KEY, `${video.videoWidth} / ${video.videoHeight}`);
          }
          this.render();
        };
        video.addEventListener("loadeddata", video._onFrameReady, { once: true });
      }
    }
    el.hidden = !wanted;
    if (!wanted) return;
    video.classList.toggle("show", el._ready);
    el.className = `selfview pip-${position}`;
    el.style.width = `${ratio * 100}%`;
    el.style.aspectRatio = tracking
      ? "1 / 1"
      : isMobileDevice()
        ? SELFVIEW_MOBILE_ASPECT
        : el._ready && video.videoWidth
          ? `${video.videoWidth} / ${video.videoHeight}`
          : getStoredSelfviewAspect();
    this.$.selfviewIcon.hidden = el._ready;
    this.$.selfviewIcon.setAttribute("icon", lost ? "mdi:webcam-off" : "mdi:webcam");
  }

  async _showCamera(entity) {
    if (entity === this._cameraEntity) return;
    this._cameraEntity = entity;
    this._cameraCard = null;
    this.$.camera.replaceChildren();
    if (!entity) return;
    try {
      const helpers = await window.loadCardHelpers();
      if (this._cameraEntity !== entity) return;
      const card = helpers.createCardElement({
        type: "picture-entity",
        entity,
        camera_view: "live",
        show_name: false,
        show_state: false,
      });
      card.hass = this._hass ?? getHass();
      this._cameraCard = card;
      this.$.camera.replaceChildren(card);
    } catch (err) {
      console.warn("TocToc : image de la caméra indisponible", err);
    }
  }

  render() {
    if (!this.isConnected) return;
    const info = toctoc.intercoms.get(this._id);
    const session = toctoc.session?.id === this._id ? toctoc.session : null;
    const $ = this.$;
    $.error.hidden = true;
    this._btnIdx = 0;
    if (!info) {
      $.actions.replaceChildren();
      $.name.textContent = "Interphone";
      $.badge.textContent = "";
      $.status.textContent = "Interphone introuvable ou intégration non chargée.";
      $.detail.textContent = "";
      this._showVideo(null);
      this._showSelfView(false, null, false);
      return;
    }
    $.name.textContent = info.name;
    $.badge.className = `badge ${info.state}`;
    $.badge.textContent = { idle: "Au repos", ringing: "Sonne", in_call: "En communication" }[info.state];

    const preview = toctoc.previews.get(info.id);
    // Gate the standby preview's video by the button's own request, not just by the track's
    // presence: unsubscribing from it is an async round trip to the server, so clicking "Masquer
    // la vidéo" must drop straight to the placeholder instead of waiting for that to complete.
    // A real call's video (session.video) is always shown regardless of this toggle.
    const video = session?.video ?? (info.state !== "idle" || this._live ? preview?.video : null) ?? null;
    // At rest the video only plays on request; a call resets the request.
    if (info.state !== "idle") this._live = false;
    // Optimistic toggle: if the live video never comes (preview.failed), revert the button on its own.
    if (info.state === "idle" && this._live && preview?.failed) this._live = false;
    // The bridge's go2rtc video has priority: the camera only stands in if it does not come.
    const waiting = info.video && (info.state !== "idle" || this._live) && !preview?.failed;
    const hidden = video || waiting || (info.state === "idle" && !this._live);
    const camera = hidden ? null : info.camera;
    this._showVideo(video);
    const videoShown = !!video && this._videoReady;
    $.video.classList.toggle("show", videoShown);
    // Self-view: my own camera, shown back to me as soon as I ask for it — in a real call
    // (session.camWanted) or in the standby dashboard preview (preview.camWanted) — and the
    // intercom/config allow it (screen + selfview option). Its track may still be null while
    // connecting or if the camera is momentarily lost; _showSelfView shows a placeholder then.
    const selfOn = !!(info.screen && info.selfview && (session ? session.camWanted : this._live && preview?.camWanted));
    const selfVideo = selfOn ? (session ? session.selfVideo : preview?.selfVideo) ?? null : null;
    const selfLost = selfOn && !!(session ? session.camLost : preview?.camLost);
    const selfTracking = selfVideo
      ? selfVideo.getProcessor?.()?.name === "toctoc-face-crop"
      : isMobileDevice() ? info.face_tracking_mobile ?? true : info.face_tracking_pc ?? true;
    this._showSelfView(
      selfOn,
      selfVideo,
      selfLost,
      info.selfview_position,
      info.selfview_ratio ?? DEFAULT_SELFVIEW_RATIO,
      selfTracking
    );
    this._showCamera(camera);
    $.camera.hidden = !camera;
    $.placeholder.hidden = videoShown || !!camera;

    const people = info.participants.length ? `Participants : ${info.participants.join(", ")}` : "";
    if (session) {
      if (session.status === "connexion") {
        $.status.textContent = "Connexion à l'appel…";
        $.detail.textContent = "";
      } else if (session.status === "erreur") {
        $.status.textContent = "Impossible de rejoindre l'appel";
        $.detail.textContent = "";
        $.error.textContent = session.error;
        $.error.hidden = false;
      } else {
        $.status.textContent = session.micOn ? "En communication, micro ouvert" : "En communication, micro coupé";
        $.detail.textContent = session.audioBlocked
          ? "Le navigateur a bloqué le son : touchez le haut-parleur pour l'activer."
          : people;
        if (session.micError) {
          $.error.textContent = session.micError;
          $.error.hidden = false;
        }
      }
      if (session.status === "connecte") {
        const speaker = session.speakerOn && !session.audioBlocked;
        this._button(
          speaker ? "Couper le son" : "Activer le son",
          speaker ? "mdi:volume-high" : "mdi:volume-off",
          speaker ? "highlight" : session.audioBlocked ? "attention" : "",
          () => toctoc.toggleSpeaker()
        );
        if (info.screen) {
          this._button(
            session.camWanted ? "Masquer ma caméra" : "Montrer ma caméra",
            session.camWanted ? "mdi:video" : "mdi:video-off",
            session.camWanted ? "highlight" : "",
            () => toctoc.toggleCamera()
          );
        }
        this._button(
          session.micOn ? "Couper le micro" : "Ouvrir le micro",
          session.micOn ? "mdi:microphone" : "mdi:microphone-off",
          session.micOn ? "highlight" : "",
          () => toctoc.toggleMic()
        );
      }
      this._button(session.status === "erreur" ? "Fermer" : "Raccrocher", "mdi:phone-hangup", "hangup", () =>
        toctoc.leave()
      );
      this._trimButtons();
      return;
    }

    if (info.state === "ringing") {
      $.status.textContent = "On sonne !";
      $.detail.textContent = `Depuis ${hhmm(info.started)}`;
      this._button("Répondre", "mdi:phone", "answer attention", () => toctoc.join(info.id));
    } else if (info.state === "in_call") {
      $.status.textContent = `Appel pris par ${info.answered_by}`;
      $.detail.textContent = people;
      this._button("Rejoindre", "mdi:phone", "answer", () => toctoc.join(info.id));
    } else {
      const summary = toctoc.summary?.id === info.id ? toctoc.summary.text : null;
      const last = info.last_call;
      $.status.textContent = summary ?? "Aucun appel en cours";
      $.detail.textContent = last
        ? `Dernier appel à ${hhmm(last.debut)} : ${
            last.repondu_par ? `répondu par ${last.repondu_par} (${last.duree} s)` : RESULTS[last.resultat] ?? last.resultat
          }`
        : "";
      // On the dedicated dashboard, the talk buttons (speaker, camera, mic) always show so their
      // layout stays stable; they are only enabled once the video (and its sound) is requested,
      // and this stays a silent preview: no ring, no history, no notification.
      if (this.dashboard) {
        const preview = toctoc.previews.get(info.id);
        const live = this._live;
        const speaker = live && preview?.speakerOn && !preview?.audioBlocked;
        this._button(
          speaker ? "Couper le son" : "Activer le son",
          speaker ? "mdi:volume-high" : "mdi:volume-off",
          speaker ? "highlight" : live && preview?.audioBlocked ? "attention" : "",
          () => toctoc.togglePreviewSpeaker(info.id),
          !live
        );
        if (info.screen) {
          const camOn = live && preview?.camWanted;
          this._button(
            camOn ? "Masquer ma caméra" : "Montrer ma caméra",
            camOn ? "mdi:video" : "mdi:video-off",
            camOn ? "highlight" : "",
            () => toctoc.togglePreviewCamera(info.id),
            !live
          );
        }
        const micOn = live && preview?.micOn;
        this._button(
          micOn ? "Couper le micro" : "Ouvrir le micro",
          micOn ? "mdi:microphone" : "mdi:microphone-off",
          micOn ? "highlight" : "",
          () => toctoc.togglePreviewMic(info.id),
          !live
        );
        if (live && preview?.micError) {
          $.error.textContent = preview.micError;
          $.error.hidden = false;
        }
      }
      if (info.video || info.camera) {
        this._button(
          this._live ? "Masquer la vidéo" : "Voir la vidéo",
          this._live ? "mdi:cctv" : "mdi:cctv-off",
          this._live ? "highlight" : "",
          () => {
            this._live = !this._live;
            if (!this._live) toctoc.stopPreviewCamera(info.id);
            this.render();
            toctoc.schedulePreviews();
          }
        );
      }
      if (summary && this.windowMode) {
        this._button("Fermer", "mdi:close", "", () => toctoc.closeSummary());
      }
    }
    const alertingHere = toctoc.alerting().some((alert) => alert.id === info.id);
    if (info.state !== "idle" && (this.windowMode || alertingHere)) {
      // Only hides the call on this device; other devices keep ringing.
      const label = info.state === "ringing" ? "Refuser" : "Ignorer";
      this._button(label, "mdi:phone-hangup", "hangup", () => toctoc.dismiss(info.id));
    }
    this._trimButtons();
  }
}

// Floating call window added to every page.
class TocTocWindow extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = `
      <style>
        /* The Android app draws under the system bars and reports their size in --safe-area-inset-*. */
        :host {
          --top: var(--safe-area-inset-top, env(safe-area-inset-top, 0px));
          --bottom: var(--safe-area-inset-bottom, env(safe-area-inset-bottom, 0px));
          --left: var(--safe-area-inset-left, env(safe-area-inset-left, 0px));
          --right: var(--safe-area-inset-right, env(safe-area-inset-right, 0px));
          position: fixed; right: calc(16px + var(--right)); bottom: calc(16px + var(--bottom)); z-index: 100;
          width: min(420px, calc(100vw - 32px - var(--left) - var(--right)));
          max-height: calc(100vh - 32px - var(--top) - var(--bottom));
          max-height: calc(100dvh - 32px - var(--top) - var(--bottom));
          overflow: auto; box-sizing: border-box; padding: 16px; border-radius: 16px;
          background: var(--card-background-color, #fff); color: var(--primary-text-color, #212121);
          box-shadow: 0 8px 32px rgba(0, 0, 0, 0.35); }
        :host([hidden]) { display: none; }
        @media (max-width: 600px) {
          :host { left: calc(8px + var(--left)); right: calc(8px + var(--right)); bottom: calc(8px + var(--bottom)); width: auto;
            max-height: calc(100vh - 16px - var(--top) - var(--bottom));
            max-height: calc(100dvh - 16px - var(--top) - var(--bottom)); }
        }
        @media (orientation: landscape) and (max-height: 600px) {
          :host { top: calc(8px + var(--top)); bottom: calc(8px + var(--bottom)); left: calc(8px + var(--left));
            right: calc(8px + var(--right)); width: auto; max-height: none; padding: 12px; }
        }
      </style>`;
    this.view = document.createElement("toctoc-view");
    this.view.windowMode = true;
    this.view.setAttribute("window", "");
    this.shadowRoot.append(this.view);
    this._onChange = () => this.render();
  }

  connectedCallback() {
    toctoc.addEventListener("change", this._onChange);
    this.render();
  }

  disconnectedCallback() {
    toctoc.removeEventListener("change", this._onChange);
  }

  render() {
    const id = toctoc.windowIntercom();
    this.hidden = !id;
    if (id) this.view.hass = getHass();
    this.view.intercomId = id;
  }
}

// Lovelace card: `type: custom:toctoc-card` with the intercom's call state sensor.
class TocTocCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [
        {
          name: "entity",
          required: true,
          selector: { entity: { filter: { integration: "toctoc", domain: "sensor" } } },
        },
      ],
      computeLabel: () => "Interphone (capteur « État de l'appel »)",
    };
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find(
      (id) => id.startsWith("sensor.") && hass.states[id].attributes.intercom_id
    );
    return { entity: entity ?? "" };
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Choisir le capteur « État de l'appel » d'un interphone");
    this._config = config;
    if (!this.card) {
      this.card = document.createElement("ha-card");
      this.view = document.createElement("toctoc-view");
      this.view.style.padding = "16px";
      this.card.append(this.view);
      this.append(this.card);
    }
  }

  set hass(hass) {
    this.view.hass = hass;
    this.view.intercomId = hass.states[this._config.entity]?.attributes.intercom_id;
  }

  getCardSize() {
    return 7;
  }

  getGridOptions() {
    return { columns: 12, rows: "auto", min_columns: 6 };
  }
}

// Sidebar panel "Interphone": every intercom, plus the ringing choice of this device.
class TocTocPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = `
      <style>
        :host { display: block; min-height: 100vh; background: var(--primary-background-color); color: var(--primary-text-color); }
        .toolbar { display: flex; align-items: center; gap: 8px; height: var(--header-height, 56px); padding: 0 12px;
          background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff);
          font-size: 20px; }
        .content { max-width: 1100px; margin: 0 auto; padding: 16px; display: grid; gap: 16px;
          grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr)); }
        .box { background: var(--card-background-color, #fff); border-radius: var(--ha-card-border-radius, 12px);
          box-shadow: var(--ha-card-box-shadow, none); border: 1px solid var(--divider-color, #e0e0e0); padding: 16px; }
        label { display: flex; align-items: center; gap: 8px; cursor: pointer; }
        .hint { color: var(--secondary-text-color); font-size: 0.9em; margin-top: 4px; }
        .settings { grid-column: 1 / -1; }
      </style>
      <div class="toolbar"><span class="menu"></span><span>Interphone</span></div>
      <div class="content">
        <div class="box settings">
          <label><input type="checkbox" class="ring"> Fenêtre d'appel et sonnerie sur cet appareil</label>
          <label><input type="checkbox" class="speaker"> Son de l'appel activé en décrochant</label>
          <div class="hint">Réglages propres à ce navigateur. La sonnerie ne joue qu'après un premier clic ou appui sur la page. Le son sort là où le téléphone l'envoie (haut-parleur, casque, Bluetooth) : une page web ne peut pas choisir l'écouteur.</div>
        </div>
      </div>`;
    this.$content = this.shadowRoot.querySelector(".content");
    this.$ring = this.shadowRoot.querySelector(".ring");
    this.$ring.addEventListener("change", () => (toctoc.ringHere = this.$ring.checked));
    this.$speaker = this.shadowRoot.querySelector(".speaker");
    this.$speaker.addEventListener("change", () => (toctoc.speakerFirst = this.$speaker.checked));
    this.views = new Map();
    this._onChange = () => this.render();
  }

  set hass(hass) {
    this._hass = hass;
    if (!this.menu && customElements.get("ha-menu-button")) {
      this.menu = document.createElement("ha-menu-button");
      this.shadowRoot.querySelector(".menu").append(this.menu);
    }
    if (this.menu) {
      this.menu.hass = hass;
      this.menu.narrow = this._narrow;
    }
    for (const view of this.views.values()) view.hass = hass;
  }

  set narrow(narrow) {
    this._narrow = narrow;
    if (this.menu) this.menu.narrow = narrow;
  }

  connectedCallback() {
    toctoc.addEventListener("change", this._onChange);
    this.render();
  }

  disconnectedCallback() {
    toctoc.removeEventListener("change", this._onChange);
  }

  render() {
    this.$ring.checked = toctoc.ringHere;
    this.$speaker.checked = toctoc.speakerFirst;
    const ids = [...toctoc.intercoms.keys()];
    for (const [id, box] of this.views) {
      if (!ids.includes(id)) {
        box.parentElement.remove();
        this.views.delete(id);
      }
    }
    for (const id of ids) {
      if (this.views.has(id)) continue;
      const box = document.createElement("div");
      box.className = "box";
      const view = document.createElement("toctoc-view");
      view.dashboard = true;
      view.hass = this._hass;
      view.intercomId = id;
      box.append(view);
      this.$content.append(box);
      this.views.set(id, view);
    }
  }
}

customElements.define("toctoc-view", TocTocView);
customElements.define("toctoc-window", TocTocWindow);
customElements.define("toctoc-card", TocTocCard);
customElements.define("toctoc-panel", TocTocPanel);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "toctoc-card",
  name: "Interphone TocToc",
  description: "Image de la sonnette, état de l'appel et boutons Répondre / Raccrocher.",
  preview: false,
});

const toctoc = new TocToc();
