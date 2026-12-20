// Timestamp-enabled browser camera publisher & room viewer.
// Based on Hebbian-Robotics/livekit-cameras (MIT) @ b7a671d.

import { createClockSync, formatSgtMs, formatSgtUs } from "./clock-sync.js";
import { errorMessage } from "./livekit-url.js";
import { detectTransformSupport, startCameraSession } from "./phone-camera-session.js";
import { cameraRotations } from "./phone-orientation.js";
import {
  createRoomConnectionClaims,
  readRoomSettings,
  viewAfterSetup,
} from "./room-connection.js";

const THEME_KEY = "livekit-cameras-theme";
const byId = (id) => document.getElementById(id);

function applyStoredTheme() {
  try {
    const t = localStorage.getItem(THEME_KEY);
    if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  } catch {
    // Follow OS preference.
  }
}

function toggleTheme() {
  const cur = document.documentElement.dataset.theme;
  const prefersDark = window.matchMedia?.("(prefers-color-scheme: dark)").matches;
  const next = cur === "dark" ? "light" : cur === "light" ? "dark" : prefersDark ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch {
    // ignore
  }
}

function viewHref(view) {
  return `#view=${view}`;
}

/** Read and immediately strip any bearer credentials from the URL fragment. */
function readCameraLocation() {
  const fields = new URLSearchParams(window.location.hash.slice(1));
  const requested = fields.get("view");
  if (!fields.has("url") && !fields.has("token") && !fields.has("rk")) {
    return {
      view: requested === "room" || requested === "publish" ? requested : "setup",
    };
  }
  const view = requested === "room" ? "room" : "publish";
  try {
    const serverUrl = fields.get("url");
    const token = fields.get("token");
    const reportKey = fields.get("rk") || "";
    if (!serverUrl || !token) throw new Error("The invite link is incomplete.");
    const settings = readRoomSettings(serverUrl, token, "", reportKey);
    history.replaceState(history.state, "", viewHref(view));
    return { view, settings };
  } catch (err) {
    history.replaceState(history.state, "", viewHref("setup"));
    return { view: "setup", inviteError: errorMessage(err, "The invite link is invalid.") };
  }
}

// Strip credentials before doing anything else.
applyStoredTheme();
const initial = readCameraLocation();

const claimRoomConnection = createRoomConnectionClaims();
let settings = initial.settings || null;
let activeView = initial.view;
let session = null;
let cameraState = "idle"; // idle | starting | streaming | reconnecting
let videoFlow = "waiting"; // waiting | sending | stalled
let orientation = "automatic";
let rotating = false;
let latestTelemetry = null;

// Viewer state
let viewerRoom = null;
let viewerWorker = null;
let viewerRelease = null;
let viewerState = "disconnected";
let viewerGen = 0;
const viewerTiles = new Map();

const clock = createClockSync({
  endpoint: "/cam/api/time",
  intervalMs: 30_000,
  onChange: renderClock,
});

function setBadge(el, text, tone = "") {
  if (!el) return;
  el.textContent = text;
  el.className = tone ? `badge is-${tone}` : "badge";
}

function basisLabel(basis) {
  switch (basis) {
    case "browser_capture_time":
      return "Browser captureTime";
    case "browser_post_encode":
      return "Publisher post-encode";
    case "browser_canvas_encode":
      return "Canvas post-encode";
    default:
      return "None yet";
  }
}

