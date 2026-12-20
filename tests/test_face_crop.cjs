const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

let now = 0;
const context = vm.createContext({ performance: { now: () => now }, URL, console });
const filename = path.join(__dirname, "..", "custom_components", "toctoc", "www", "face-crop.js");
const source = fs.readFileSync(filename, "utf8");
const moduleUnderTest = new vm.SourceTextModule(source, {
  context, initializeImportMeta: (meta) => { meta.url = "https://example.test/face-crop.js"; },
});

async function load() {
  await moduleUnderTest.link(() => new vm.SyntheticModule(
    ["FaceDetector", "FilesetResolver"], function () {
      this.setExport("FaceDetector", { createFromOptions: async () => ({ detectForVideo: () => ({ detections: [] }) }) });
      this.setExport("FilesetResolver", { forVisionTasks: async () => ({}) });
    }, { context },
  ));
  await moduleUnderTest.evaluate();
  return moduleUnderTest.namespace.FaceCropTrack;
}

function tracker(FaceCropTrack, debug = false) {
  const calls = [];
  let dash = [];
  let points = [];
  const stack = [];
  const ctx = {
    drawImage: (...args) => calls.push(["image", ...args]),
    strokeRect(...args) {
      calls.push(["rect", ...args, this.strokeStyle, [...dash], this.lineWidth]);
    },
    save() { stack.push({ strokeStyle: this.strokeStyle, lineWidth: this.lineWidth, dash }); },
    restore() {
      const saved = stack.pop();
      this.strokeStyle = saved.strokeStyle;
      this.lineWidth = saved.lineWidth;
      dash = saved.dash;
    },
    setLineDash(value) { dash = [...value]; },
    beginPath() { points = []; },
    moveTo(...args) { points.push(["move", ...args]); },
    lineTo(...args) { points.push(["line", ...args]); },
    stroke() {
      calls.push(["path", this.strokeStyle, [...dash], [...points], this.lineWidth]);
    },
  };
  const crop = Object.create(FaceCropTrack.prototype);
  Object.assign(crop, {
    _video: { videoWidth: 1000, videoHeight: 800, readyState: 2 },
    _canvas: { width: 480, height: 480 }, _ctx: ctx,
    _box: { x: 500, y: 400, w: 400 }, _target: null,
    _velocity: { x: 0, y: 0, w: 0 }, _lastSeenAt: 0, _face: null, _debug: debug,
    _faces: [], _trackedFace: null, _candidateFace: null,
    _zoomWidths: [],
  });
  return { crop, calls };
}

test("face tracking stays smooth, converges quickly and remains inside the frame", async () => {
  const FaceCropTrack = await load();
  const { crop, calls } = tracker(FaceCropTrack);
  crop._target = { x: 700, y: 400, w: 400 };
  crop._lastSeenAt = 100;
  let previous = crop._box.x;
  for (let i = 1; i <= 12; i++) {
    crop._drawFrame(100 + i * 1000 / 30, 1 / 30);
    assert.ok(crop._box.x >= previous && crop._box.x <= 700);
    previous = crop._box.x;
  }
  assert.ok(crop._box.x > 690, `slow convergence: ${crop._box.x}`);
  crop._target = { x: 1200, y: -100, w: 700 };
  for (let i = 0; i < 60; i++) crop._drawFrame(500 + i * 10, 1 / 60);
  for (const [, , x, y, w, h] of calls) {
    assert.ok(x >= -1e-8 && y >= -1e-8 && x + w <= 1000 + 1e-8 && y + h <= 800 + 1e-8);
    assert.ok(Math.abs(w / h - 1) < 1e-8);
  }
});

test("small detector jitter is ignored but larger motion updates the target", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  now = 100;
  crop._updateBox({ originX: 400, originY: 250, width: 100, height: 120 });
  const first = crop._target.x;
  crop._updateBox({ originX: 401, originY: 250, width: 100, height: 120 });
  assert.equal(crop._target.x, first);
  crop._updateBox({ originX: 410, originY: 250, width: 100, height: 120 });
  assert.ok(crop._target.x > first);
});

