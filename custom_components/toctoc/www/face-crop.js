// TocToc: face-tracking crop for the self-view / outgoing camera track.
//
// Takes a raw camera MediaStreamTrack (wide/tall native shape) and returns a MediaStreamTrack
// from a <canvas> that follows the detected face, cropped to a fixed target ratio (1:1), at a
// modest resolution (favor fast start over sharpness: this is a doorbell call, not photography).
// Falls back to a static centered crop if the face model fails to load or no face is found.
//
// Tracking parameters are kept here while the per-intercom switches are configured in HA.
import { FaceDetector, FilesetResolver } from "./vendor/mediapipe/vision_bundle.mjs";

// --- Tunables -----------------------------------------------------------------------------
export const FACE_CROP_TARGET_RATIO = 1; // width / height of the outgoing crop
export const FACE_CROP_OUTPUT_WIDTH = 480; // modest size: fast start, low CPU/bandwidth
export const FACE_CROP_DETECT_FPS = 12; // detection loop rate; drawing still runs at 30fps
export const FACE_CROP_MARGIN_X = 0.3; // extra width added around the face bbox
export const FACE_CROP_MARGIN_TOP = 0.4; // extra height added above the face bbox (hair)
export const FACE_CROP_MARGIN_BOTTOM = 0.4; // extra height added below (chin/shoulders), kept
// equal to FACE_CROP_MARGIN_TOP so the face is vertically centered in the crop
export const FACE_CROP_RESPONSE = 14; // critically damped response, in inverse seconds
export const FACE_CROP_DEAD_ZONE = 0.01; // fraction of crop width
export const FACE_CROP_ZOOM_RESPONSE = 7.5; // independent zoom response, in inverse seconds
export const FACE_CROP_ZOOM_DEAD_ZONE = 0.03; // fraction of the last target width
export const FACE_CROP_ZOOM_SAMPLES = Math.round(FACE_CROP_DETECT_FPS * 0.5);
export const FACE_CROP_HOLD_MS = 1750; // keep last known box this long after losing the face
export const FACE_CROP_SWITCH_MS = 1000;
export const FACE_CROP_STARTUP_MS = 1500;
export const FACE_CROP_MODEL_URL = "./vendor/mediapipe/blaze_face_short_range.tflite";
export const FACE_CROP_WASM_DIR = "./vendor/mediapipe";

let detectorPromise = null;
function loadDetector() {
  if (!detectorPromise) {
    detectorPromise = FilesetResolver.forVisionTasks(new URL(FACE_CROP_WASM_DIR, import.meta.url).href)
      .then((fileset) =>
        FaceDetector.createFromOptions(fileset, {
          baseOptions: { modelAssetPath: new URL(FACE_CROP_MODEL_URL, import.meta.url).href },
          runningMode: "VIDEO",
        }),
      )
      .catch((err) => {
        detectorPromise = null; // allow a later retry instead of staying stuck on a failed load
        throw err;
      });
  }
  return detectorPromise;
}

// One instance per published camera track. `stop()` must be called when the call ends or the
// page is hidden, to release the source video element and cancel the detection/draw loop.
export class FaceCropTrack {
  constructor(sourceTrack, { debug = false } = {}) {
    this._source = new MediaStream([sourceTrack]);
    this._video = document.createElement("video");
    this._video.muted = true;
    this._video.playsInline = true;
    this._video.srcObject = this._source;
    this._canvas = document.createElement("canvas");
    this._canvas.width = FACE_CROP_OUTPUT_WIDTH;
    this._canvas.height = Math.round(FACE_CROP_OUTPUT_WIDTH / FACE_CROP_TARGET_RATIO);
    this._ctx = this._canvas.getContext("2d", { alpha: false });
    this._box = null; // center and width, in source pixels
    this._target = null;
    this._velocity = { x: 0, y: 0, w: 0 };
    this._frameVelocity = { x: 0, y: 0 };
    this._face = null;
    this._faces = [];
    this._trackedFace = null;
    this._candidateFace = null;
    this._zoomWidths = [];
    this._debug = debug;
    this._lastSeenAt = 0;
    this._lastFrameAt = null;
    this._stopped = false;
    this._raf = null;
    this._lastDetectAt = 0;
    this._initializing = true;
    this.ready = new Promise((resolve, reject) => {
      this._resolveReady = resolve;
      this._rejectReady = reject;
    });
    this._startupTimer = setTimeout(() => this._finishStartup(false), FACE_CROP_STARTUP_MS);
    this._video.play().catch((err) => this._failStartup(err));
    loadDetector()
      .then((detector) => {
        if (!this._stopped) this._detector = detector;
      })
      .catch((err) => {
        console.warn("TocToc : détection du visage indisponible", err);
        this._detectorFailed = true;
      });
    this._outTrack = this._canvas.captureStream(30).getVideoTracks()[0];
    sourceTrack.addEventListener("ended", () => this.stop());
    this._loop();
  }