function renderClock(snap = clock.snapshot()) {
  const badge = byId("clock-badge");
  if (snap.mode === "utc_sntp" && snap.utcVerified) {
    setBadge(badge, "UTC synced", "ok");
  } else if (snap.mode === "studio_host") {
    setBadge(badge, "Host clock only", "warn");
  } else if (snap.mode === "syncing") {
    setBadge(badge, "Syncing…", "");
  } else {
    setBadge(badge, "Unsynced", "warn");
  }
  const sign = snap.offsetMs >= 0 ? "+" : "";
  byId("clock-offset").textContent = snap.synced ? `${sign}${snap.offsetMs.toFixed(2)} ms` : "Unknown";
  byId("clock-unc").textContent =
    snap.uncertaintyMs !== null
      ? `±${snap.uncertaintyMs.toFixed(2)} ms${snap.utcVerified ? "" : " (vs host)"}`
      : "--";
  byId("clock-rtt").textContent =
    snap.minRttMs !== null
      ? `${snap.minRttMs.toFixed(1)} / ${(snap.jitterMs ?? 0).toFixed(2)} ms`
      : "--";
  byId("clock-ref").textContent = snap.reference
    ? `${snap.reference}${snap.stratum ? ` (S${snap.stratum})` : ""}`
    : "--";
  byId("clock-note").textContent = snap.lastError
    ? `Sync note: ${snap.lastError}`
    : snap.utcVerified
      ? `UTC via SNTP · ${snap.sampleCount} probes`
      : snap.synced
        ? "Aligned to Studio host; upstream NTP unverified"
        : "Using local device clock until sync succeeds";
  byId("clock-sgt").textContent = formatSgtMs(clock.nowMs());
}

function renderTelemetry() {
  const support = detectTransformSupport();
  const t = latestTelemetry;
  const ws = t?.workerStats;
  const rtp = t?.rtp;
  const api = ws?.transformApi && ws.transformApi !== "unknown" ? ws.transformApi : support;
  byId("meta-api").textContent = api;

  const badge = byId("meta-badge");
  if (support === "unsupported") {
    setBadge(badge, "Unsupported", "warn");
  } else if (cameraState === "streaming" && ws?.framesStamped > 0) {
    const tone = ws.clockUtcVerified ? "ok" : "warn";
    setBadge(badge, ws.clockUtcVerified ? "Stamping · UTC" : "Stamping · local", tone);
  } else if (cameraState === "streaming" || cameraState === "starting") {
    setBadge(badge, "Armed", "");
  } else {
    setBadge(badge, "Ready", "");
  }

  byId("meta-basis").textContent = ws ? basisLabel(ws.lastBasis) : (support === "unsupported" ? "Unavailable" : "Pending");
  byId("meta-last-ts").textContent = ws?.lastUserTimestampUs ? formatSgtUs(ws.lastUserTimestampUs) : "--";
  byId("meta-frame-id").textContent = ws?.framesStamped
    ? `#${ws.lastFrameId} (${ws.framesStamped})`
    : "--";
  const res = rtp?.width && rtp?.height ? `${rtp.width}×${rtp.height}` : "--";
  const fps = rtp?.fps != null ? `${rtp.fps.toFixed(1)} fps` : "";
  const codec = rtp?.codec ? rtp.codec.replace("video/", "") : "";
  byId("meta-stream").textContent = [res, fps, codec].filter(Boolean).join(" · ");
  const enc = rtp?.encodeMs != null ? `${rtp.encodeMs.toFixed(1)} ms` : "--";
  byId("meta-encode").textContent = `${enc} / ${t?.reconnectCount ?? 0}`;

  const hud = byId("preview-hud");
  const showHud = cameraState === "streaming" && ws?.lastUserTimestampUs > 0;
  hud.hidden = !showHud;
  if (showHud) {
    byId("hud-sgt").textContent = formatSgtUs(ws.lastUserTimestampUs);
    byId("hud-fid").textContent = `#${ws.lastFrameId}`;
  }
}