test("zoom ignores small size noise but follows accumulated changes in both directions", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const face = (scale, offset = 0) => ({
    originX: 450 - 50 * scale + offset, originY: 310 - 60 * scale,
    width: 100 * scale, height: 120 * scale,
  });
  now = 100;
  crop._updateBox(face(1));
  const initialWidth = crop._target.w;
  const initialX = crop._target.x;
  crop._updateBox(face(1.01, 20));
  assert.equal(crop._target.w, initialWidth);
  assert.ok(crop._target.x > initialX);
  crop._updateBox(face(1.025, 20));
  assert.equal(crop._target.w, initialWidth);
  for (let i = 0; i < 6; i++) crop._updateBox(face(1.12, 20));
  assert.ok(crop._target.w > initialWidth);
  for (let i = 0; i < 6; i++) crop._updateBox(face(1, 20));
  assert.ok(Math.abs(crop._target.w - initialWidth) < 1e-8);
});

test("zoom averages both padded face dimensions while preserving the position calculation", () => {
  for (const [width, height] of [[100, 120], [160, 120], [100, 180]]) {
    const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
    now = 100;
    crop._updateBox({ originX: 400, originY: 250, width, height });
    const expected = (width * 1.3 + height * 1.8) / 2;
    assert.ok(Math.abs(crop._target.w - expected) < 1e-8);
    assert.equal(crop._target.x, 400 + width / 2);
    assert.equal(crop._target.y, 250 + height / 2);
  }
});

test("zoom uses available startup samples then slides over exactly the latest six measurements", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const widths = [];
  for (const side of [100, 200, 300, 400, 500, 600, 700]) {
    now += 1000 / 12;
    crop._updateBox({ originX: 300, originY: 200, width: side / 1.3, height: side / 1.8 });
    widths.push(side);
    const window = widths.slice(-6);
    const expected = window.reduce((sum, value) => sum + value, 0) / window.length;
    assert.ok(Math.abs(crop._target.w - expected) < 1e-8);
  }
});

test("zoom dead zone evaluates the moving average rather than each noisy raw measurement", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const update = (side) => {
    now += 1000 / 12;
    crop._updateBox({ originX: 400, originY: 250, width: side / 1.3, height: side / 1.8 });
  };
  for (let i = 0; i < 6; i++) update(100);
  update(112);
  assert.ok(Math.abs(crop._target.w - 100) < 1e-8);
  update(112);
  assert.ok(Math.abs(crop._target.w - 104) < 1e-8);
  update(112);
  assert.ok(Math.abs(crop._target.w - 104) < 1e-8);
});

test("zoom history resets after a confirmed face switch or a prolonged detection absence", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const first = { originX: 200, originY: 350, width: 100, height: 100 };
  const next = { originX: 420, originY: 300, width: 160, height: 160 };
  crop._selectFace([first], 0);
  now = 100;
  for (let i = 0; i < 6; i++) crop._updateBox(first);
  for (let time = 100; time <= 1100; time += 100) crop._selectFace([first, next], time);
  now = 1100;
  crop._updateBox(next);
  assert.ok(Math.abs(crop._target.w - 248) < 1e-8);
  now += 1751;
  crop._updateBox(first);
  assert.ok(Math.abs(crop._target.w - 155) < 1e-8);
});

test("zoom converges more slowly than position while still reaching its target", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  crop._box = { x: 300, y: 400, w: 200 };
  crop._target = { x: 500, y: 400, w: 400 };
  crop._lastSeenAt = 100;
  for (let frame = 1; frame <= 21; frame++) {
    crop._drawFrame(100 + frame * 1000 / 30, 1 / 30);
    if (frame === 11) {
      assert.ok(crop._box.x > 490);
      assert.ok(crop._box.w < 390);
    }
  }
  assert.ok(crop._box.w > 390);
});