  // The track to publish instead of the raw camera track.
  get track() {
    return this._outTrack;
  }

  _loop() {
    if (this._stopped) return;
    this._raf = requestAnimationFrame(() => this._loop());
    if (this._video.readyState < 2) return; // no frame yet
    const now = performance.now();
    if (!this._box) this._box = this._fallbackBox();
    if (this._detector && now - this._lastDetectAt >= 1000 / FACE_CROP_DETECT_FPS) {
      this._lastDetectAt = now;
      try {
        const result = this._detector.detectForVideo(this._video, now);
        this._faces = (result?.detections ?? []).map((detection) => detection.boundingBox).filter(Boolean);
        this._face = this._selectFace(this._faces, now);
        if (this._face) this._updateBox(this._face);
      } catch (err) {
        console.warn("TocToc : échec de la détection du visage", err);
        this._face = null;
        this._faces = [];
        this._candidateFace = null;
      }
    }
    if (this._initializing) {
      if (this._face) this._finishStartup(true);
      else if (this._detectorFailed) this._finishStartup(false);
      return;
    }
    const dt = this._lastFrameAt === null ? 0 : Math.min((now - this._lastFrameAt) / 1000, 0.1);
    this._lastFrameAt = now;
    this._drawFrame(now, dt);
  }

  _finishStartup(detected) {
    if (!this._initializing) return;
    if (this._video.readyState < 2 || !this._video.videoWidth || !this._video.videoHeight) {
      this._failStartup(new Error("La caméra ne fournit pas d'image"));
      return;
    }
    try {
      this._box = detected ? { ...this._target } : this._fallbackBox();
      this._velocity = { x: 0, y: 0, w: 0 };
      this._lastFrameAt = performance.now();
      this._drawFrame(this._lastFrameAt, 0);
      this._initializing = false;
      clearTimeout(this._startupTimer);
      this._resolveReady();
    } catch (err) {
      this._failStartup(err);
    }
  }

  _failStartup(err) {
    if (!this._initializing) return;
    this._initializing = false;
    clearTimeout(this._startupTimer);
    this._rejectReady(err);
  }

  _matchFace(reference, faces) {
    if (!reference) return null;
    let match = null;
    let bestOverlap = 0;
    for (const face of faces) {
      const width = Math.max(0, Math.min(reference.originX + reference.width, face.originX + face.width) -
        Math.max(reference.originX, face.originX));
      const height = Math.max(0, Math.min(reference.originY + reference.height, face.originY + face.height) -
        Math.max(reference.originY, face.originY));
      const intersection = width * height;
      const union = reference.width * reference.height + face.width * face.height - intersection;
      const overlap = union > 0 ? intersection / union : 0;
      if (overlap > bestOverlap) {
        bestOverlap = overlap;
        match = face;
      }
    }
    return match;
  }

  _selectFace(faces, now) {
    const current = this._matchFace(this._trackedFace, faces);
    const distance = (face) =>
      (face.originX + face.width / 2 - this._video.videoWidth / 2) ** 2 +
      (face.originY + face.height / 2 - this._video.videoHeight / 2) ** 2;
    let closest = current ?? faces[0] ?? null;
    for (const face of faces) {
      if (distance(face) < distance(closest)) closest = face;
    }
    if (!this._trackedFace) {
      this._trackedFace = closest;
      return closest;
    }
    if (current) this._trackedFace = current;
    if (!closest || closest === current) {
      this._candidateFace = null;
      return current;
    }
    const candidate = this._candidateFace;
    // A stalled detection loop cannot confirm continuous presence.
    if (!candidate || now - candidate.lastSeenAt > 3 * 1000 / FACE_CROP_DETECT_FPS ||
        this._matchFace(candidate.face, faces) !== closest) {
      this._candidateFace = { face: closest, since: now, lastSeenAt: now };
    } else if (now - candidate.since >= FACE_CROP_SWITCH_MS) {
      this._trackedFace = closest;
      this._candidateFace = null;
      this._zoomWidths = [];
      return closest;
    } else {
      candidate.face = closest;
      candidate.lastSeenAt = now;
    }
    return current;
  }