function renderPublishState() {
  const badge = byId("cam-badge");
  const box = byId("preview-box");
  const btn = byId("btn-stream");
  const retry = byId("btn-retry-now");
  const placeholder = byId("preview-placeholder");

  box.classList.remove("is-live", "is-warn");
  if (cameraState === "streaming") {
    if (videoFlow === "sending") {
      setBadge(badge, "Live", "ok");
      box.classList.add("is-live");
    } else if (videoFlow === "stalled") {
      setBadge(badge, "Video stalled", "warn");
      box.classList.add("is-warn");
    } else {
      setBadge(badge, "Waiting for video", "");
    }
    btn.textContent = "Stop streaming";
    btn.className = "btn btn-stop btn-block";
    btn.disabled = false;
    retry.hidden = true;
    placeholder.hidden = true;
  } else if (cameraState === "reconnecting") {
    setBadge(badge, "Reconnecting", "warn");
    box.classList.add("is-warn");
    btn.textContent = "Stop streaming";
    btn.className = "btn btn-stop btn-block";
    btn.disabled = false;
    retry.hidden = false;
    placeholder.hidden = true;
  } else if (cameraState === "starting") {
    setBadge(badge, "Connecting", "");
    btn.textContent = "Connecting…";
    btn.className = "btn btn-primary btn-block";
    btn.disabled = true;
    retry.hidden = true;
    placeholder.hidden = false;
  } else {
    setBadge(badge, "Offline", "");
    btn.textContent = "Start streaming";
    btn.className = "btn btn-primary btn-block";
    btn.disabled = false;
    retry.hidden = true;
    placeholder.hidden = false;
  }
  byId("select-orientation").disabled = cameraState === "starting" || rotating;
  byId("select-device").disabled = rotating;
  byId("orientation-note").hidden = orientation === "automatic";
  renderTelemetry();
}

function renderControls(controls) {
  const devField = byId("field-device");
  const devSel = byId("select-device");
  const zoomField = byId("field-zoom");
  const zoomInput = byId("input-zoom");
  if (!controls) {
    devField.hidden = true;
    zoomField.hidden = true;
    return;
  }
  const cams = controls.cameras || [];
  if (cams.length > 1) {
    devSel.replaceChildren();
    for (const cam of cams) {
      const opt = document.createElement("option");
      opt.value = cam.deviceId;
      opt.textContent = cam.name;
      devSel.appendChild(opt);
    }
    if (controls.activeCameraId) devSel.value = controls.activeCameraId;
    devField.hidden = false;
  } else {
    devField.hidden = true;
  }
  if (controls.zoom) {
    zoomInput.min = String(controls.zoom.range.min);
    zoomInput.max = String(controls.zoom.range.max);
    zoomInput.step = String(controls.zoom.range.step);
    zoomInput.value = String(controls.zoom.value);
    byId("zoom-value").textContent = `${Number(controls.zoom.value).toFixed(1)}×`;
    zoomField.hidden = false;
  } else {
    zoomField.hidden = true;
  }
}

function stopPublishing(message) {
  const cur = session;
  session = null;
  cur?.stop();
  cameraState = "idle";
  videoFlow = "waiting";
  renderControls(null);
  if (message) byId("cam-status").textContent = message;
  renderPublishState();
}

function startPublishing() {
  if (session || !settings?.token.canStream) return;
  latestTelemetry = null;
  session = startCameraSession({
    connection: settings,
    claimRoomConnection,
    preview: byId("cam-preview"),
    orientation,
    clock,
    autoReconnect: byId("chk-autoreconnect").checked,
    onState: (next) => {
      cameraState = next;
      if (next === "idle") {
        session = null;
        renderControls(null);
      }
      renderPublishState();
    },
    onStatus: (msg) => {
      byId("cam-status").textContent = msg;
    },
    onControls: renderControls,
    onVideoFlow: (flow) => {
      videoFlow = flow;
      renderPublishState();
    },
    onTelemetry: (data) => {
      latestTelemetry = data;
      renderTelemetry();
    },
  });
  renderPublishState();
}

// ---------------- Room Viewer ----------------

function clearViewerTiles() {
  for (const tile of viewerTiles.values()) tile.stop();
  viewerTiles.clear();
  byId("viewer-grid").replaceChildren();
}

function disconnectViewer(message = "Disconnected from the room.") {
  viewerGen += 1;
  const r = viewerRoom;
  const w = viewerWorker;
  const rel = viewerRelease;
  viewerRoom = null;
  viewerWorker = null;
  viewerRelease = null;
  clearViewerTiles();
  if (r) {
    void r.disconnect().catch(() => {}).finally(() => {
      try { r.dispose?.(); } catch {}
      try { w?.terminate(); } catch {}
      rel?.();
    });
  } else {
    try { w?.terminate(); } catch {}
    rel?.();
  }
  viewerState = "disconnected";
  byId("viewer-status").textContent = message;
  renderViewerState();
}