test("lost face returns to the center after hold; debug overlays are optional", () => {
  const FaceCropTrack = moduleUnderTest.namespace.FaceCropTrack;
  const { crop, calls } = tracker(FaceCropTrack, true);
  crop._box = { x: 600, y: 400, w: 400 };
  crop._target = { x: 600, y: 400, w: 400 };
  crop._lastSeenAt = 100;
  crop._face = { originX: 550, originY: 350, width: 100, height: 100 };
  crop._drawFrame(2000, 1 / 30);
  assert.ok(crop._box.x < 600);
  assert.equal(calls.filter(([kind]) => kind === "rect").length, 3);
  const arrows = calls.filter(([kind, color]) => kind === "path" && color === "#ff0000");
  assert.equal(arrows.length, 1);
  assert.deepEqual(arrows[0][2], []);
  assert.equal(arrows[0][4], 3);
  const overlays = calls.filter(([kind]) => kind !== "image");
  crop._debug = false;
  crop._drawFrame(2033, 1 / 30);
  assert.deepEqual(calls.filter(([kind]) => kind !== "image"), overlays);
});

test("debug draws a dashed blue face with solid corners below the white framing diagram", () => {
  const { crop, calls } = tracker(moduleUnderTest.namespace.FaceCropTrack, true);
  crop._face = { originX: 350, originY: 250, width: 100, height: 100 };
  crop._frameVelocity = { x: 0, y: 0 };
  crop._drawDebug(300, 200, 400, 400);
  assert.deepEqual(calls[0], ["rect", 62.5, 62.5, 115, 115, "#0000ff", [8, 6], 5]);
  assert.deepEqual(calls[1], ["path", "#0000ff", [], [
    ["move", 78.5, 62.5], ["line", 62.5, 62.5], ["line", 62.5, 78.5],
    ["move", 161.5, 62.5], ["line", 177.5, 62.5], ["line", 177.5, 78.5],
    ["move", 78.5, 177.5], ["line", 62.5, 177.5], ["line", 62.5, 161.5],
    ["move", 161.5, 177.5], ["line", 177.5, 177.5], ["line", 177.5, 161.5],
  ], 5]);
  const [outer, inner] = calls.slice(2);
  assert.equal(outer[5], "white");
  assert.equal(inner[5], "white");
  assert.deepEqual(outer[6], []);
  assert.deepEqual(inner[6], []);
  assert.equal(outer[7], 3);
  assert.equal(inner[7], 3);
  assert.equal(outer[1], 12);
  assert.equal(outer[3], 456);
  assert.ok(Math.abs(outer[3] / outer[4] - 1000 / 800) < 1e-8);
  assert.ok(Math.abs(inner[1] - (outer[1] + 300 * 0.456)) < 1e-8);
  assert.ok(Math.abs(inner[2] - (outer[2] + 200 * 0.456)) < 1e-8);
  assert.equal(inner[3], inner[4]);
  assert.ok(Math.abs(inner[3] / outer[3] - 400 / 1000) < 1e-8);
  assert.equal(crop._ctx.strokeStyle, undefined);
});

test("blue stroke remains inside very small detected face bounds", () => {
  const { crop, calls } = tracker(moduleUnderTest.namespace.FaceCropTrack, true);
  crop._face = { originX: 350, originY: 250, width: 2, height: 3 };
  crop._frameVelocity = { x: 0, y: 0 };
  crop._drawDebug(300, 200, 400, 400);
  const [, x, y, w, h, color, , thickness] = calls[0];
  assert.equal(color, "#0000ff");
  assert.ok(w >= 0 && h >= 0);
  assert.ok(Math.abs(x - thickness / 2 - 60) < 1e-8);
  assert.ok(Math.abs(y - thickness / 2 - 60) < 1e-8);
  assert.ok(Math.abs(x + w + thickness / 2 - 62.4) < 1e-8);
  assert.ok(Math.abs(y + h + thickness / 2 - 63.6) < 1e-8);
});