  _updateBox(face) {
    const vw = this._video.videoWidth;
    const vh = this._video.videoHeight;
    const mx = face.width * FACE_CROP_MARGIN_X;
    let x = face.originX - mx / 2;
    let y = face.originY - face.height * FACE_CROP_MARGIN_TOP;
    let w = face.width + mx;
    let h = face.height * (1 + FACE_CROP_MARGIN_TOP + FACE_CROP_MARGIN_BOTTOM);
    const zoomWidth = (w + h * FACE_CROP_TARGET_RATIO) / 2;
    // Force the target ratio by growing the shorter dimension around the same center.
    if (w / h > FACE_CROP_TARGET_RATIO) {
      const newH = w / FACE_CROP_TARGET_RATIO;
      y -= (newH - h) / 2;
      h = newH;
    } else {
      const newW = h * FACE_CROP_TARGET_RATIO;
      x -= (newW - w) / 2;
      w = newW;
    }
    // Clamp fully inside the source frame (no black borders), preserving the target ratio.
    w = Math.min(w, vw);
    h = Math.min(h, vh);
    if (w / h > FACE_CROP_TARGET_RATIO) w = h * FACE_CROP_TARGET_RATIO;
    else h = w / FACE_CROP_TARGET_RATIO;
    x = Math.min(Math.max(x, 0), vw - w);
    y = Math.min(Math.max(y, 0), vh - h);

    const now = performance.now();
    if (now - this._lastSeenAt > FACE_CROP_HOLD_MS) this._zoomWidths = [];
    this._zoomWidths.push(zoomWidth);
    if (this._zoomWidths.length > FACE_CROP_ZOOM_SAMPLES) this._zoomWidths.shift();
    const averageWidth = this._zoomWidths.reduce((sum, width) => sum + width, 0) / this._zoomWidths.length;
    this._lastSeenAt = now;
    const center = {
      x: x + w / 2, y: y + h / 2,
      w: Math.min(averageWidth, vw, vh * FACE_CROP_TARGET_RATIO),
    };
    if (this._target && Math.hypot(center.x - this._target.x, center.y - this._target.y) <=
      FACE_CROP_DEAD_ZONE * w) {
      center.x = this._target.x;
      center.y = this._target.y;
    }
    if (this._target && Math.abs(center.w - this._target.w) <= FACE_CROP_ZOOM_DEAD_ZONE * this._target.w) {
      center.w = this._target.w;
    }
    this._target = center;
  }

  _fallbackBox() {
    const vw = this._video.videoWidth;
    const vh = this._video.videoHeight;
    let w = vw;
    let h = w / FACE_CROP_TARGET_RATIO;
    if (h > vh) {
      h = vh;
      w = h * FACE_CROP_TARGET_RATIO;
    }
    return { x: vw / 2, y: vh / 2, w };
  }

  _drawFrame(now, dt) {
    const target = this._target && now - this._lastSeenAt <= FACE_CROP_HOLD_MS
      ? this._target : this._fallbackBox();
    const previousX = this._box.x;
    const previousY = this._box.y;
    // Exact integration of a critically damped PD response, stable across frame rates.
    for (const key of ["x", "y", "w"]) {
      const omega = key === "w" ? FACE_CROP_ZOOM_RESPONSE : FACE_CROP_RESPONSE;
      const decay = Math.exp(-omega * dt);
      const error = this._box[key] - target[key];
      const impulse = this._velocity[key] + omega * error;
      this._box[key] = target[key] + (error + impulse * dt) * decay;
      this._velocity[key] = (this._velocity[key] - omega * impulse * dt) * decay;
    }
    const vw = this._video.videoWidth;
    const vh = this._video.videoHeight;
    const maxW = Math.min(vw, vh * FACE_CROP_TARGET_RATIO);
    this._box.w = Math.max(1, Math.min(this._box.w, maxW));
    const w = this._box.w;
    const h = w / FACE_CROP_TARGET_RATIO;
    for (const [key, min, max] of [["x", w / 2, vw - w / 2], ["y", h / 2, vh - h / 2]]) {
      const clamped = Math.max(min, Math.min(this._box[key], max));
      if (clamped !== this._box[key]) this._velocity[key] = 0;
      this._box[key] = clamped;
    }
    this._frameVelocity = dt > 0
      ? { x: (this._box.x - previousX) / dt, y: (this._box.y - previousY) / dt }
      : { x: 0, y: 0 };
    const x = this._box.x - w / 2;
    const y = this._box.y - h / 2;
    this._ctx.drawImage(this._video, x, y, w, h, 0, 0, this._canvas.width, this._canvas.height);
    if (this._debug) this._drawDebug(x, y, w, h);
  }