function renderViewerState() {
  const badge = byId("viewer-badge");
  const btn = byId("btn-viewer-toggle");
  if (viewerState === "connected") {
    setBadge(badge, "Connected", "ok");
    btn.textContent = "Leave room";
    btn.className = "btn btn-stop btn-block viewer-btn";
    btn.disabled = false;
  } else if (viewerState === "reconnecting") {
    setBadge(badge, "Reconnecting", "warn");
    btn.textContent = "Leave room";
    btn.className = "btn btn-stop btn-block viewer-btn";
    btn.disabled = false;
  } else if (viewerState === "connecting") {
    setBadge(badge, "Connecting", "");
    btn.textContent = "Connecting…";
    btn.className = "btn btn-primary btn-block viewer-btn";
    btn.disabled = true;
  } else {
    setBadge(badge, "Offline", "");
    btn.textContent = "Join room";
    btn.className = "btn btn-primary btn-block viewer-btn";
    btn.disabled = false;
  }
}

function addViewerTile(track, publication, participant) {
  const id = publication.trackSid;
  viewerTiles.get(id)?.stop();
  const article = document.createElement("article");
  article.className = "feed-tile";
  const video = document.createElement("video");
  video.autoplay = true;
  video.muted = true;
  video.playsInline = true;
  video.setAttribute("aria-label", `${participant.identity}: ${publication.trackName || "Camera"}`);
  const meta = document.createElement("div");
  meta.className = "feed-meta";
  const title = document.createElement("strong");
  title.textContent = participant.identity;
  const sub = document.createElement("span");
  sub.className = "mono muted";
  sub.textContent = "Waiting for frames…";
  meta.append(title, sub);
  article.append(video, meta);
  byId("viewer-grid").appendChild(article);
  track.attach(video);

  let handle = null;
  let lastDraw = 0;
  const onFrame = (_, frame) => {
    handle = video.requestVideoFrameCallback(onFrame);
    const now = performance.now();
    if (now - lastDraw < 150) return;
    lastDraw = now;
    const fm = frame.rtpTimestamp == null ? null : track.lookupFrameMetadata?.({ rtpTimestamp: frame.rtpTimestamp });
    const res = video.videoWidth ? `${video.videoWidth}×${video.videoHeight}` : "";
    if (typeof fm?.userTimestamp === "bigint" && fm.userTimestamp > 0n) {
      const fid = fm.frameId ? ` · #${fm.frameId}` : "";
      sub.textContent = `${res} · ${formatSgtUs(fm.userTimestamp)}${fid}`;
    } else {
      sub.textContent = `${res} · No publisher timestamp`;
    }
  };
  if (video.requestVideoFrameCallback) handle = video.requestVideoFrameCallback(onFrame);

  viewerTiles.set(id, {
    stop: () => {
      if (handle !== null && video.cancelVideoFrameCallback) video.cancelVideoFrameCallback(handle);
      try { track.detach(video); } catch {}
      article.remove();
    },
  });
  byId("viewer-status").textContent = `Viewing ${viewerTiles.size} video feed${viewerTiles.size === 1 ? "" : "s"}.`;
}