test("debug framing respects portrait and landscape source bounds even without a face", () => {
  for (const [vw, vh] of [[1000, 800], [800, 1000]]) {
    for (const edge of [0, 1]) {
      const { crop, calls } = tracker(moduleUnderTest.namespace.FaceCropTrack, true);
      crop._video.videoWidth = vw;
      crop._video.videoHeight = vh;
      crop._frameVelocity = { x: 0, y: 0 };
      crop._drawDebug(edge * (vw - 400), edge * (vh - 400), 400, 400);
      assert.equal(calls.length, 2);
      const [outer, inner] = calls;
      assert.ok(Math.abs(outer[3] / outer[4] - vw / vh) < 1e-8);
      assert.ok(outer[1] >= 12 && outer[2] >= 12);
      assert.ok(outer[1] + outer[3] <= 468 && outer[2] + outer[4] <= 468);
      assert.equal(Math.max(outer[3], outer[4]), 456);
      assert.equal(inner[3], inner[4]);
      for (const axis of [1, 2]) {
        const expected = edge ? outer[axis] + outer[axis + 2] - inner[axis + 2] : outer[axis];
        assert.ok(Math.abs(inner[axis] - expected) < 1e-8);
      }
    }
  }
});

test("detection is capped at 12 fps while drawing continues between detections", () => {
  const { crop, calls } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  let detections = 0;
  context.requestAnimationFrame = () => 1;
  Object.assign(crop, {
    _stopped: false, _lastDetectAt: 0, _lastFrameAt: null,
    _detector: { detectForVideo() { detections++; return { detections: [] }; } },
  });
  for (let frame = 0; frame <= 60; frame++) {
    now = frame * 1000 / 60;
    crop._loop();
  }
  assert.ok(detections >= 9 && detections <= 12, `detection count: ${detections}`);
  assert.equal(calls.filter(([kind]) => kind === "image").length, 61);
});

test("initial face selection uses the full camera center, not detection order or crop center", () => {
  const center = { originX: 440, originY: 340, width: 120, height: 120 };
  const side = { originX: 100, originY: 350, width: 100, height: 100 };
  const vertical = { originX: 450, originY: 50, width: 100, height: 100 };
  for (const faces of [[side, vertical, center], [center, side, vertical]]) {
    const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
    crop._box.x = 150;
    assert.equal(crop._selectFace(faces, 0), center);
  }
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  assert.equal(crop._selectFace([], 0), null);
  assert.equal(crop._selectFace([side], 100), side);
});

test("a moving challenger must stay closest for a full second before replacing the tracked face", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const first = { originX: 300, originY: 350, width: 100, height: 100 };
  assert.equal(crop._selectFace([first], 0), first);
  let challenger;
  for (const time of [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1099, 1100]) {
    const current = { ...first, originX: 300 + time / 1000 };
    challenger = { originX: 450 + time / 1000, originY: 350, width: 100, height: 100 };
    const faces = time % 200 === 0 ? [challenger, current] : [current, challenger];
    assert.equal(crop._selectFace(faces, time), time < 1100 ? current : challenger);
  }
  assert.equal(crop._trackedFace, challenger);
});

test("candidate interruptions, replacement and detection stalls reset the confirmation timer", () => {
  const first = { originX: 200, originY: 350, width: 100, height: 100 };
  const challenger = { originX: 450, originY: 300, width: 100, height: 100 };
  const replacement = { originX: 450, originY: 450, width: 100, height: 100 };
  for (const interruption of ["less-central", "missing", "replacement", "stall"]) {
    const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
    crop._selectFace([first], 0);
    for (let time = 100; time <= 600; time += 100) {
      assert.equal(crop._selectFace([first, challenger], time), first);
    }
    let next = challenger;
    if (interruption === "less-central") crop._selectFace([first, { ...challenger, originX: 900 }], 700);
    if (interruption === "missing") crop._selectFace([], 700);
    if (interruption === "replacement") next = replacement;
    const restart = interruption === "stall" ? 1000 : 800;
    assert.equal(crop._selectFace([first, next], restart), first);
    for (let time = restart + 100; time < restart + 1000; time += 100) {
      assert.equal(crop._selectFace([first, next], time), first);
    }
    assert.equal(crop._selectFace([first, next], restart + 999), first);
    assert.equal(crop._selectFace([first, next], restart + 1000), next);
  }
});

