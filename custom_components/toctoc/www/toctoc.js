// TocToc: call window on every HA page, Interphone card and Interphone panel.
// Loaded by the integration on every page (extra module) and by the panel.

const STATIC_URL = new URL(".", import.meta.url).href;
const PANEL_PATH = "/toctoc";
const ANSWER_QUERY = "repondre";
const RING_KEY = "toctoc.sonnerie";
const DISMISSED_KEY = "toctoc.ignores";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const getHass = () => document.querySelector("home-assistant")?.hass;
const hhmm = (iso) =>
  iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";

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
    this.sounds = new Sounds();
    this.dismissed = JSON.parse(sessionStorage.getItem(DISMISSED_KEY) || "[]");
    this.audioBox = document.createElement("div");
    this.audioBox.hidden = true;
    this.window = document.createElement("toctoc-window");
    this._start();
  }

  get ringHere() {
    return localStorage.getItem(RING_KEY) !== "non";
  }

  set ringHere(value) {
    localStorage.setItem(RING_KEY, value ? "oui" : "non");
    this._update();
  }

  async _start() {
    const hass = await waitHass();
    document.body.append(this.audioBox, this.window);
    window.addEventListener("location-changed", () => this._onLocation());
    window.addEventListener("popstate", () => this._onLocation());
    this._onLocation();
    try {
      await hass.connection.subscribeMessage((msg) => this._onIntercoms(msg.intercoms), {
        type: "toctoc/subscribe",
      });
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
      if (!info || info.state === "idle" || (session.room && info.room !== session.room)) {
        this.leave(false);
      }
    }
    this._answerPending();
    this._update();
  }

  isDismissed(info) {
    return !!info.room && this.dismissed.includes(info.room);
  }

  // Intercoms this device rings for, in configuration order.
  alerting() {
    if (!this.ringHere) return [];
    return [...this.intercoms.values()].filter(
      (info) => info.state !== "idle" && !this.isDismissed(info) && this.session?.id !== info.id
    );
  }

  dismiss(id) {
    const info = this.intercoms.get(id);
    if (info?.room) {
      this.dismissed = [...this.dismissed.filter((room) => room !== info.room), info.room].slice(-20);
      sessionStorage.setItem(DISMISSED_KEY, JSON.stringify(this.dismissed));
    }
    if (this.summary?.id === id) this.summary = null;
    this.shown.delete(id);
    this._update();
  }

  closeSummary() {
    this.summary = null;
    this._update();
  }

  async join(id) {
    if (this.session?.id === id) return;
    if (this.session) await this.leave(false);
    const info = this.intercoms.get(id);
    if (!info || info.state === "idle") return;
    const session = {
      id,
      room: info.room,
      status: "connexion",
      error: null,
      micOn: false,
      micError: null,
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
      const room = new LK.Room({ adaptiveStream: true, dynacast: true });
      session.lk = room;
      session.room = access.room;
      room
        .on(LK.RoomEvent.TrackSubscribed, (track) => {
          if (track.kind === "video") {
            session.video = track;
          } else if (track.kind === "audio") {
            this.audioBox.append(track.attach());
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
    session?.video?.detach();
    this.audioBox.replaceChildren();
    this._update();
  }

  async toggleMic() {
    const session = this.session;
    if (!session?.lk) return;
    try {
      await session.lk.localParticipant.setMicrophoneEnabled(!session.micOn);
      session.micOn = !session.micOn;
    } catch (err) {
      session.micError = "Micro refusé ou indisponible : vous écoutez sans parler.";
    }
    this._update();
  }

  async startAudio() {
    const session = this.session;
    if (!session?.lk) return;
    await session.lk.startAudio();
    session.audioBlocked = !session.lk.canPlaybackAudio;
    this._update();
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
  .media video { width: 100%; height: 100%; object-fit: contain; }
  .media .camera { width: 100%; }
  .media .placeholder { color: #888; --mdc-icon-size: 64px; }
  .status { margin-top: 8px; font-weight: 500; }
  .detail { color: var(--secondary-text-color); font-size: 0.9em; margin-top: 2px; }
  .detail.error { color: var(--error-color, #db4437); }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .actions:empty { display: none; }
  button { flex: 1 1 auto; display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 44px; padding: 0 16px; border: none; border-radius: 22px; font: inherit; font-weight: 500; cursor: pointer; color: #fff; background: var(--primary-color, #03a9f4); }
  button.answer { background: var(--success-color, #43a047); }
  button.hangup { background: var(--error-color, #db4437); }
  button.neutral { background: var(--secondary-background-color, #e0e0e0); color: var(--primary-text-color, #212121); }
`;

const RESULTS = { manque: "manqué", termine: "terminé", annule: "annulé" };

// One intercom: live image, call state and buttons. Used by the window, the card and the panel.
class TocTocView extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = `
      <style>${VIEW_STYLE}</style>
      <div class="head"><span class="name"></span><span class="badge"></span></div>
      <div class="media">
        <video autoplay playsinline muted hidden></video>
        <div class="camera" hidden></div>
        <ha-icon class="placeholder" icon="mdi:doorbell-video"></ha-icon>
      </div>
      <div class="status"></div>
      <div class="detail"></div>
      <div class="detail error" hidden></div>
      <div class="actions"></div>`;
    const $ = (selector) => this.shadowRoot.querySelector(selector);
    this.$ = {
      name: $(".name"),
      badge: $(".badge"),
      video: $("video"),
      camera: $(".camera"),
      placeholder: $(".placeholder"),
      status: $(".status"),
      detail: $(".detail"),
      error: $(".detail.error"),
      actions: $(".actions"),
    };
    this._onChange = () => this.render();
    this.windowMode = false;
  }

  set intercomId(id) {
    if (id === this._id) return;
    this._id = id;
    this.render();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._cameraCard) this._cameraCard.hass = hass;
    this.render();
  }

  connectedCallback() {
    toctoc.addEventListener("change", this._onChange);
    if (this.windowMode) this._hassTimer = setInterval(() => (this.hass = getHass()), 5000);
    this.render();
  }

  disconnectedCallback() {
    toctoc.removeEventListener("change", this._onChange);
    clearInterval(this._hassTimer);
    this._showVideo(null);
  }

  _button(label, icon, cls, action) {
    const button = document.createElement("button");
    button.className = cls;
    button.innerHTML = `<ha-icon icon="${icon}"></ha-icon><span></span>`;
    button.querySelector("span").textContent = label;
    button.addEventListener("click", action);
    this.$.actions.append(button);
  }

  _showVideo(track) {
    const video = this.$.video;
    if (video._track === track) return;
    video._track?.detach(video);
    video._track = track;
    if (track) track.attach(video);
    video.hidden = !track;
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
    $.actions.replaceChildren();
    $.error.hidden = true;
    if (!info) {
      $.name.textContent = "Interphone";
      $.badge.textContent = "";
      $.status.textContent = "Interphone introuvable ou intégration non chargée.";
      $.detail.textContent = "";
      this._showVideo(null);
      return;
    }
    $.name.textContent = info.name;
    $.badge.className = `badge ${info.state}`;
    $.badge.textContent = { idle: "Au repos", ringing: "Sonne", in_call: "En communication" }[info.state];

    const video = session?.video ?? null;
    this._showVideo(video);
    this._showCamera(video ? null : info.camera);
    $.camera.hidden = !!video || !info.camera;
    $.placeholder.hidden = !!video || !!info.camera;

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
        $.detail.textContent = people;
        if (session.micError) {
          $.error.textContent = session.micError;
          $.error.hidden = false;
        }
      }
      if (session.audioBlocked) {
        this._button("Activer le son", "mdi:volume-high", "", () => toctoc.startAudio());
      }
      if (session.status === "connecte" && !session.micError) {
        this._button(
          session.micOn ? "Couper le micro" : "Ouvrir le micro",
          session.micOn ? "mdi:microphone-off" : "mdi:microphone",
          "neutral",
          () => toctoc.toggleMic()
        );
      }
      this._button(session.status === "erreur" ? "Fermer" : "Raccrocher", "mdi:phone-hangup", "hangup", () =>
        toctoc.leave()
      );
      return;
    }

    if (info.state === "ringing") {
      $.status.textContent = "On sonne !";
      $.detail.textContent = `Depuis ${hhmm(info.started)}`;
      this._button("Répondre", "mdi:phone", "answer", () => toctoc.join(info.id));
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
      if (summary && this.windowMode) {
        this._button("Fermer", "mdi:close", "neutral", () => toctoc.closeSummary());
      }
    }
    if (this.windowMode && info.state !== "idle") {
      this._button("Ignorer", "mdi:bell-off", "neutral", () => toctoc.dismiss(info.id));
    }
  }
}

// Floating call window added to every page.
class TocTocWindow extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = `
      <style>
        :host { position: fixed; right: 16px; bottom: 16px; z-index: 100; width: min(420px, calc(100vw - 32px));
          max-height: calc(100vh - 32px); overflow: auto; box-sizing: border-box; padding: 16px; border-radius: 16px;
          background: var(--card-background-color, #fff); color: var(--primary-text-color, #212121);
          box-shadow: 0 8px 32px rgba(0, 0, 0, 0.35); }
        :host([hidden]) { display: none; }
        @media (max-width: 600px) { :host { right: 8px; left: 8px; bottom: 8px; width: auto; } }
      </style>`;
    this.view = document.createElement("toctoc-view");
    this.view.windowMode = true;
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
    if (id) {
      this.view.hass = getHass();
      this.view.intercomId = id;
    }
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
          <div class="hint">Réglage propre à ce navigateur. La sonnerie ne joue qu'après un premier clic ou appui sur la page.</div>
        </div>
      </div>`;
    this.$content = this.shadowRoot.querySelector(".content");
    this.$ring = this.shadowRoot.querySelector(".ring");
    this.$ring.addEventListener("change", () => (toctoc.ringHere = this.$ring.checked));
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