async function connectViewer() {
  const LK = window.LivekitClient;
  const viewerToken = settings?.viewerToken ?? settings?.token;
  if (!LK || !settings || !viewerToken?.canView || viewerRoom) return;
  const conn = { serverUrl: settings.serverUrl, token: viewerToken };
  const release = claimRoomConnection(conn);
  if (!release) {
    byId("viewer-status").textContent = "Stop streaming or add a separate viewer token in Setup.";
    return;
  }
  const attempt = ++viewerGen;
  const { Room, RoomEvent, Track, RemoteVideoTrack } = LK;
  let w = null;
  if (detectTransformSupport() !== "unsupported") {
    try { w = new Worker("/cam/fm-synced.worker.js"); } catch {}
  }
  const r = new Room({
    adaptiveStream: false,
    dynacast: false,
    ...(w ? { frameMetadata: { worker: w } } : {}),
  });
  viewerRoom = r;
  viewerWorker = w;
  viewerRelease = release;
  viewerState = "connecting";
  byId("viewer-status").textContent = "Connecting to room…";
  renderViewerState();

  r.on(RoomEvent.TrackSubscribed, (track, pub, participant) => {
    if (viewerRoom !== r || !(track instanceof RemoteVideoTrack)) return;
    addViewerTile(track, pub, participant);
  });
  r.on(RoomEvent.TrackPublished, (pub) => {
    if (viewerRoom === r && pub.kind === Track.Kind.Video) pub.setSubscribed(true);
  });
  r.on(RoomEvent.TrackUnsubscribed, (_track, pub) => {
    if (viewerRoom !== r) return;
    viewerTiles.get(pub.trackSid)?.stop();
    viewerTiles.delete(pub.trackSid);
    byId("viewer-status").textContent = viewerTiles.size
      ? `Viewing ${viewerTiles.size} video feed${viewerTiles.size === 1 ? "" : "s"}.`
      : "Connected. Waiting for camera feeds.";
  });
  r.on(RoomEvent.Reconnecting, () => {
    if (viewerRoom !== r) return;
    viewerState = "reconnecting";
    byId("viewer-status").textContent = "Reconnecting to room…";
    renderViewerState();
  });
  r.on(RoomEvent.Reconnected, () => {
    if (viewerRoom !== r) return;
    viewerState = "connected";
    renderViewerState();
  });
  r.on(RoomEvent.Disconnected, () => {
    if (viewerRoom === r) disconnectViewer("Disconnected from the room.");
  });

  try {
    await r.connect(conn.serverUrl, conn.token.value, { autoSubscribe: false });
    if (attempt !== viewerGen || viewerRoom !== r) return;
    for (const p of r.remoteParticipants.values()) {
      for (const pub of p.trackPublications.values()) {
        if (pub.kind === Track.Kind.Video) pub.setSubscribed(true);
      }
    }
    viewerState = "connected";
    byId("viewer-status").textContent = "Connected. Waiting for camera feeds.";
    renderViewerState();
  } catch (err) {
    if (attempt !== viewerGen) return;
    disconnectViewer(`Could not join room: ${errorMessage(err, "unknown error")}`);
  }
}

// ---------------- Navigation & Settings ----------------

function applySettings(next) {
  const prev = settings;
  const serverChanged = prev?.serverUrl !== next?.serverUrl;
  const streamChanged = serverChanged || prev?.token.value !== next?.token.value;
  const prevViewer = (prev?.viewerToken ?? prev?.token)?.value;
  const nextViewer = (next?.viewerToken ?? next?.token)?.value;
  if (streamChanged && session) stopPublishing("Connection updated.");
  if ((serverChanged || prevViewer !== nextViewer) && viewerRoom) disconnectViewer("Connection updated.");
  settings = next;
  renderShell();
}