test("equal-distance faces retain the tracked face and missing targets require confirmation", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const first = { originX: 300, originY: 350, width: 100, height: 100 };
  const equal = { originX: 600, originY: 350, width: 100, height: 100 };
  assert.equal(crop._selectFace([first, equal], 0), first);
  assert.equal(crop._selectFace([equal, first], 100), first);
  for (let time = 200; time < 1200; time += 100) {
    assert.equal(crop._selectFace([equal], time), null);
  }
  assert.equal(crop._selectFace([equal], 1199), null);
  assert.equal(crop._selectFace([equal], 1200), equal);
  assert.equal(crop._selectFace([], 1300), null);
  assert.equal(crop._candidateFace, null);
});

test("detection drives the selected crop and resets pending changes after errors", () => {
  const { crop } = tracker(moduleUnderTest.namespace.FaceCropTrack);
  const side = { originX: 100, originY: 350, width: 100, height: 100 };
  const center = { originX: 450, originY: 350, width: 100, height: 100 };
  context.requestAnimationFrame = () => 1;
  crop._lastDetectAt = 0;
  crop._lastFrameAt = null;
  crop._detector = { detectForVideo: () => ({ detections: [
    { boundingBox: side }, { boundingBox: center },
  ] }) };
  now = 100;
  crop._loop();
  assert.equal(crop._face, center);
  assert.equal(crop._target.x, 500);
  assert.equal(crop._target.y, 400);
  crop._candidateFace = { face: side, since: 100, lastSeenAt: 100 };
  crop._detector.detectForVideo = () => { throw new Error("detector failed"); };
  const warnings = [];
  context.console = { warn: (...args) => warnings.push(args) };
  try {
    now = 200;
    crop._loop();
  } finally {
    context.console = console;
  }
  assert.equal(warnings.length, 1);
  assert.equal(crop._face, null);
  assert.equal(crop._faces.length, 0);
  assert.equal(crop._candidateFace, null);
});

test("debug colors other faces green, including a pending challenger, and swaps colors on selection", () => {
  const { crop, calls } = tracker(moduleUnderTest.namespace.FaceCropTrack, true);
  const first = { originX: 300, originY: 350, width: 100, height: 100 };
  const challenger = { originX: 450, originY: 350, width: 100, height: 100 };
  crop._face = crop._selectFace([first], 0);
  crop._faces = [first, challenger];
  crop._face = crop._selectFace(crop._faces, 100);
  crop._frameVelocity = { x: 0, y: 0 };
  crop._drawDebug(300, 200, 400, 400);
  assert.deepEqual(calls[0], ["rect", 180, 180, 120, 120, "#00ff00", [8, 6], 3]);
  assert.equal(calls[1][5], "#0000ff");
  assert.equal(calls[calls.length - 1][5], "white");
  for (let time = 200; time <= 1100; time += 100) crop._face = crop._selectFace(crop._faces, time);
  calls.length = 0;
  crop._drawDebug(300, 200, 400, 400);
  assert.deepEqual(calls[0], ["rect", 0, 180, 120, 120, "#00ff00", [8, 6], 3]);
  assert.equal(calls[1][1], 182.5);
  assert.equal(calls[1][5], "#0000ff");
  calls.length = 0;
  crop._drawFrame(1100, 0);
  assert.equal(calls.filter(([kind, , , , , color]) => kind === "rect" && color === "#00ff00").length, 1);
  calls.length = 0;
  crop._debug = false;
  crop._drawFrame(1100, 0);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "image");
});