  _drawDebug(x, y, w, h) {
    const ctx = this._ctx;
    const sx = this._canvas.width / w;
    const sy = this._canvas.height / h;
    ctx.save();
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#00ff00";
    ctx.setLineDash([8, 6]);
    for (const face of this._faces) {
      if (face === this._face) continue;
      ctx.strokeRect(
        (face.originX - x) * sx, (face.originY - y) * sy,
        face.width * sx, face.height * sy,
      );
    }
    ctx.setLineDash([]);
    if (this._face) {
      const faceWidth = this._face.width * sx;
      const faceHeight = this._face.height * sy;
      ctx.lineWidth = Math.min(5, faceWidth, faceHeight);
      const inset = ctx.lineWidth / 2;
      const fx = (this._face.originX - x) * sx + inset;
      const fy = (this._face.originY - y) * sy + inset;
      const fw = faceWidth - ctx.lineWidth;
      const fh = faceHeight - ctx.lineWidth;
      ctx.strokeStyle = "#0000ff";
      ctx.setLineDash([8, 6]);
      ctx.strokeRect(fx, fy, fw, fh);
      ctx.setLineDash([]);
      const corner = Math.min(16, fw / 3, fh / 3);
      ctx.beginPath();
      for (const [cx, cy, dx, dy] of [
        [fx, fy, 1, 1], [fx + fw, fy, -1, 1],
        [fx, fy + fh, 1, -1], [fx + fw, fy + fh, -1, -1],
      ]) {
        ctx.moveTo(cx + dx * corner, cy);
        ctx.lineTo(cx, cy);
        ctx.lineTo(cx, cy + dy * corner);
      }
      ctx.stroke();
    }
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#ff0000";
    ctx.setLineDash([]);
    let dx = this._frameVelocity.x * sx * 0.18;
    let dy = this._frameVelocity.y * sy * 0.18;
    const length = Math.hypot(dx, dy);
    if (length > 1) {
      const scale = Math.min(1, 90 / length);
      dx *= scale;
      dy *= scale;
      const cx = this._canvas.width / 2;
      const cy = this._canvas.height / 2;
      const angle = Math.atan2(dy, dx);
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(cx + dx, cy + dy);
      ctx.lineTo(cx + dx - 10 * Math.cos(angle - Math.PI / 6), cy + dy - 10 * Math.sin(angle - Math.PI / 6));
      ctx.moveTo(cx + dx, cy + dy);
      ctx.lineTo(cx + dx - 10 * Math.cos(angle + Math.PI / 6), cy + dy - 10 * Math.sin(angle + Math.PI / 6));
      ctx.stroke();
    }
    ctx.strokeStyle = "white";
    // Map the full source frame into the output, then locate the actual crop within it.
    const vw = this._video.videoWidth;
    const vh = this._video.videoHeight;
    const scale = Math.min((this._canvas.width - 24) / vw, (this._canvas.height - 24) / vh);
    const left = (this._canvas.width - vw * scale) / 2;
    const top = (this._canvas.height - vh * scale) / 2;
    ctx.strokeRect(left, top, vw * scale, vh * scale);
    ctx.strokeRect(left + x * scale, top + y * scale, w * scale, h * scale);
    ctx.restore();
  }

  stop() {
    if (this._stopped) return;
    this._stopped = true;
    this._failStartup(new Error("Recadrage arrêté avant le démarrage"));
    if (this._raf) cancelAnimationFrame(this._raf);
    this._video.pause();
    this._video.srcObject = null;
    this._outTrack.stop();
  }
}

// LiveKit restarts processors with the newly acquired camera track after mute or device loss.
export class FaceCropProcessor {
  constructor({ debug = false } = {}) {
    this.name = "toctoc-face-crop";
    this.debug = debug;
  }

  async init({ track }) {
    await this.restart({ track });
  }

  async restart({ track }) {
    this.stop();
    const crop = new FaceCropTrack(track, { debug: this.debug });
    this._crop = crop;
    await crop.ready;
    if (this._crop !== crop) throw new Error("Recadrage arrêté avant le démarrage");
    this.processedTrack = crop.track;
  }

  stop() {
    this._crop?.stop();
    this._crop = null;
  }

  async destroy() {
    this.stop();
    this.processedTrack = undefined;
  }
}