function renderShell() {
  byId("insecure-banner").hidden = Boolean(window.isSecureContext);
  for (const tab of document.querySelectorAll(".nav-tab")) {
    if (tab.dataset.view === activeView) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  byId("view-publish").hidden = activeView !== "publish";
  byId("view-room").hidden = activeView !== "room";
  byId("view-setup").hidden = activeView !== "setup";

  const canStream = Boolean(settings?.token.canStream);
  byId("publish-needs-setup").hidden = canStream;
  byId("publish-ready").hidden = !canStream;
  if (!canStream) {
    byId("publish-needs-setup-msg").textContent = settings
      ? "Add a camera-publishing token in Setup."
      : "Scan a QR code from RUA Studio (+ Cam) or save a LiveKit URL and publishing token in Setup.";
  } else {
    byId("cam-identity").textContent = settings.token.identity;
    byId("cam-expiry").textContent = settings.token.expiresAt
      ? `expires ${formatSgtMs(settings.token.expiresAt * 1000, { includeDate: false })}`
      : "no expiry claim";
  }

  const viewerToken = settings?.viewerToken ?? settings?.token;
  const canView = Boolean(viewerToken?.canView);
  byId("viewer-needs-setup").hidden = canView;
  byId("viewer-ready").hidden = !canView;
  if (!canView) {
    byId("viewer-needs-setup-msg").textContent = settings
      ? "This is a publish-only camera token. Add a separate viewer token in Setup to watch feeds."
      : "Save a LiveKit server URL and a subscriber token in Setup to join the room.";
  }

  byId("setup-server-url").value = settings?.serverUrl || "";
  byId("setup-token").value = settings?.token.value || "";
  byId("setup-viewer-token").value = settings?.viewerToken?.value || "";
  byId("btn-forget").hidden = !settings;

  renderPublishState();
  renderViewerState();
}

// ---------------- Event wiring ----------------

byId("btn-theme").addEventListener("click", toggleTheme);
byId("btn-resync").addEventListener("click", () => {
  void clock.syncNow({ probes: 7, warmup: true, spacingMs: 25 });
});
byId("btn-stream").addEventListener("click", () => {
  if (cameraState === "streaming" || cameraState === "reconnecting") {
    stopPublishing("Not streaming.");
  } else if (cameraState === "idle") {
    startPublishing();
  }
});
byId("btn-retry-now").addEventListener("click", () => session?.retryNow());
byId("chk-autoreconnect").addEventListener("change", (e) => {
  session?.setAutoReconnect(e.currentTarget.checked);
});
byId("select-orientation").addEventListener("change", async (e) => {
  const next = e.currentTarget.value;
  if (!cameraRotations.includes(next) || rotating) return;
  rotating = true;
  renderPublishState();
  try {
    await session?.rotateCamera(next);
    orientation = next;
  } catch (err) {
    e.currentTarget.value = orientation;
    byId("cam-status").textContent = errorMessage(err, "Could not rotate the camera.");
  } finally {
    rotating = false;
    renderPublishState();
  }
});
byId("select-device").addEventListener("change", (e) => {
  const id = e.currentTarget.value;
  if (id) void session?.switchCamera(id);
});
byId("input-zoom").addEventListener("input", (e) => {
  const val = Number(e.currentTarget.value);
  if (Number.isFinite(val)) void session?.changeZoom(val);
});
byId("btn-viewer-toggle").addEventListener("click", () => {
  if (viewerState === "connected" || viewerState === "reconnecting") {
    disconnectViewer("Disconnected from the room.");
  } else if (viewerState === "disconnected") {
    void connectViewer();
  }
});
byId("setup-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const errEl = byId("setup-error");
  errEl.textContent = "";
  const fd = new FormData(e.currentTarget);
  try {
    const next = readRoomSettings(
      fd.get("serverUrl"),
      fd.get("token"),
      fd.get("viewerToken"),
    );
    const target = viewAfterSetup(next);
    applySettings(next);
    window.location.hash = viewHref(target);
  } catch (err) {
    errEl.textContent = errorMessage(err, "Check the connection details.");
    errEl.focus();
  }
});
byId("btn-forget").addEventListener("click", () => {
  applySettings(null);
  byId("setup-error").textContent = "Credentials cleared from memory.";
});

window.addEventListener("hashchange", () => {
  const next = readCameraLocation();
  activeView = next.view;
  if ("settings" in next) applySettings(next.settings);
  if ("inviteError" in next) byId("setup-error").textContent = next.inviteError || "";
  else if ("settings" in next) byId("setup-error").textContent = "";
  renderShell();
});

window.addEventListener("pagehide", () => {
  session?.stop();
  if (viewerRoom) disconnectViewer();
  clock.stop();
});

if (initial.inviteError) {
  byId("setup-error").textContent = initial.inviteError;
}

renderShell();
renderClock();
clock.start();
setInterval(() => {
  if (!document.hidden) {
    byId("clock-sgt").textContent = formatSgtMs(clock.nowMs());
  }
}, 100);