function startupCamera() {
  const calls = [];
  let timer;
  let frame;
  const video = { videoWidth: 1000, videoHeight: 800, readyState: 2, play: async () => {}, pause() {} };
  const output = { stop() {} };
  const canvas = {
    width: 0, height: 0,
    getContext: () => ({ drawImage: (...args) => calls.push(args) }),
    captureStream: () => ({ getVideoTracks: () => [output] }),
  };
  context.MediaStream = class { constructor(tracks) { this.tracks = tracks; } };
  context.document = { createElement: (type) => type === "video" ? video : canvas };
  context.setTimeout = (callback, delay) => { assert.equal(delay, 1500); timer = callback; return 1; };
  context.clearTimeout = () => {};
  context.requestAnimationFrame = (callback) => { frame = callback; return 1; };
  context.cancelAnimationFrame = () => {};
  const sourceTrack = { addEventListener() {} };
  const crop = new moduleUnderTest.namespace.FaceCropTrack(sourceTrack);
  return { crop, calls, video, canvas, fireTimeout: () => timer(), nextFrame: () => frame() };
}

test("first detected face is drawn at its final position and zoom before readiness", async () => {
  now = 100;
  const { crop, calls, canvas, nextFrame } = startupCamera();
  assert.equal(canvas.width, 480);
  assert.equal(canvas.height, 480);
  assert.equal(calls.length, 0);
  crop._detector = { detectForVideo: () => ({
    detections: [{ boundingBox: { originX: 600, originY: 250, width: 100, height: 120 } }],
  }) };
  now = 200;
  nextFrame();
  await crop.ready;
  assert.equal(calls.length, 1);
  assert.equal(crop._box.x, crop._target.x);
  assert.equal(crop._box.y, crop._target.y);
  assert.equal(crop._box.w, crop._target.w);
  assert.equal(crop._velocity.w, 0);
  crop.stop();
});

test("startup timeout draws a centered fallback and later faces do not snap", async () => {
  now = 100;
  const { crop, calls, fireTimeout, nextFrame } = startupCamera();
  assert.equal(calls.length, 0);
  now = 1600;
  fireTimeout();
  await crop.ready;
  assert.equal(calls.length, 1);
  assert.equal(crop._box.w, 800);
  crop._detector = { detectForVideo: () => ({
    detections: [{ boundingBox: { originX: 600, originY: 250, width: 100, height: 120 } }],
  }) };
  now = 1633;
  nextFrame();
  assert.ok(crop._box.w > crop._target.w);
  crop.stop();
});

test("stopping or receiving no camera frames rejects pending startup", async () => {
  const stopped = startupCamera();
  stopped.crop.stop();
  await assert.rejects(stopped.crop.ready, /arrêté/);
  const missing = startupCamera();
  missing.video.readyState = 0;
  missing.fireTimeout();
  await assert.rejects(missing.crop.ready, /ne fournit pas/);
  missing.crop.stop();
});

test("LiveKit processor prepares each newly acquired camera track", async () => {
  const harness = startupCamera();
  harness.crop.stop();
  await assert.rejects(harness.crop.ready, /arrêté/);
  const processor = new moduleUnderTest.namespace.FaceCropProcessor();
  const track = { addEventListener() {} };
  for (let i = 0; i < 2; i++) {
    now = 200 + i * 200;
    const preparing = i === 0 ? processor.init({ track }) : processor.restart({ track });
    const crop = processor._crop;
    crop._detector = { detectForVideo: () => ({
      detections: [{ boundingBox: { originX: 450, originY: 250, width: 100, height: 120 } }],
    }) };
    now += 100;
    harness.nextFrame();
    await preparing;
    assert.equal(processor.processedTrack, crop.track);
    assert.equal(crop._box.w, crop._target.w);
    if (i === 0) {
      processor.stop();
      assert.equal(processor.processedTrack, crop.track);
    }
  }
  await processor.destroy();
  assert.equal(processor.processedTrack, undefined);
});

