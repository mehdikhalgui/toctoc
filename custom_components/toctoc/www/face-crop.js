// TocToc: phone-only face-tracking crop for the self-view / outgoing camera track.
//
// Takes a raw camera MediaStreamTrack (wide/tall native shape) and returns a MediaStreamTrack
// from a <canvas> that follows the detected face, cropped to a fixed target ratio (4:5), at a
// modest resolution (favor fast start over sharpness: this is a doorbell call, not photography).
// Falls back to a static centered crop if the face model fails to load or no face is found.
//
// Tunables are plain constants below (not a HA options UI yet): easiest to test by editing them
// directly and redeploying, per https://github.com/... discussion — promote the kept values to a
// HA config option once settled.
import { FaceDetector, FilesetResolver } from "./vendor/mediapipe/vision_bundle.mjs";

// --- Tunables -----------------------------------------------------------------------------
export const FACE_CROP_TARGET_RATIO = 4 / 5; // width / height of the outgoing crop
export const FACE_CROP_OUTPUT_WIDTH = 480; // modest size: fast start, low CPU/bandwidth
export const FACE_CROP_DETECT_FPS = 12; // detection loop rate; drawing still runs at 30fps
export const FACE_CROP_MARGIN_X = 0.4; // extra width added around the face bbox
export const FACE_CROP_MARGIN_TOP = 0.35; // extra height added above the face bbox (hair)
export const FACE_CROP_MARGIN_BOTTOM = 0.6; // extra height added below (chin/shoulders)
export const FACE_CROP_SMOOTHING = 0.2; // EMA factor per detection tick (0-1, higher = snappier)
export const FACE_CROP_DEAD_ZONE = 0.05; // ignore recenters smaller than this fraction of width
export const FACE_CROP_HOLD_MS = 1750; // keep last known box this long after losing the face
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
  constructor(sourceTrack) {
    this._source = new MediaStream([sourceTrack]);
    this._video = document.createElement("video");
    this._video.muted = true;
    this._video.playsInline = true;
    this._video.srcObject = this._source;
    this._canvas = document.createElement("canvas");
    this._canvas.width = FACE_CROP_OUTPUT_WIDTH;
    this._canvas.height = Math.round(FACE_CROP_OUTPUT_WIDTH / FACE_CROP_TARGET_RATIO);
    this._ctx = this._canvas.getContext("2d", { alpha: false });
    this._box = null; // smoothed {x, y, w, h} in source pixels, target-ratio shaped
    this._lastSeenAt = 0;
    this._stopped = false;
    this._raf = null;
    this._lastDetectAt = 0;
    this._ready = this._video.play().catch(() => {});
    loadDetector()
      .then((detector) => {
        this._detector = detector;
      })
      .catch(() => {
        // No model: _drawFrame()'s fallback (static center crop) keeps working regardless.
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
    if (this._detector && now - this._lastDetectAt >= 1000 / FACE_CROP_DETECT_FPS) {
      this._lastDetectAt = now;
      try {
        const result = this._detector.detectForVideo(this._video, now);
        const face = result?.detections?.[0]?.boundingBox;
        if (face) this._updateBox(face);
      } catch {
        // Transient detector errors: keep the last smoothed box / fallback crop.
      }
    }
    this._drawFrame();
  }

  _updateBox(face) {
    const vw = this._video.videoWidth;
    const vh = this._video.videoHeight;
    const mx = face.width * FACE_CROP_MARGIN_X;
    let x = face.originX - mx / 2;
    let y = face.originY - face.height * FACE_CROP_MARGIN_TOP;
    let w = face.width + mx;
    let h = face.height * (1 + FACE_CROP_MARGIN_TOP + FACE_CROP_MARGIN_BOTTOM);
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

    this._lastSeenAt = performance.now();
    if (!this._box) {
      this._box = { x, y, w, h };
      return;
    }
    // Dead zone: ignore a recenter smaller than a few % of width (avoids micro-jitter), but
    // always let the EMA refine size.
    const dx = x - this._box.x;
    const dy = y - this._box.y;
    const moved = Math.hypot(dx, dy) > FACE_CROP_DEAD_ZONE * vw;
    const s = FACE_CROP_SMOOTHING;
    this._box = {
      x: moved ? this._box.x + dx * s : this._box.x,
      y: moved ? this._box.y + dy * s : this._box.y,
      w: this._box.w + (w - this._box.w) * s,
      h: this._box.h + (h - this._box.h) * s,
    };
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
    return { x: (vw - w) / 2, y: (vh - h) / 2, w, h };
  }

  _drawFrame() {
    const lostFace = performance.now() - this._lastSeenAt > FACE_CROP_HOLD_MS;
    const box = this._box && !lostFace ? this._box : this._box ? this._box : this._fallbackBox();
    // After the hold window, drift the box back toward a neutral center crop instead of
    // snapping, by blending it toward the fallback box each frame.
    if (this._box && lostFace) {
      const target = this._fallbackBox();
      const s = FACE_CROP_SMOOTHING / 2;
      this._box = {
        x: this._box.x + (target.x - this._box.x) * s,
        y: this._box.y + (target.y - this._box.y) * s,
        w: this._box.w + (target.w - this._box.w) * s,
        h: this._box.h + (target.h - this._box.h) * s,
      };
    }
    const { x, y, w, h } = box;
    this._ctx.drawImage(this._video, x, y, w, h, 0, 0, this._canvas.width, this._canvas.height);
  }

  stop() {
    if (this._stopped) return;
    this._stopped = true;
    if (this._raf) cancelAnimationFrame(this._raf);
    this._video.pause();
    this._video.srcObject = null;
    this._outTrack.stop();
  }
}