test("ringing and connecting show the preview until the call video arrives", async () => {
  const previewVideo = {};
  const callVideo = {};
  const info = { id: "door", name: "Door", state: "idle", video: true, participants: [] };
  const app = {
    intercoms: new Map([[info.id, info]]),
    previews: new Map([[info.id, { video: previewVideo }]]),
    session: null,
    alerting: () => [],
  };
  const frontendContext = vm.createContext({
    testTocToc: app, window: { matchMedia: () => ({ matches: false }) },
    navigator: { userAgent: "" }, URL, EventTarget, console,
    HTMLElement: class {}, customElements: { define() {} },
  });
  const file = path.join(__dirname, "..", "custom_components", "toctoc", "www", "toctoc.js");
  const frontendSource = fs.readFileSync(file, "utf8").replace(
    "const toctoc = new TocToc();", "const toctoc = globalThis.testTocToc; export { TocTocView };",
  );
  const frontend = new vm.SourceTextModule(frontendSource, {
    context: frontendContext, initializeImportMeta: (meta) => { meta.url = "https://example.test/toctoc.js"; },
  });
  await frontend.link(() => { throw new Error("Unexpected import"); });
  await frontend.evaluate();
  const view = Object.create(frontend.namespace.TocTocView.prototype);
  Object.assign(view, {
    isConnected: true, _id: info.id, _live: false, _videoReady: true,
    $: {
      name: {}, badge: {}, status: {}, detail: {}, error: {}, camera: {}, placeholder: {},
      video: { classList: { toggle() {} } },
    },
    _showVideo(track) { this.shownVideo = track; },
    _showSelfView() {}, _showCamera() {}, _button() {}, _trimButtons() {},
  });

  view.render();
  assert.equal(view.shownVideo, null, "standby preview is hidden until requested");
  view._live = true;
  view.render();
  assert.equal(view.shownVideo, previewVideo, "requested standby preview is shown");
  view._live = false;
  info.state = "ringing";
  view.render();
  assert.equal(view.shownVideo, previewVideo, "ringing shows the preview automatically");
  info.state = "in_call";
  view.render();
  assert.equal(view.shownVideo, previewVideo, "an ongoing call shows the preview before joining");
  app.session = { id: info.id, status: "connexion", video: null };
  view.render();
  assert.equal(view.shownVideo, previewVideo, "preview remains visible while connecting");
  app.session.video = callVideo;
  view.render();
  assert.equal(view.shownVideo, callVideo, "call video takes priority when available");
  app.session = null;
  info.state = "idle";
  view.render();
  assert.equal(view.shownVideo, null, "preview is hidden again after the call");
});

test("call and preview camera tracking respects each intercom's device options", async () => {
  let mobile = false;
  const events = [];
  const win = {
    matchMedia: () => ({ matches: mobile }),
    LivekitClient: { Track: { Source: { Camera: "camera" } } },
  };
  const frontendContext = vm.createContext({
    window: win, navigator: { userAgent: "" }, URL, EventTarget,
    HTMLElement: class {}, customElements: { define() {} }, console,
    localStorage: { getItem: () => null, setItem() {} },
  });
  const file = path.join(__dirname, "..", "custom_components", "toctoc", "www", "toctoc.js");
  const frontendSource = fs.readFileSync(file, "utf8").replace(
    "const toctoc = new TocToc();", "export { TocToc, TocTocView };",
  );
  const processorModule = new vm.SyntheticModule(["FaceCropProcessor"], function () {
    this.setExport("FaceCropProcessor", class {
      constructor(options) { this.debug = options.debug; }
      stop() {}
    });
  }, { context: frontendContext });
  await processorModule.link(() => {});
  await processorModule.evaluate();
  const frontend = new vm.SourceTextModule(frontendSource, {
    context: frontendContext, initializeImportMeta: (meta) => { meta.url = "https://example.test/toctoc.js"; },
    importModuleDynamically: async () => processorModule,
  });
  await frontend.link(() => { throw new Error("Unexpected import"); });
  await frontend.evaluate();
  const app = Object.create(frontend.namespace.TocToc.prototype);
  app.intercoms = new Map([
    ["default", {}],
    ["other", { face_tracking_mobile: false, face_tracking_pc: true, face_tracking_debug: true }],
    ["disabled", { face_tracking_pc: false }],
  ]);
  win.LivekitClient.createLocalVideoTrack = async () => ({
    setProcessor: async (processor) => events.push(["prepared", processor.debug]),
    stop() {},
  });
  const room = { localParticipant: {
    getTrackPublication: () => null,
    setTrackEnabled: async () => { events.push(["raw"]); return { videoTrack: {} }; },
    publishTrack: async () => events.push(["published"]),
  } };
  for (const [id, onPhone] of [["default", true], ["default", false], ["other", true], ["other", false], ["disabled", false]]) {
    mobile = onPhone;
    await app._enableCamera({ id, camWanted: true, lk: room }, room);
  }
  assert.deepEqual(events, [["prepared", false], ["published"], ["prepared", false], ["published"], ["raw"], ["prepared", true], ["published"], ["raw"]]);

  let release;
  let ready;
  const started = new Promise((resolve) => { ready = resolve; });
  let stopped = 0;
  win.LivekitClient.createLocalVideoTrack = async () => ({
    setProcessor: () => { ready(); return new Promise((resolve) => { release = resolve; }); },
    stop: () => { stopped++; },
  });
  mobile = true;
  const pending = { id: "default", camWanted: true, lk: room };
  const before = events.length;
  const operation = app._enableCamera(pending, room);
  await started;
  pending.camWanted = false;
  app._stopFaceCrop(pending);
  release();
  await operation;
  assert.ok(stopped > 0);
  assert.equal(events.length, before, "cancelled camera must not be published");

  const steps = [];
  const processor = { name: "toctoc-face-crop", debug: false, stop() {} };
  const existingTrack = {
    getProcessor: () => processor,
    restartTrack: async () => { steps.push(["restart", processor.debug]); },
    stop() {},
  };
  const existing = {
    track: existingTrack, videoTrack: existingTrack, isMuted: true,
    unmute: async () => { steps.push(["unmute"]); },
  };
  const existingRoom = { localParticipant: { getTrackPublication: () => existing } };
  mobile = false;
  const resumed = { id: "other", camWanted: true, lk: existingRoom };
  await app._enableCamera(resumed, existingRoom);
  assert.deepEqual(steps, [["restart", true], ["unmute"]]);
  assert.equal(resumed.selfVideo, existingTrack);

  const view = Object.create(frontend.namespace.TocTocView.prototype);
  const selfview = { style: {}, _track: null };
  view.$ = {
    selfview,
    selfviewVideo: { classList: { toggle() {} } },
    selfviewIcon: { setAttribute() {} },
  };
  mobile = true;
  view._showSelfView(true, null, false, undefined, undefined, true);
  assert.equal(selfview.style.aspectRatio, "1 / 1");
  view._showSelfView(true, null, false, undefined, undefined, false);
  assert.equal(selfview.style.aspectRatio, "4 / 5");
  mobile = false;
  view._showSelfView(true, null, false, undefined, undefined, true);
  assert.equal(selfview.style.aspectRatio, "1 / 1");
  view._showSelfView(true, null, false, undefined, undefined, false);
  assert.equal(selfview.style.aspectRatio, "4 / 3");

  app.previews = new Map();
  app.intercoms.set("other", { room: "room" });
  app._connectPreview = () => {};
  app._openPreview("other");
  assert.equal(app.previews.get("other").id, "other");
});
