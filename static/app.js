import { setupSync, metadataOptions } from "/static/camera-sync.js";
import { setupPlanner } from "/static/planner.js";
import { RobotTwinController } from "/static/twin3d.js";

const JOINT_COLORS = ["#669df6", "#2dd4bf", "#a78bfa", "#f59e0b", "#f472b6", "#38bdf8"];

const rad2deg = (r) => (r * 180) / Math.PI;
const deg2rad = (d) => (d * Math.PI) / 180;
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

const el = (id) => document.getElementById(id);
const sync = setupSync();

const appState = {
  robots: [],
  robotId: null,
  armName: null,
  bootstrap: null,
  robotState: null,
  heldConnection: null,
  session: null,
  cameras: [],
  cameraTransport: "auto", // auto | livekit | jpeg
  pinnedCamera: null,
  mainView: "split", // split | twin | camera
  chartMode: "angles", // angles | kinematics | gripper
  telemetryPaused: false,
  telemetryWindowSec: 30,
  showCommanded: true,
  showTarget: true,

  // Sliders & targets (degrees for joints, 0..100 for gripper)
  sliderArmKey: null,
  targetJointsDeg: [],
  targetGripperPct: 50,
  speedLimitDegPerSec: 60,
  autoFollowOnRelease: true,

  // Cartesian & interactive state
  cartMm: [250, 0, 160],
  cartApproach: "solver",
  cartYawDeg: 0,
  lastPosePreview: null,
  interactiveRunId: null,
  interactiveSeq: 0,

  // Telemetry history buffer
  samples: [], // { ts, measuredDeg, commandedDeg, velocitiesDeg, efforts, gripperPct }
  stateArrivalTimes: [],

  // Active connections & health
  sse: null,
  livekitRooms: [],
  livekitTracks: new Map(), // cameraName -> { track, room, publication }
  livekitStatus: "idle",
  livekitSetupSeq: 0,
  cameraFeeds: new Map(), // cameraName -> mounted tile, current source, status and cleanup
  lowResWarnedCameras: new Set(),
  health: null,
  bannerSource: null,
  appVersion: null,
  lastSseMessageAt: 0,
  lastCamerasRevision: null,
  lastLivekitRetryAt: 0,
  metadataRefreshPending: false,
};

let twinController = null;
let compileDebounce = null;
let previewDebounce = null;
let previewRequestSeq = 0;
let activeMoveInFlight = false;
let pendingAutoMove = null; // { kind: "joints" | "cartesian", purpose: string }
let activeSliderRunId = null;
let cancelingRunId = null;
const supersededRunIds = new Set();

// ---------------- Logging & Alerts ----------------

function logEvent(message, kind = "info") {
  const box = el("event-log");
  if (!box) return;
  const row = document.createElement("div");
  row.className = `log-entry ${kind === "error" ? "log-err" : kind === "ok" ? "log-ok" : ""}`;
  const time = new Date().toLocaleTimeString();
  row.innerHTML = `<span class="log-time">[${time}]</span><span>${escapeHtml(message)}</span>`;
  box.prepend(row);
  while (box.children.length > 120) box.removeChild(box.lastChild);
}

function showBanner(text, kind = "error", source = "manual") {
  const banner = el("alert-banner");
  const label = el("alert-banner-text");
  appState.bannerSource = source;
  label.textContent = text;
  banner.className = `alert-banner ${kind === "info" ? "info" : ""}`;
  banner.classList.remove("hidden");
}

function hideBanner(source = null) {
  if (source && appState.bannerSource && appState.bannerSource !== source) return;
  appState.bannerSource = null;
  el("alert-banner").classList.add("hidden");
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

// ---------------- HTTP Helpers ----------------

async function apiJson(path, { method = "GET", body = undefined } = {}) {
  const res = await fetch(path, {
    method,
    headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let parsed = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = { error: text };
  }
  if (!res.ok) {
    const msg = parsed?.error || parsed?.detail || `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return parsed;
}

function getSelectedArmState() {
  const arms = appState.robotState?.arms || [];
  return arms.find((a) => a.arm === appState.armName) || arms[0] || null;
}

function getSelectedArmProfile() {
  const arm = getSelectedArmState();
  const key = arm?.arm || appState.armName;
  return appState.bootstrap?.arm_profiles?.[key] || null;
}

function isConnectedToSession() {
  return Boolean(appState.heldConnection?.connected);
}

// ---------------- Bootstrap & Robot Selection ----------------

async function initApp() {
  twinController = new RobotTwinController(el("twin-canvas-host"), {
    onRendererBadge: (txt) => {
      el("twin-renderer-badge").textContent = txt;
    },
  });

  bindStaticEvents();
  setupPlanner(appState, apiJson, switchControlTab);
  if (location.pathname.startsWith("/planner")) switchControlTab("planner");

  try {
    const data = await apiJson("/api/robots");
    appState.robots = data.robots || [];
    renderRobotSelect(data.default_robot_id);
    const chosen = el("robot-select").value || data.default_robot_id || appState.robots[0]?.id;
    if (!chosen) {
      showBanner("No robots returned by RUA API. Check `rua auth status` and workspace assignment.");
      return;
    }
    await selectRobot(chosen);
  } catch (err) {
    showBanner(`Failed to initialize RUA Studio: ${err.message}`);
    logEvent(`Bootstrap error: ${err.message}`, "error");
  }

  // Keep telemetry chart & Hz counter smooth, plus client connection watchdog
  setInterval(updateFeedbackRateBadge, 500);
  setInterval(() => void runClientConnectionWatchdog(), 3000);
  renderPresets();
}

function renderRobotSelect(defaultId) {
  const sel = el("robot-select");
  sel.innerHTML = "";
  for (const r of appState.robots) {
    const opt = document.createElement("option");
    opt.value = r.id;
    const label = r.alias || r.location_name || r.id.slice(0, 8);
    opt.textContent = `${label} (${r.readiness || "unknown"})`;
    sel.appendChild(opt);
  }
  if (defaultId && appState.robots.some((r) => r.id === defaultId)) {
    sel.value = defaultId;
  }
}

async function selectRobot(robotId) {
  if (!robotId) return;
  teardownRobotConnections();
  appState.robotId = robotId;
  appState.samples = [];
  appState.stateArrivalTimes = [];
  appState.sliderArmKey = null;
  appState.lastPosePreview = null;
  appState.lowResWarnedCameras.clear();
  appState.cameras = [];

  logEvent(`Connecting to robot ${robotId}…`);
  const boot = await apiJson(`/api/robots/${encodeURIComponent(robotId)}/bootstrap`);
  if (boot.app_version) appState.appVersion = boot.app_version;
  appState.lastCamerasRevision = boot.health?.checks?.cameras?.cameras_revision ?? null;
  appState.bootstrap = boot;
  const recoveryOff = boot.auto_recovery === false;
  el('btn-health-autofix').disabled = recoveryOff;
  document.querySelector('.health-toggles')?.classList.toggle('hidden', recoveryOff);
  el('health-recovery-lock').classList.toggle('hidden', !recoveryOff);
  appState.robotState = boot.state;
  appState.heldConnection = boot.held_connection;
  appState.session = boot.session;

  // Populate SDK header info
  const sdk = boot.sdk || {};
  el("sdk-mode-badge").textContent = sdk.native_sdk_installed ? "Python SDK" : "HTTP · SSE";
  el("api-url-label").textContent = `${(sdk.api_url || "").replace(/^https?:\/\//, "")}`;

  // Populate arms selector
  const arms = boot.state?.arms || [];
  const armSel = el("arm-select");
  armSel.innerHTML = "";
  for (const a of arms) {
    const opt = document.createElement("option");
    opt.value = a.arm;
    opt.textContent = a.arm;
    armSel.appendChild(opt);
  }
  appState.armName = arms[0]?.arm || null;
  if (appState.armName) armSel.value = appState.armName;

  // Recording pill
  updateRecordingBadge();

  // Merge camera inventory from /cameras + shared_camera_names
  discoverCamerasFromBootstrap(boot);

  // Sync speed limit ceiling to arm profile
  const profile = getSelectedArmProfile();
  if (profile?.max_joint_speed_rad) {
    const maxDeg = Math.round(rad2deg(profile.max_joint_speed_rad) * 10) / 10;
    const sp = el("slider-speed-limit");
    sp.max = String(maxDeg);
    if (Number(sp.value) > maxDeg) sp.value = String(maxDeg);
    appState.speedLimitDegPerSec = Number(sp.value);
    updateSpeedReadout();
  }

  syncSlidersFromState({ force: true });
  syncCartesianFromState();
  applyStateToUI(boot.state);
  if (boot.health) applyHealthToUI(boot.health);
  if (Array.isArray(boot.bootstrap_errors) && boot.bootstrap_errors.length > 0) {
    for (const berr of boot.bootstrap_errors) {
      logEvent(`Bootstrap partial warning: ${berr}`, "error");
    }
  }
  load3dModelForSelectedArm();
  connectSseStream(robotId);
  sync.setRobot(robotId);
  setupCamerasAndLiveKit(robotId);
  renderSdkDiagnostics();
  logEvent(`Loaded robot ${boot.robot_summary?.location_name || robotId} (${arms.length} arm, ${appState.cameras.length} camera)`, "ok");
}

function updateRecordingBadge() {
  const cap = appState.bootstrap?.capabilities || {};
  const rec = appState.bootstrap?.recording || {};
  const recBadge = el("recording-badge");
  if (!recBadge) return;
  const sessionActive = appState.session?.phase?.state === "active" || isConnectedToSession();
  const hasRecording = Boolean(appState.session?.recording) || rec.state === "recording";
  if (sessionActive && hasRecording) {
    recBadge.textContent = "REC LIVE";
    recBadge.className = "status-pill badge-danger";
  } else if (cap.recording_required) {
    recBadge.textContent = "REC REQ";
    recBadge.className = "meta-item";
  } else {
    recBadge.textContent = cap.recording ? "REC READY" : "NO REC";
    recBadge.className = "meta-item";
  }
}

function teardownRobotConnections() {
  appState.livekitSetupSeq += 1;
  if (appState.sse) {
    appState.sse.close();
    appState.sse = null;
  }
  stopCameraConnections();
}

function load3dModelForSelectedArm() {
  const profile = getSelectedArmProfile();
  if (profile?.urdf && appState.robotId && appState.armName) {
    twinController.ensureArmModel(appState.robotId, appState.armName, profile.urdf);
  }
}

// ---------------- SSE Live Telemetry Stream ----------------

function connectSseStream(robotId) {
  if (appState.sse) appState.sse.close();
  const sse = new EventSource(`/api/robots/${encodeURIComponent(robotId)}/stream`);
  appState.sse = sse;
  appState.lastSseMessageAt = Date.now();

  sse.onopen = () => {
    appState.lastSseMessageAt = Date.now();
    setStreamStatus(true);
  };

  sse.onmessage = (ev) => {
    appState.lastSseMessageAt = Date.now();
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (msg.type === "snapshot") {
      if (msg.app_version && appState.appVersion && msg.app_version !== appState.appVersion) {
        logEvent("RUA Studio updated on server — refreshing page automatically…", "info");
        setTimeout(() => window.location.reload(), 150);
        return;
      }
      if (msg.app_version) appState.appVersion = msg.app_version;
      setStreamStatus(Boolean(msg.connected), msg.error);
      if (msg.held_connection !== undefined) {
        appState.heldConnection = msg.held_connection;
        if (msg.held_connection?.session) appState.session = msg.held_connection.session;
      }
      if (msg.state) handleIncomingState(msg.state);
      if (msg.job_run) handleJobRunUpdate(msg.job_run);
      if (msg.health) applyHealthToUI(msg.health);
      updateRecordingBadge();
    } else if (msg.type === "state" && msg.state) {
      setStreamStatus(true);
      handleIncomingState(msg.state);
    } else if (msg.type === "stream_status") {
      setStreamStatus(Boolean(msg.connected), msg.error);
    } else if (msg.type === "session" && msg.session) {
      appState.session = msg.session;
      if (appState.heldConnection) {
        appState.heldConnection.session = msg.session;
        appState.heldConnection.connected = msg.session?.phase?.state !== "ended";
      } else if (msg.auto_connected) {
        appState.heldConnection = { connected: true, connection_id: "auto", session: msg.session };
      }
      if (msg.auto_connected) hideBanner("session_drop");
      updateRecordingBadge();
      updateSessionButtons();
      renderSdkDiagnostics();
    } else if (msg.type === "connection_removed") {
      if (appState.heldConnection) appState.heldConnection.connected = false;
      if (msg.session) appState.session = msg.session;
      updateRecordingBadge();
      updateSessionButtons();
      const reason = msg.reason ? ` (${msg.reason})` : "";
      if (msg.auto_reconnecting) {
        showBanner(`Connection blip${reason} — auto-reconnecting session…`, "info", "session_drop");
        logEvent(`RUA session dropped${reason}; auto-reconnecting…`, "info");
      } else {
        showBanner(`Session connection was closed by the RUA server${reason}. Reconnect to send moves.`, "error", "session_drop");
        logEvent(`RUA session connection removed by server${reason}.`, "error");
      }
    } else if (msg.type === "job_run_state" && msg.job_run) {
      handleJobRunUpdate(msg.job_run);
    } else if (msg.type === "health" && msg.health) {
      applyHealthToUI(msg.health);
    }
  };

  sse.onerror = () => {
    setStreamStatus(false, "Reconnecting…");
  };
}

async function refreshCamerasSilently() {
  if (!appState.robotId) return;
  try {
    const cams = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/cameras`);
    const prevNames = (appState.cameras || []).map((c) => c.name).join(",");
    appState.bootstrap.cameras = cams;
    discoverCamerasFromBootstrap(appState.bootstrap);
    const nextNames = (appState.cameras || []).map((c) => c.name).join(",");
    const missingTrack = (appState.cameras || []).some(
      (c) => c.available && !appState.livekitTracks.has(c.name),
    );
    if (
      prevNames !== nextNames
      || (appState.cameraTransport !== "jpeg" && missingTrack && appState.livekitStatus !== "connecting")
      || (appState.livekitStatus !== "connected" && appState.livekitStatus !== "connecting")
    ) {
      await setupCamerasAndLiveKit(appState.robotId);
    }
  } catch {
    // Watchdog will retry on next cycle
  }
}

async function runClientConnectionWatchdog({ force = false } = {}) {
  if (!appState.robotId) return;
  const now = Date.now();
  const sseAgeMs = now - (appState.lastSseMessageAt || 0);
  if (force || sseAgeMs > 9000 || appState.sse?.readyState === EventSource.CLOSED) {
    appState.lastSseMessageAt = now;
    connectSseStream(appState.robotId);
    await refreshCamerasSilently();
    return;
  }
  if (
    appState.cameraTransport === "auto"
    && appState.livekitStatus === "fallback"
    && appState.health?.overall_status === "ok"
    && now - (appState.lastLivekitRetryAt || 0) > 15000
  ) {
    appState.lastLivekitRetryAt = now;
    await setupCamerasAndLiveKit(appState.robotId);
  }
}

function setStreamStatus(connected, errorMsg = null) {
  const badge = el("stream-status-badge");
  if (connected) {
    badge.textContent = "Live";
    badge.className = "status-dot-label badge-ok";
  } else {
    badge.textContent = errorMsg ? `Offline` : "Reconnecting";
    badge.className = "status-dot-label badge-warn";
  }
}

function handleIncomingState(state) {
  appState.robotState = state;
  const now = performance.now() / 1000;
  appState.stateArrivalTimes.push(now);
  while (appState.stateArrivalTimes.length > 0 && appState.stateArrivalTimes[0] < now - 2.0) {
    appState.stateArrivalTimes.shift();
  }

  const arm = getSelectedArmState();
  if (arm && !appState.telemetryPaused) {
    appState.samples.push({
      ts: Date.now() / 1000,
      measuredDeg: (arm.measured_joints || []).map(rad2deg),
      commandedDeg: (arm.commanded_joints || []).map(rad2deg),
      velocitiesDeg: (arm.measured_joint_velocities || []).map(rad2deg),
      efforts: [...(arm.measured_joint_efforts || [])],
      gripperPct: arm.gripper_opening != null ? arm.gripper_opening * 100 : null,
    });
    const cutoff = Date.now() / 1000 - 65;
    while (appState.samples.length > 900 || (appState.samples[0]?.ts || Infinity) < cutoff) {
      appState.samples.shift();
    }
  }

  if (appState.sliderArmKey !== `${appState.robotId}::${appState.armName}`) {
    syncSlidersFromState({ force: true });
  }
  applyStateToUI(state);
}

function handleJobRunUpdate(jobRun) {
  if (!jobRun) return;
  const st = jobRun.phase?.state;
  if (jobRun.id === activeSliderRunId && (st === "completed" || st === "stopped")) {
    activeSliderRunId = null;
    if (cancelingRunId === jobRun.id) cancelingRunId = null;
  }
  if (st === "stopped" && supersededRunIds.delete(jobRun.id)) {
    logEvent(`Superseded slider move ${jobRun.id.slice(0, 8)}.`, "info");
  } else if (st === "stopped" && jobRun.phase?.failure?.detail) {
    logEvent(`Job ${jobRun.id.slice(0, 8)} stopped: ${jobRun.phase.failure.detail}`, "error");
  } else if (st === "completed") {
    logEvent(`Job ${jobRun.id.slice(0, 8)} completed.`, "ok");
  }
  renderSdkDiagnostics();
}

function updateFeedbackRateBadge() {
  const now = performance.now() / 1000;
  const recent = appState.stateArrivalTimes.filter((t) => t >= now - 1.5);
  const hz = recent.length / 1.5;
  el("feedback-hz-badge").textContent = `${hz.toFixed(1)} Hz`;
}

// ---------------- UI State Application ----------------

function applyStateToUI(state) {
  if (!state) return;
  const arm = getSelectedArmState();
  if (!arm) return;

  // Mode badge
  const modeBadge = el("arm-mode-badge");
  modeBadge.textContent = arm.mode || "unknown";
  if (arm.mode === "holding") modeBadge.className = "status-pill badge-ok";
  else if (arm.mode === "moving") modeBadge.className = "status-pill badge-info";
  else if (arm.mode === "faulted" || arm.mode === "disconnected") modeBadge.className = "status-pill badge-danger";
  else modeBadge.className = "status-pill badge-warn";

  el("revision-badge").textContent = `rev ${arm.revision ?? 0}`;
  el("controller-kind-badge").textContent = (arm.controller || "--").toUpperCase();

  // Fault / Interlock banner check
  const issues = [];
  if (arm.fault) issues.push(`Fault: ${arm.fault}`);
  if (arm.active_trip) issues.push(`Trip: ${arm.active_trip}`);
  if (arm.recovery_issue?.detail) issues.push(`Recovery: ${arm.recovery_issue.detail}`);
  for (const il of arm.interlocks || []) {
    issues.push(`Interlock: ${il.kind}`);
  }
  if (issues.length > 0) {
    showBanner(`${arm.arm} — ${issues.join(" · ")}`, "error", "arm_fault");
  } else {
    hideBanner("arm_fault");
  }

  // HUD readouts in Main Frame
  const tool = arm.tool;
  if (tool?.position) {
    const [x, y, z] = tool.position.map((m) => (m * 1000).toFixed(1));
    el("hud-xyz").textContent = `${x}, ${y}, ${z} mm`;
  } else {
    el("hud-xyz").textContent = "--, --, -- mm";
  }

  if (tool?.orientation) {
    const yawDeg = rad2deg(tool.orientation.jaw_yaw_radians ?? 0).toFixed(1);
    const downDeg = rad2deg(tool.orientation.radians_from_down ?? 0).toFixed(1);
    el("hud-orient").textContent = `${yawDeg}° / ${downDeg}°`;
  } else {
    el("hud-orient").textContent = "--° / --°";
  }

  el("hud-gripper").textContent =
    arm.gripper_opening != null ? `${(arm.gripper_opening * 100).toFixed(1)} %` : "N/A";

  const cmd = arm.active_command || arm.last_command;
  if (cmd) {
    const kind = cmd.label || cmd.command?.kind || "cmd";
    const outcome = cmd.phase?.completion?.outcome || cmd.phase?.kind || "";
    const limited = cmd.command?.pose_limited ? " (pose limited)" : cmd.command?.path_limited ? " (path limited)" : "";
    el("hud-cmd").textContent = `${kind}: ${outcome}${limited}`;
  } else {
    el("hud-cmd").textContent = "Idle";
  }

  updateSessionButtons(arm);
  updateMotorCardTelemetry(arm);
  update3dTwin();
  drawTelemetryChart();
  renderSdkDiagnostics();
  maybeFlushPendingAutoMove(arm);
}

function updateSessionButtons(arm = getSelectedArmState()) {
  const connected = isConnectedToSession();
  const mode = arm?.mode;
  const isPowered = mode === "holding" || mode === "moving";
  const canEnable = mode === "disabled" || mode === "reconnected";
  const isFaulted = mode === "faulted";
  const needsRecovery = (arm?.interlocks || []).some((i) => i.kind === "recovery_approval_required");

  const btnConn = el("btn-connect-session");
  btnConn.textContent = connected ? "Disconnect" : "Connect";
  btnConn.className = "btn btn-ghost";

  const btnEnable = el("btn-enable-arm");
  btnEnable.classList.toggle("hidden", isPowered);
  btnEnable.disabled = !canEnable;
  btnEnable.textContent = connected ? "Enable" : "Connect & Enable";

  const btnDisable = el("btn-disable-arm");
  const btnDisableNow = el("btn-disable-now");
  btnDisable.classList.toggle("hidden", !isPowered);
  btnDisableNow.classList.toggle("hidden", !isPowered);

  el("btn-clear-fault").classList.toggle("hidden", !isFaulted);
  el("btn-approve-recovery").classList.toggle("hidden", !needsRecovery);

  const canMove = isPowered && connected && !activeMoveInFlight;
  el("btn-execute-joints").disabled = !canMove;
  el("btn-move-pose").disabled = !canMove || !appState.lastPosePreview?.pose;
  el("btn-interactive-toggle").disabled = !(isPowered && connected);
}

// ---------------- Motor Sliders & Readouts ----------------

function syncSlidersFromState({ force = false } = {}) {
  const arm = getSelectedArmState();
  const profile = getSelectedArmProfile();
  const state = appState.robotState;
  if (!arm || !state) return;

  const key = `${appState.robotId}::${arm.arm}`;
  if (!force && appState.sliderArmKey === key) return;
  appState.sliderArmKey = key;

  const joints = arm.measured_joints || [];
  const specs = profile?.joints || (state.joint_names || []).map((name, i) => ({
    name,
    index: i,
    lower_deg: -180,
    upper_deg: 180,
  }));

  appState.targetJointsDeg = joints.map((rad, idx) => {
    const deg = rad2deg(rad);
    const sp = specs[idx];
    if (!sp) return Math.round(deg * 10) / 10;
    const rounded = Math.round(deg * 10) / 10;
    return clamp(rounded, sp.lower_deg, sp.upper_deg);
  });
  appState.targetGripperPct =
    arm.gripper_opening != null ? Math.round(clamp(arm.gripper_opening * 100, 0, 100)) : 50;

  buildMotorSlidersDOM(specs, arm.gripper_opening != null);
  scheduleCompileCheck();
  updateSdkSnippet();
  update3dTwin();
}

function bindRangeRelease(rangeEl, onInput, onRelease) {
  let dirtyDuringDrag = false;
  let dispatchedOnRelease = false;

  rangeEl.addEventListener("pointerdown", () => {
    dirtyDuringDrag = false;
    dispatchedOnRelease = false;
  });
  rangeEl.addEventListener("input", () => {
    dirtyDuringDrag = true;
    dispatchedOnRelease = false;
    onInput();
  });
  rangeEl.addEventListener("change", () => {
    dispatchedOnRelease = true;
    dirtyDuringDrag = false;
    onRelease();
  });
  rangeEl.addEventListener("pointerup", () => {
    queueMicrotask(() => {
      if (dirtyDuringDrag && !dispatchedOnRelease) {
        dispatchedOnRelease = true;
        dirtyDuringDrag = false;
        onRelease();
      }
    });
  });
}

function buildMotorSlidersDOM(specs, hasGripper) {
  const container = el("joint-sliders-list");
  container.innerHTML = "";

  specs.forEach((sp, idx) => {
    const color = JOINT_COLORS[idx % JOINT_COLORS.length];
    const val = appState.targetJointsDeg[idx] ?? 0;
    const card = document.createElement("div");
    card.className = "motor-card";
    card.dataset.jointIndex = String(idx);
    card.innerHTML = `
      <div class="motor-head">
        <div class="motor-name-wrap">
          <span class="motor-color-bar" style="background:${color}"></span>
          <div>
            <div class="motor-name">${escapeHtml(sp.name)}</div>
            <div class="motor-bounds mono">[${sp.lower_deg.toFixed(1)}°, ${sp.upper_deg.toFixed(1)}°]</div>
          </div>
        </div>
        <div class="motor-telemetry mono">
          <span class="measured-readout" id="m-read-${idx}">--°</span>
          <span class="muted" id="v-read-${idx}">--°/s</span>
          <span class="effort-pill" title="Motor load (% of rated)">
            <span class="effort-bar"><span class="effort-fill" id="e-bar-${idx}" style="width:0%"></span></span>
            <span id="e-read-${idx}">0%</span>
          </span>
        </div>
      </div>
      <div class="motor-slider-row">
        <div class="slider-track-wrap">
          <div class="measured-marker" id="m-tick-${idx}" style="left:50%"></div>
          <input type="range" id="j-slider-${idx}" min="${sp.lower_deg}" max="${sp.upper_deg}" step="0.5" value="${val}" />
        </div>
        <input type="number" class="num-input mono" id="j-num-${idx}" min="${sp.lower_deg}" max="${sp.upper_deg}" step="0.5" value="${val}" />
        <div class="nudge-group">
          <button class="btn-nudge" data-nudge="${idx}:-5">-5</button>
          <button class="btn-nudge" data-nudge="${idx}:-1">-1</button>
          <button class="btn-nudge" data-nudge="${idx}:1">+1</button>
          <button class="btn-nudge" data-nudge="${idx}:5">+5</button>
        </div>
      </div>
    `;
    container.appendChild(card);

    const slider = card.querySelector(`#j-slider-${idx}`);
    const num = card.querySelector(`#j-num-${idx}`);

    const setJointTarget = (nextDeg, { dispatchIfAuto = false } = {}) => {
      appState.lastPosePreview = null;
      const rounded = Math.round(nextDeg * 10) / 10;
      const clamped = clamp(rounded, sp.lower_deg, sp.upper_deg);
      appState.targetJointsDeg[idx] = clamped;
      slider.value = String(clamped);
      num.value = String(clamped);
      card.classList.add("dirty");
      update3dTwin();
      updateSdkSnippet();
      scheduleCompileCheck();
      if (dispatchIfAuto && appState.autoFollowOnRelease) {
        void dispatchSliderRelease("joints", "Slider auto-follow move");
      }
    };

    bindRangeRelease(
      slider,
      () => setJointTarget(Number(slider.value)),
      () => setJointTarget(Number(slider.value), { dispatchIfAuto: true }),
    );
    num.addEventListener("change", () => setJointTarget(Number(num.value), { dispatchIfAuto: true }));

    card.querySelectorAll(".btn-nudge").forEach((btn) => {
      btn.addEventListener("click", () => {
        const [, deltaStr] = btn.dataset.nudge.split(":");
        setJointTarget((appState.targetJointsDeg[idx] ?? 0) + Number(deltaStr), { dispatchIfAuto: true });
      });
    });
  });

  if (hasGripper) {
    const color = JOINT_COLORS[5];
    const gVal = appState.targetGripperPct;
    const card = document.createElement("div");
    card.className = "motor-card";
    card.dataset.gripper = "true";
    card.innerHTML = `
      <div class="motor-head">
        <div class="motor-name-wrap">
          <span class="motor-color-bar" style="background:${color}"></span>
          <div>
            <div class="motor-name">gripper</div>
            <div class="motor-bounds mono">[0% Closed, 100% Open]</div>
          </div>
        </div>
        <div class="motor-telemetry mono">
          <span class="measured-readout" id="m-read-grip">--%</span>
          <button class="btn-nudge" id="btn-grip-close">Close 0%</button>
          <button class="btn-nudge" id="btn-grip-open">Open 100%</button>
        </div>
      </div>
      <div class="motor-slider-row">
        <div class="slider-track-wrap">
          <div class="measured-marker" id="m-tick-grip" style="left:50%"></div>
          <input type="range" id="j-slider-grip" min="0" max="100" step="1" value="${gVal}" />
        </div>
        <input type="number" class="num-input mono" id="j-num-grip" min="0" max="100" step="1" value="${gVal}" />
        <div class="nudge-group">
          <button class="btn-nudge" data-gnudge="-10">-10</button>
          <button class="btn-nudge" data-gnudge="10">+10</button>
        </div>
      </div>
    `;
    container.appendChild(card);

    const gSlider = card.querySelector("#j-slider-grip");
    const gNum = card.querySelector("#j-num-grip");
    const setGripperTarget = (pct, { dispatchIfAuto = false } = {}) => {
      const clamped = Math.round(clamp(pct, 0, 100));
      appState.targetGripperPct = clamped;
      gSlider.value = String(clamped);
      gNum.value = String(clamped);
      card.classList.add("dirty");
      update3dTwin();
      updateSdkSnippet();
      scheduleCompileCheck();
      if (dispatchIfAuto && appState.autoFollowOnRelease) {
        void dispatchSliderRelease("joints", "Gripper slider move");
      }
    };

    bindRangeRelease(
      gSlider,
      () => setGripperTarget(Number(gSlider.value)),
      () => setGripperTarget(Number(gSlider.value), { dispatchIfAuto: true }),
    );
    gNum.addEventListener("change", () => setGripperTarget(Number(gNum.value), { dispatchIfAuto: true }));
    card.querySelector("#btn-grip-close").addEventListener("click", () => setGripperTarget(0, { dispatchIfAuto: true }));
    card.querySelector("#btn-grip-open").addEventListener("click", () => setGripperTarget(100, { dispatchIfAuto: true }));
    card.querySelectorAll("[data-gnudge]").forEach((btn) => {
      btn.addEventListener("click", () =>
        setGripperTarget(appState.targetGripperPct + Number(btn.dataset.gnudge), { dispatchIfAuto: true }),
      );
    });
  }
}

function updateMotorCardTelemetry(arm) {
  const profile = getSelectedArmProfile();
  const specs = profile?.joints || [];
  const measured = arm.measured_joints || [];
  const vel = arm.measured_joint_velocities || [];
  const eff = arm.measured_joint_efforts || [];

  measured.forEach((rad, idx) => {
    const deg = rad2deg(rad);
    const mEl = el(`m-read-${idx}`);
    if (mEl) mEl.textContent = `${deg.toFixed(1)}°`;

    const vEl = el(`v-read-${idx}`);
    if (vEl && idx < vel.length) vEl.textContent = `${rad2deg(vel[idx]).toFixed(0)}°/s`;

    const eVal = Math.abs(eff[idx] ?? 0);
    const eRead = el(`e-read-${idx}`);
    const eBar = el(`e-bar-${idx}`);
    if (eRead) eRead.textContent = `${eVal.toFixed(0)}%`;
    if (eBar) {
      eBar.style.width = `${clamp(eVal, 0, 100)}%`;
      eBar.className = `effort-fill ${eVal > 75 ? "critical" : eVal > 50 ? "high" : ""}`;
    }

    const tick = el(`m-tick-${idx}`);
    const sp = specs[idx];
    if (tick && sp && sp.upper_deg > sp.lower_deg) {
      const pct = clamp(((deg - sp.lower_deg) / (sp.upper_deg - sp.lower_deg)) * 100, 0, 100);
      tick.style.left = `${pct}%`;
    }
  });

  if (arm.gripper_opening != null) {
    const pct = clamp(arm.gripper_opening * 100, 0, 100);
    const gm = el("m-read-grip");
    const gt = el("m-tick-grip");
    if (gm) gm.textContent = `${pct.toFixed(1)}%`;
    if (gt) gt.style.left = `${pct}%`;
  }
}

function scheduleCompileCheck() {
  clearTimeout(compileDebounce);
  compileDebounce = setTimeout(runCompileCheck, 200);
}

async function runCompileCheck() {
  const arm = getSelectedArmState();
  if (!appState.robotId || !arm || appState.targetJointsDeg.length === 0) return;

  const stepArm = buildJointStepPayload(arm);
  try {
    const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/jobs/compile`, {
      method: "POST",
      body: { steps: [{ arms: { [arm.arm]: stepArm } }] },
    });
    const badge = el("compile-status-badge");
    const diag = el("compile-diagnostic");
    if (res.kind === "compiled") {
      badge.textContent = "Verified";
      badge.className = "status-dot-label badge-ok";
      diag.textContent = "";
      diag.className = "compile-diagnostic ok";
    } else {
      const msg = (res.diagnostics || []).map((d) => d.detail).join("; ") || "Rejected by compiler";
      badge.textContent = "Out of Bounds";
      badge.className = "status-dot-label badge-danger";
      diag.textContent = msg;
      diag.className = "compile-diagnostic error";
    }
  } catch (err) {
    el("compile-status-badge").textContent = "Check Err";
    el("compile-status-badge").className = "status-dot-label badge-warn";
  }
}

function buildJointStepPayload(arm) {
  const specs = getSelectedArmProfile()?.joints || [];
  const jointsRad = appState.targetJointsDeg.map((deg, idx) => {
    const rad = deg2rad(deg);
    const sp = specs[idx];
    if (!sp || sp.lower_rad === undefined || sp.upper_rad === undefined) return rad;
    return clamp(rad, sp.lower_rad + 1e-5, sp.upper_rad - 1e-5);
  });
  const payload = {
    kind: "move",
    goal: {
      kind: "joints",
      joints: jointsRad,
    },
    max_joint_speed: deg2rad(appState.speedLimitDegPerSec),
  };
  if (arm.gripper_opening != null) {
    payload.gripper_opening = clamp(appState.targetGripperPct / 100, 0, 1);
  }
  return payload;
}

function maybeFlushPendingAutoMove(arm = getSelectedArmState()) {
  if (!pendingAutoMove) return;
  if (!arm || !isConnectedToSession() || (arm.mode !== "holding" && arm.mode !== "moving")) {
    pendingAutoMove = null;
    activeSliderRunId = null;
    return;
  }
  if (activeMoveInFlight || arm.mode !== "holding") return;
  const next = pendingAutoMove;
  pendingAutoMove = null;
  void dispatchSliderRelease(next.kind, next.purpose);
}

async function cancelActiveSliderMoveIfNeeded(arm) {
  const runId = activeSliderRunId;
  if (!runId || !appState.robotId || arm.mode !== "moving" || cancelingRunId === runId) return;
  cancelingRunId = runId;
  supersededRunIds.add(runId);
  try {
    await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/jobs/${encodeURIComponent(runId)}/cancel`, {
      method: "POST",
      body: {},
    });
  } catch {
    supersededRunIds.delete(runId);
  } finally {
    if (cancelingRunId === runId) cancelingRunId = null;
  }
}

async function dispatchSliderRelease(kind, defaultPurpose) {
  const arm = getSelectedArmState();
  if (!arm || !appState.robotId) return;
  if (!isConnectedToSession() || (arm.mode !== "holding" && arm.mode !== "moving")) {
    showBanner("Click 'Connect & Enable' in the top bar first — releasing a slider will then move the arm.");
    return;
  }
  if (kind === "cartesian" && appState.interactiveRunId) {
    clearTimeout(previewDebounce);
    await runPosePreview();
    return;
  }
  if (activeMoveInFlight || arm.mode === "moving") {
    pendingAutoMove = { kind, purpose: defaultPurpose };
    if (arm.mode === "moving") {
      void cancelActiveSliderMoveIfNeeded(arm);
    }
    return;
  }

  if (kind === "cartesian") {
    clearTimeout(previewDebounce);
    const ok = await runPosePreview();
    if (ok && appState.lastPosePreview?.pose) {
      await moveToPreviewedPose();
    }
    return;
  }
  await executeSliderTargets(defaultPurpose);
}

async function executeSliderTargets(defaultPurpose = "Slider target move") {
  const arm = getSelectedArmState();
  if (!arm || !appState.robotId) return;
  if (!isConnectedToSession() || (arm.mode !== "holding" && arm.mode !== "moving")) {
    showBanner("Connect session and Enable Arm before sending motor targets.");
    return;
  }
  if (activeMoveInFlight) {
    pendingAutoMove = { kind: "joints", purpose: defaultPurpose };
    return;
  }

  activeMoveInFlight = true;
  updateSessionButtons(arm);
  const purpose = el("input-job-purpose").value.trim() || defaultPurpose;
  const stepArm = buildJointStepPayload(arm);

  try {
    const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/jobs/run`, {
      method: "POST",
      body: {
        steps: [{ arms: { [arm.arm]: stepArm } }],
        purpose,
        expected_revisions: { [arm.arm]: arm.revision ?? 0 },
        demonstration_label: purpose,
      },
    });
    activeSliderRunId = res.run_id ? String(res.run_id) : null;
    document.querySelectorAll(".motor-card.dirty").forEach((c) => c.classList.remove("dirty"));
    logEvent(`Dispatched move job ${String(res.run_id).slice(0, 8)} (${purpose})`, "ok");
  } catch (err) {
    showBanner(`Move refused: ${err.message}`);
    logEvent(`Move error: ${err.message}`, "error");
  } finally {
    activeMoveInFlight = false;
    updateSessionButtons();
    maybeFlushPendingAutoMove();
  }
}

// ---------------- Cartesian Pose & Interactive Follow ----------------

function syncCartesianFromState() {
  const arm = getSelectedArmState();
  if (!arm?.tool?.position) return;
  const [x, y, z] = arm.tool.position.map((m) => Math.round(m * 1000));
  appState.cartMm = [x, y, z];
  const yaw = Math.round((rad2deg(arm.tool.orientation?.jaw_yaw_radians ?? 0) + 360) % 360);
  appState.cartYawDeg = yaw;

  el("cart-x").value = String(x);
  el("cart-x-num").value = String(x);
  el("cart-y").value = String(y);
  el("cart-y-num").value = String(y);
  el("cart-z").value = String(z);
  el("cart-z-num").value = String(z);
  el("cart-yaw").value = String(yaw);
  el("cart-yaw-val").textContent = `${yaw}°`;
  schedulePosePreview();
}

function buildOrientationPayload() {
  const arm = getSelectedArmState();
  if (appState.cartApproach === "solver") return null;
  if (appState.cartApproach === "current" && arm?.tool?.quaternion) {
    return { kind: "quaternion", quaternion: arm.tool.quaternion };
  }
  return {
    kind: "grasp",
    approach: appState.cartApproach,
    jaw_yaw_radians: deg2rad(appState.cartYawDeg),
  };
}

function schedulePosePreview() {
  if (!el("chk-cart-live-preview").checked) return;
  clearTimeout(previewDebounce);
  previewDebounce = setTimeout(runPosePreview, 180);
}

async function runPosePreview() {
  const arm = getSelectedArmState();
  if (!arm || !appState.robotId) return false;
  const seq = ++previewRequestSeq;
  const positionMeters = appState.cartMm.map((v) => v / 1000);
  const orient = buildOrientationPayload();

  try {
    const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/pose_previews`, {
      method: "POST",
      body: {
        arm: arm.arm,
        poses: [
          {
            label: "cartesian_panel",
            pose: {
              position: positionMeters,
              orientation: orient,
              max_joint_speed: deg2rad(appState.speedLimitDegPerSec),
            },
          },
        ],
      },
    });
    if (seq !== previewRequestSeq) return false;
    const item = res.results?.[0]?.answer;
    const statusEl = el("ik-preview-status");
    if (!item || item.status === "refused") {
      appState.lastPosePreview = null;
      statusEl.textContent = `Preview refused: ${item?.detail || "No solution"}`;
      statusEl.className = "ik-preview-status error";
      twinController.update({ cartesianTarget: positionMeters, previewJointsRad: null, previewPoints: null });
      updateSessionButtons(arm);
      return false;
    }

    const proj = item.projection;
    const outcome = proj.outcome;
    if (outcome.kind === "unreachable") {
      appState.lastPosePreview = null;
      statusEl.textContent = `Unreachable: ${outcome.reason || "outside workspace"}`;
      statusEl.className = "ik-preview-status error";
      twinController.update({ cartesianTarget: positionMeters, previewJointsRad: null, previewPoints: null });
      updateSessionButtons(arm);
      return false;
    } else {
      const pose = outcome.pose;
      appState.lastPosePreview = { pose, outcomeKind: outcome.kind, positionMeters };
      const limited = outcome.kind === "limited" || outcome.kind === "constrained";
      const shortfall = outcome.advice || (limited ? "Closest reachable pose shown in cyan." : "Reachable exact IK solution.");
      statusEl.textContent = shortfall;
      statusEl.className = `ik-preview-status ${limited ? "warn" : "ok"}`;
      twinController.update({
        cartesianTarget: positionMeters,
        previewJointsRad: pose.joints,
        previewPoints: pose.model_points || null,
      });

      // If interactive streaming is active, push live target!
      if (appState.interactiveRunId) {
        void sendInteractiveTarget(positionMeters, orient);
      }
      updateSessionButtons(arm);
      return true;
    }
  } catch (err) {
    if (seq !== previewRequestSeq) return false;
    el("ik-preview-status").textContent = `Preview error: ${err.message}`;
    el("ik-preview-status").className = "ik-preview-status error";
    return false;
  }
}

async function moveToPreviewedPose() {
  const arm = getSelectedArmState();
  const prev = appState.lastPosePreview;
  if (!arm || !prev?.pose || !appState.robotId) return;
  if (!isConnectedToSession() || (arm.mode !== "holding" && arm.mode !== "moving")) {
    showBanner("Connect session and Enable Arm before sending motor targets.");
    return;
  }
  if (activeMoveInFlight) {
    pendingAutoMove = { kind: "cartesian", purpose: "Cartesian slider move" };
    return;
  }

  activeMoveInFlight = true;
  updateSessionButtons(arm);
  try {
    const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/jobs/run`, {
      method: "POST",
      body: {
        steps: [
          {
            arms: {
              [arm.arm]: {
                kind: "move",
                goal: { kind: "joints", joints: prev.pose.joints },
                max_joint_speed: deg2rad(appState.speedLimitDegPerSec),
                ...(arm.gripper_opening != null ? { gripper_opening: clamp(appState.targetGripperPct / 100, 0, 1) } : {}),
              },
            },
          },
        ],
        purpose: `Cartesian pose move to [${appState.cartMm.join(", ")}] mm`,
        expected_revisions: { [arm.arm]: arm.revision ?? 0 },
      },
    });
    activeSliderRunId = res.run_id ? String(res.run_id) : null;
    logEvent(`Cartesian pose job ${String(res.run_id).slice(0, 8)} started.`, "ok");
  } catch (err) {
    showBanner(`Pose move failed: ${err.message}`);
    logEvent(`Pose move failed: ${err.message}`, "error");
  } finally {
    activeMoveInFlight = false;
    updateSessionButtons();
    maybeFlushPendingAutoMove();
  }
}

async function toggleInteractiveJob() {
  const arm = getSelectedArmState();
  if (!arm || !appState.robotId) return;

  if (appState.interactiveRunId) {
    const runId = appState.interactiveRunId;
    appState.interactiveRunId = null;
    el("btn-interactive-toggle").textContent = "Interactive Follow";
    el("btn-interactive-toggle").className = "btn btn-ghost";
    try {
      await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/interactive/${encodeURIComponent(runId)}/input`, {
        method: "POST",
        body: { kind: "finish" },
      });
      logEvent("Interactive live session finished.", "ok");
    } catch (err) {
      logEvent(`Interactive finish error: ${err.message}`, "error");
    }
    return;
  }

  try {
    const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/interactive/start`, {
      method: "POST",
      body: {
        arm: arm.arm,
        max_joint_speed: deg2rad(appState.speedLimitDegPerSec),
        expected_revision: arm.revision ?? 0,
      },
    });
    appState.interactiveRunId = res.run_id;
    appState.interactiveSeq = 0;
    el("btn-interactive-toggle").textContent = "Stop Interactive Follow";
    el("btn-interactive-toggle").className = "btn btn-warn-ghost";
    logEvent(`Interactive streaming job ${String(res.run_id).slice(0, 8)} active.`, "ok");
  } catch (err) {
    showBanner(`Could not start interactive mode: ${err.message}`);
    logEvent(`Interactive start failed: ${err.message}`, "error");
  }
}

async function sendInteractiveTarget(positionMeters, orient) {
  if (!appState.interactiveRunId || !appState.robotId) return;
  appState.interactiveSeq += 1;
  try {
    await apiJson(
      `/api/robots/${encodeURIComponent(appState.robotId)}/interactive/${encodeURIComponent(appState.interactiveRunId)}/input`,
      {
        method: "POST",
        body: {
          kind: "target",
          sequence: appState.interactiveSeq,
          target: { position: positionMeters, orientation: orient },
        },
      },
    );
  } catch (err) {
    logEvent(`Interactive target error: ${err.message}`, "error");
  }
}

// ---------------- Power & Safety Commands ----------------

async function sendControlCommand(command, { requireRevision = true } = {}) {
  const arm = getSelectedArmState();
  if (!arm || !appState.robotId) return;
  return apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/commands`, {
    method: "POST",
    body: {
      arm: arm.arm,
      command,
      expected_revision: requireRevision ? arm.revision ?? 0 : undefined,
    },
  });
}

async function handleConnectToggle({ throwOnError = false } = {}) {
  if (!appState.robotId) return false;
  try {
    if (isConnectedToSession()) {
      const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/session/disconnect`, {
        method: "POST",
        body: {},
      });
      appState.heldConnection = null;
      appState.session = res.session || appState.session;
      logEvent("Disconnected from robot session.", "info");
    } else {
      const recordRequired = appState.bootstrap?.capabilities?.recording_required ?? true;
      const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/session/connect`, {
        method: "POST",
        body: { record: recordRequired || Boolean(appState.bootstrap?.capabilities?.recording) },
      });
      appState.heldConnection = { connected: true, connection_id: res.connection_id, session: res.session };
      appState.session = res.session;
      hideBanner("session_drop");
      logEvent(`Connected session (${String(res.connection_id).slice(0, 8)}) with live keepalive.`, "ok");
    }
    updateRecordingBadge();
    updateSessionButtons();
    renderSdkDiagnostics();
    return true;
  } catch (err) {
    showBanner(`Session error: ${err.message}`);
    logEvent(`Session error: ${err.message}`, "error");
    if (throwOnError) throw err;
    return false;
  }
}

async function handleEnableArm() {
  try {
    if (!isConnectedToSession()) {
      await handleConnectToggle({ throwOnError: true });
    }
    const res = await sendControlCommand({ kind: "enable" });
    if (res?.status === "refused") throw new Error(res.detail);
    hideBanner();
    logEvent("Arm enabled and holding current pose.", "ok");
  } catch (err) {
    showBanner(`Enable failed: ${err.message}`);
    logEvent(`Enable failed: ${err.message}`, "error");
  }
}

async function handleDisableArm(immediately = false) {
  if (immediately) {
    const ok = window.confirm(
      "Disable in place turns motor torque OFF immediately without returning home. Physically support the arm first! Continue?",
    );
    if (!ok) return;
  }
  try {
    const res = await sendControlCommand({ kind: "disable", immediately });
    if (res?.status === "refused") throw new Error(res.detail);
    logEvent(immediately ? "Arm disabled in place." : "Arm returning home & disabling.", "ok");
  } catch (err) {
    showBanner(`Disable failed: ${err.message}`);
    logEvent(`Disable failed: ${err.message}`, "error");
  }
}

async function handleEstop() {
  if (!appState.robotId) return;
  if (appState.interactiveRunId) {
    appState.interactiveRunId = null;
    el("btn-interactive-toggle").textContent = "Interactive Follow";
    el("btn-interactive-toggle").className = "btn btn-ghost";
  }
  try {
    await sendControlCommand({ kind: "stop" }, { requireRevision: false });
    showBanner("E-STOP dispatched — active motion halted and arm holding.", "info");
    logEvent("E-STOP sent to RUA server.", "ok");
  } catch (err) {
    showBanner(`E-STOP error: ${err.message}`);
    logEvent(`E-STOP error: ${err.message}`, "error");
  }
}

// ---------------- CAMERA FEED (Multi-Room LiveKit + JPEG Fallback in Main Frame) ----------------

function discoverCamerasFromBootstrap(boot) {
  const map = new Map();
  for (const cam of boot.cameras || []) {
    if (cam?.name) map.set(cam.name, { name: cam.name, available: Boolean(cam.available) });
  }
  for (const name of boot.shared_camera_names || []) {
    if (name && !map.has(name)) map.set(name, { name, available: true });
  }
  appState.cameras = Array.from(map.values()).sort((a, b) => a.name.localeCompare(b.name));
  if (!appState.pinnedCamera || !map.has(appState.pinnedCamera)) {
    appState.pinnedCamera = appState.cameras[0]?.name || null;
  }
  renderSpotlightSelect();
}

async function setupCamerasAndLiveKit(robotId) {
  const setupSeq = ++appState.livekitSetupSeq;
  stopCameraConnections();

  const useLivekit = appState.cameraTransport !== "jpeg" && Boolean(window.LivekitClient);
  if (useLivekit) {
    try {
      setLivekitStatus("connecting");
      attachCameraMediaFeeds();
      const access = await apiJson(`/api/robots/${encodeURIComponent(robotId)}/media/access-token`);
      if (appState.robotId !== robotId || appState.livekitSetupSeq !== setupSeq) return;

      const roomsToJoin = [];
      if (access.server_url && access.token) {
        roomsToJoin.push({ name: "__primary__", server_url: access.server_url, token: access.token });
      }
      for (const sc of access.shared_cameras || []) {
        if (sc?.name && sc.server_url && sc.token) {
          roomsToJoin.push({ name: sc.name, server_url: sc.server_url, token: sc.token });
        }
      }

      await Promise.all(roomsToJoin.map((entry) => connectLivekitRoom(robotId, entry, setupSeq)));
      if (appState.robotId !== robotId || appState.livekitSetupSeq !== setupSeq) return;
      setLivekitStatus("connected");
    } catch (err) {
      if (appState.robotId !== robotId || appState.livekitSetupSeq !== setupSeq) return;
      console.warn("LiveKit connection error; falling back to JPEG streams:", err);
      setLivekitStatus("fallback");
    }
  } else {
    setLivekitStatus(appState.cameraTransport === "jpeg" ? "jpeg" : "fallback");
  }

  if (appState.robotId === robotId && appState.livekitSetupSeq === setupSeq) {
    attachCameraMediaFeeds();
  }
}

function setLivekitStatus(state) {
  appState.livekitStatus = state;
  renderCameraInfo();
}

async function connectLivekitRoom(robotId, entry, setupSeq) {
  const { Room, RoomEvent, Track, VideoQuality } = window.LivekitClient;
  // Keep adaptiveStream disabled so small sidebar tiles or hidden views never trigger low-res SFU downgrades.
  const room = new Room({ adaptiveStream: false, ...metadataOptions() });
  appState.livekitRooms.push(room);

  const preferHighQuality = (pub) => {
    try {
      if (!pub) return;
      const isVideo = pub.kind === Track.Kind.Video || pub.track?.kind === Track.Kind.Video;
      if (!isVideo) return;
      if (typeof pub.setEnabled === "function") pub.setEnabled(true);
      if (typeof pub.setVideoQuality === "function" && VideoQuality?.HIGH !== undefined) {
        pub.setVideoQuality(VideoQuality.HIGH);
      }
    } catch {
      // Ignore if publication does not expose quality controls
    }
  };

  // A shared camera has its own named room; its publisher ID can differ from that name.
  const cameraName = (participant) => entry.name === "__primary__" ? participant.identity : entry.name;
  const handleTrack = (track, pub, participant) => {
    if (
      track.kind !== Track.Kind.Video
      || appState.robotId !== robotId
      || appState.livekitSetupSeq !== setupSeq
    ) {
      return;
    }
    preferHighQuality(pub);
    const camName = cameraName(participant);
    appState.livekitTracks.set(camName, { track, room, publication: pub || null });
    if (!appState.cameras.some((c) => c.name === camName)) {
      appState.cameras.push({ name: camName, available: true });
      appState.cameras.sort((a, b) => a.name.localeCompare(b.name));
      if (!appState.pinnedCamera) appState.pinnedCamera = camName;
      renderSpotlightSelect();
    }
    attachCameraMediaFeeds();
  };

  room.on(RoomEvent.TrackSubscribed, (track, pub, participant) => handleTrack(track, pub, participant));
  room.on(RoomEvent.TrackUnsubscribed, (track, _pub, participant) => {
    const camName = cameraName(participant);
    const cur = appState.livekitTracks.get(camName);
    if (cur?.track === track) {
      appState.livekitTracks.delete(camName);
      attachCameraMediaFeeds();
    }
  });
  room.on(RoomEvent.Reconnecting, () => {
    if (appState.livekitSetupSeq === setupSeq) sync.reset();
    if (appState.robotId === robotId && appState.livekitSetupSeq === setupSeq) setLivekitStatus("connecting");
  });
  room.on(RoomEvent.Reconnected, () => {
    if (appState.robotId === robotId && appState.livekitSetupSeq === setupSeq) {
      for (const p of room.remoteParticipants.values()) {
        for (const pub of p.trackPublications.values()) preferHighQuality(pub);
      }
      setLivekitStatus("connected");
      attachCameraMediaFeeds();
    }
  });
  room.on(RoomEvent.Disconnected, () => {
    if (appState.robotId !== robotId || appState.livekitSetupSeq !== setupSeq) return;
    for (const [cname, meta] of Array.from(appState.livekitTracks.entries())) {
      if (meta.room === room) appState.livekitTracks.delete(cname);
    }
    if (appState.livekitTracks.size === 0 && appState.cameraTransport === "auto") {
      setLivekitStatus("fallback");
    }
    attachCameraMediaFeeds();
  });

  await room.connect(entry.server_url, entry.token);
  if (appState.robotId !== robotId || appState.livekitSetupSeq !== setupSeq) {
    try {
      room.disconnect();
    } catch {
      // ignore
    }
    return;
  }
  for (const p of room.remoteParticipants.values()) {
    for (const pub of p.trackPublications.values()) {
      preferHighQuality(pub);
      if (pub.track && pub.kind === Track.Kind.Video) {
        handleTrack(pub.track, pub, p);
      }
    }
  }
}

function stopCameraConnections() {
  sync.reset();
  appState.livekitTracks.clear();
  for (const feed of appState.cameraFeeds.values()) {
    feed.stop();
    feed.tile.remove();
  }
  appState.cameraFeeds.clear();
  for (const room of appState.livekitRooms) {
    try {
      Promise.resolve(room.disconnect()).catch(() => {}).finally(() => {
        try { room.dispose?.(); } catch {}
      });
    } catch {
      // ignore
    }
  }
  appState.livekitRooms = [];
}

function cameraLabel(name) {
  if (name === "overhead") return "Overhead";
  if (name === "wormeye") return "Worm’s eye";
  return name;
}

function renderSpotlightSelect() {
  const sel = el("spotlight-cam-select");
  if (!sel) return;
  sel.innerHTML = "";
  if (appState.cameras.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No camera";
    sel.appendChild(opt);
  } else {
    for (const c of appState.cameras) {
      const opt = document.createElement("option");
      opt.value = c.name;
      opt.textContent = cameraLabel(c.name);
      sel.appendChild(opt);
    }
  }
  if (appState.pinnedCamera) sel.value = appState.pinnedCamera;
}

function renderCameraInfo() {
  const feed = appState.cameraFeeds.get(appState.pinnedCamera);
  const badge = el("livekit-status-badge");
  const mode = el("spotlight-cam-mode");
  const state = feed?.tile.dataset.state;
  badge.textContent = state === "waiting" ? "Connecting" : feed?.mode || "--";
  badge.className = `status-dot-label badge-${state === "live" ? "ok" : state === "offline" ? "warn" : "info"}`;
  mode.textContent = feed?.details || "";
  mode.classList.toggle("res-low-text", Boolean(feed?.lowRes));
  mode.title = feed?.lowRes ? "Low-resolution source. Use + Cam to add an HD phone or webcam." : "";
}

function updateCameraResolutionUI(feed, width, height, fps = "") {
  const offline = fps === "offline";
  const resolution = width && height ? `${width}×${height}` : "";
  const details = [resolution, fps].filter(Boolean).join(" · ");
  if (feed.details === details) return;
  feed.details = details;
  feed.lowRes = width > 0 && width <= 320;
  feed.tile.dataset.state = offline ? "offline" : resolution ? "live" : "waiting";
  feed.placeholder.hidden = Boolean(resolution);
  feed.placeholder.textContent = offline ? "Offline · retrying…" : "Connecting…";
  feed.tile.title = `${feed.name} · ${feed.mode}${details ? ` · ${details}` : ""}`;
  if (appState.pinnedCamera === feed.name) renderCameraInfo();
  if (feed.lowRes && !appState.lowResWarnedCameras.has(feed.name)) {
    appState.lowResWarnedCameras.add(feed.name);
    logEvent(`Camera '${feed.name}' upstream source is ${resolution} (click + Cam to add an HD feed).`);
  }
}

function createCameraFeed(name) {
  const tile = document.createElement("button");
  tile.type = "button";
  tile.className = "camera-tile";
  tile.dataset.camera = name;
  tile.setAttribute("aria-label", `Select ${cameraLabel(name)} camera`);
  const label = document.createElement("span");
  label.className = "camera-label";
  label.textContent = cameraLabel(name);
  const placeholder = document.createElement("span");
  placeholder.className = "cam-offline-msg";
  tile.append(label, placeholder);
  tile.addEventListener("click", () => {
    const select = el("spotlight-cam-select");
    if (select.disabled || select.value === name) return;
    select.value = name;
    // Use the normal selection path, including the planner's camera-change safeguards.
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  return { name, tile, placeholder };
}

function attachCameraMediaFeeds() {
  const slot = el("spotlight-media-slot");
  const { cameras, cameraFeeds, pinnedCamera } = appState;
  slot.dataset.count = cameras.length;
  const empty = slot.querySelector(".empty-state");
  empty.hidden = cameras.length > 0;
  if (!cameras.length) empty.textContent = "No cameras configured. Use + Cam to add one.";

  // Change the visual order, not the DOM order: moving a playing video can interrupt it.
  cameras.forEach(({ name }, index) => {
    const track = appState.livekitTracks.get(name)?.track;
    let feed = cameraFeeds.get(name);
    if (!feed || feed.track !== track) {
      feed?.stop();
      feed?.tile.remove();
      feed = createCameraFeed(name);
      cameraFeeds.set(name, feed);
      slot.appendChild(feed.tile);
      feed.track = track;
      feed.mode = track ? "LiveKit" : "JPEG";
      updateCameraResolutionUI(feed, 0, 0);
      feed.stop = track ? startLivekitStream(feed) : startJpegStreamForCamera(feed);
    }
    const pinned = name === pinnedCamera;
    feed.tile.style.order = pinned ? -1 : index;
    feed.tile.setAttribute("aria-pressed", String(pinned));
  });
  renderCameraInfo();
}

function startLivekitStream(feed) {
  const video = document.createElement("video");
  video.autoplay = true;
  video.muted = true;
  video.playsInline = true;
  feed.tile.appendChild(video);
  feed.track.attach(video);
  const stopTiming = sync.video(feed, video);

  let lastFrames = 0;
  let lastCheckedAt = performance.now();
  const syncResolution = () => updateCameraResolutionUI(feed, video.videoWidth, video.videoHeight);
  video.addEventListener("playing", syncResolution);
  video.addEventListener("resize", syncResolution);
  const timer = setInterval(() => {
    const quality = video.getVideoPlaybackQuality?.();
    if (!quality || !video.videoWidth) return;
    const now = performance.now();
    const fps = (quality.totalVideoFrames - lastFrames) * 1000 / (now - lastCheckedAt);
    lastFrames = quality.totalVideoFrames;
    lastCheckedAt = now;
    updateCameraResolutionUI(feed, video.videoWidth, video.videoHeight, `${fps.toFixed(1)} fps`);
  }, 1000);

  return () => {
    clearInterval(timer);
    stopTiming();
    video.removeEventListener("playing", syncResolution);
    video.removeEventListener("resize", syncResolution);
    try {
      feed.track.detach(video);
    } catch {
      // The room may have already removed this track on disconnect.
    }
  };
}

function startJpegStreamForCamera(feed) {
  const { name: camName, tile } = feed;
  let prevUrl = null;
  let frameCount = 0;
  let fpsTimer = performance.now();
  let lastFpsText = "";
  const spotImg = document.createElement("img");
  spotImg.alt = `${camName} camera`;
  spotImg.hidden = true;
  tile.appendChild(spotImg);
  let captureHeader;
  let captureExtra = {};
  spotImg.onload = () => {
    sync.jpeg(feed, spotImg, captureHeader, captureExtra);
    spotImg.hidden = false;
    updateCameraResolutionUI(feed, spotImg.naturalWidth, spotImg.naturalHeight, lastFpsText);
  };

  const controller = new AbortController();
  const loop = async () => {
    while (!controller.signal.aborted) {
      const t0 = performance.now();
      try {
        const res = await fetch(
          `/api/robots/${encodeURIComponent(appState.robotId)}/cameras/${encodeURIComponent(camName)}?t=${Date.now()}`,
          { cache: "no-store", signal: controller.signal },
        );
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        if (controller.signal.aborted) return;
        const url = URL.createObjectURL(blob);
        captureHeader = res.headers.get("X-Captured-At-Unix-Ns");
        captureExtra = {
          frameId: res.headers.get("X-Frame-Id"),
          source: res.headers.get("X-Timestamp-Source"),
          kind: res.headers.get("X-Timestamp-Kind"),
        };
        spotImg.src = url;
        if (prevUrl) URL.revokeObjectURL(prevUrl);
        prevUrl = url;

        frameCount += 1;
        const elapsed = (performance.now() - fpsTimer) / 1000;
        if (elapsed >= 1.0) {
          lastFpsText = `${(frameCount / elapsed).toFixed(1)} fps`;
          frameCount = 0;
          fpsTimer = performance.now();
        }
        const dt = performance.now() - t0;
        await new Promise((r) => setTimeout(r, Math.max(10, 90 - dt)));
      } catch (err) {
        if (controller.signal.aborted) return;
        sync.clear(feed.name);
        spotImg.hidden = true;
        updateCameraResolutionUI(feed, 0, 0, "offline");
        await new Promise((r) => setTimeout(r, 500));
      }
    }
  };
  // Give LiveKit a chance to subscribe before polling every camera for JPEGs.
  // Only a missing track needs the fallback; explicit JPEG mode starts immediately.
  const pending = setTimeout(loop, appState.livekitStatus === "connecting" ? 1500 : 0);
  return () => {
    clearTimeout(pending);
    controller.abort();
    sync.clear(feed.name);
    spotImg.onload = null;
    if (prevUrl) URL.revokeObjectURL(prevUrl);
  };
}

function downloadSnapshot(camName) {
  if (!appState.robotId || !camName) return;
  const link = document.createElement("a");
  link.href = `/api/robots/${encodeURIComponent(appState.robotId)}/cameras/${encodeURIComponent(camName)}`;
  link.download = `${camName}-${Date.now()}.jpg`;
  link.click();
}

// ---------------- Telemetry Charts (60fps HTML5 Canvas) ----------------

function drawTelemetryChart() {
  const canvas = el("telemetry-canvas");
  if (!canvas) return;
  const rect = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(240, Math.floor(rect.width));
  const h = Math.max(120, Math.floor(rect.height));
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
    canvas.width = w * dpr;
    canvas.height = h * dpr;
  }

  const ctx = canvas.getContext("2d");
  ctx.save();
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);

  const nowSec = Date.now() / 1000;
  const winSec = appState.telemetryWindowSec;
  const minTs = nowSec - winSec;
  const pts = appState.samples.filter((s) => s.ts >= minTs);

  const pad = { l: 42, r: 12, t: 10, b: 18 };
  const pw = w - pad.l - pad.r;
  const ph = h - pad.t - pad.b;

  let yMin = -180;
  let yMax = 180;
  let unit = "°";
  if (appState.chartMode === "kinematics") {
    yMin = -150;
    yMax = 150;
    unit = "";
  } else if (appState.chartMode === "gripper") {
    yMin = 0;
    yMax = 100;
    unit = "%";
  }

  const xFor = (ts) => pad.l + ((ts - minTs) / winSec) * pw;
  const yFor = (v) => pad.t + (1 - (clamp(v, yMin, yMax) - yMin) / (yMax - yMin)) * ph;

  // Grid & Y labels
  ctx.strokeStyle = "rgba(255, 255, 255, 0.05)";
  ctx.fillStyle = "#6e7687";
  ctx.font = "10px monospace";
  ctx.lineWidth = 1;
  const ticks = appState.chartMode === "gripper" ? [0, 25, 50, 75, 100] : [-150, -90, 0, 90, 150];
  for (const tv of ticks) {
    const yy = yFor(tv);
    ctx.beginPath();
    ctx.moveTo(pad.l, yy);
    ctx.lineTo(w - pad.r, yy);
    ctx.stroke();
    ctx.fillText(`${tv}${unit}`, 4, yy + 3);
  }

  const jointNames = appState.robotState?.joint_names || [];
  const legendItems = [];

  if (pts.length >= 2) {
    if (appState.chartMode === "angles") {
      jointNames.forEach((jname, jIdx) => {
        const col = JOINT_COLORS[jIdx % JOINT_COLORS.length];
        legendItems.push({ label: jname, color: col });

        // Measured solid
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        pts.forEach((s, i) => {
          const x = xFor(s.ts);
          const y = yFor(s.measuredDeg[jIdx] ?? 0);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();

        // Commanded dotted
        if (appState.showCommanded) {
          ctx.save();
          ctx.setLineDash([2, 3]);
          ctx.strokeStyle = col;
          ctx.globalAlpha = 0.65;
          ctx.beginPath();
          let started = false;
          pts.forEach((s) => {
            if (s.commandedDeg[jIdx] === undefined) return;
            const x = xFor(s.ts);
            const y = yFor(s.commandedDeg[jIdx]);
            if (!started) {
              ctx.moveTo(x, y);
              started = true;
            } else ctx.lineTo(x, y);
          });
          ctx.stroke();
          ctx.restore();
        }

        // Slider target horizontal dashed line
        if (appState.showTarget && appState.targetJointsDeg[jIdx] !== undefined) {
          ctx.save();
          ctx.setLineDash([5, 5]);
          ctx.strokeStyle = col;
          ctx.globalAlpha = 0.4;
          const ty = yFor(appState.targetJointsDeg[jIdx]);
          ctx.beginPath();
          ctx.moveTo(pad.l, ty);
          ctx.lineTo(w - pad.r, ty);
          ctx.stroke();
          ctx.restore();
        }
      });
    } else if (appState.chartMode === "kinematics") {
      // 80% load warning threshold line
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(244, 63, 94, 0.55)";
      const ly = yFor(80);
      ctx.beginPath();
      ctx.moveTo(pad.l, ly);
      ctx.lineTo(w - pad.r, ly);
      ctx.stroke();
      ctx.restore();

      jointNames.forEach((jname, jIdx) => {
        const col = JOINT_COLORS[jIdx % JOINT_COLORS.length];
        legendItems.push({ label: `${jname} vel / load`, color: col });

        // Velocity solid
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        pts.forEach((s, i) => {
          const x = xFor(s.ts);
          const y = yFor(s.velocitiesDeg[jIdx] ?? 0);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();

        // Effort dashed
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = col;
        ctx.globalAlpha = 0.7;
        ctx.beginPath();
        pts.forEach((s, i) => {
          const x = xFor(s.ts);
          const y = yFor(s.efforts[jIdx] ?? 0);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
        ctx.restore();
      });
    } else if (appState.chartMode === "gripper") {
      legendItems.push({ label: "Gripper Opening (%)", color: JOINT_COLORS[5] });
      ctx.strokeStyle = JOINT_COLORS[5];
      ctx.lineWidth = 2;
      ctx.beginPath();
      let started = false;
      pts.forEach((s) => {
        if (s.gripperPct == null) return;
        const x = xFor(s.ts);
        const y = yFor(s.gripperPct);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else ctx.lineTo(x, y);
      });
      ctx.stroke();
    }
  } else {
    ctx.fillStyle = "#8ea0bf";
    ctx.font = "12px sans-serif";
    ctx.fillText("Collecting live telemetry samples…", pad.l + 10, pad.t + 26);
  }

  ctx.restore();

  const legend = el("telemetry-legend");
  if (legend && legend.dataset.key !== `${appState.chartMode}:${legendItems.length}`) {
    legend.dataset.key = `${appState.chartMode}:${legendItems.length}`;
    legend.innerHTML = legendItems
      .map(
        (it) =>
          `<span class="legend-item"><span class="legend-swatch" style="background:${it.color}"></span>${escapeHtml(it.label)}</span>`,
      )
      .join("");
  }
}

function update3dTwin() {
  if (!twinController) return;
  twinController.update({
    state: appState.robotState,
    armName: appState.armName,
    targetJointsRad: appState.targetJointsDeg.map(deg2rad),
    targetGripper: appState.targetGripperPct / 100,
    previewJointsRad: appState.lastPosePreview?.pose?.joints || null,
    previewPoints: appState.lastPosePreview?.pose?.model_points || null,
    cartesianTarget: appState.lastPosePreview?.positionMeters || null,
    showCommanded: appState.showCommanded,
    showTarget: appState.showTarget,
  });
}

// ---------------- Presets, Diagnostics & Code Snippet ----------------

function updateSpeedReadout() {
  const deg = appState.speedLimitDegPerSec;
  el("speed-limit-readout").textContent = `${deg.toFixed(1)} °/s (${deg2rad(deg).toFixed(2)} rad/s)`;
}

function getPresetsKey() {
  return `rua-studio-presets:${appState.robotId || "default"}`;
}

function renderPresets() {
  const row = el("presets-row");
  if (!row) return;
  let presets = [];
  try {
    presets = JSON.parse(localStorage.getItem(getPresetsKey()) || "[]");
  } catch {
    presets = [];
  }
  row.innerHTML = "";
  for (const p of presets) {
    const chip = document.createElement("button");
    chip.className = "preset-chip";
    chip.textContent = p.name;
    chip.title = `Load preset: ${p.jointsDeg.join("°, ")}°`;
    chip.addEventListener("click", () => {
      appState.targetJointsDeg = [...p.jointsDeg];
      appState.targetGripperPct = p.gripperPct ?? 50;
      const arm = getSelectedArmState();
      const profile = getSelectedArmProfile();
      buildMotorSlidersDOM(profile?.joints || [], arm?.gripper_opening != null);
      scheduleCompileCheck();
      updateSdkSnippet();
      update3dTwin();
    });
    row.appendChild(chip);
  }
}

function saveCurrentPreset() {
  const name = window.prompt("Name for this joint preset:", `Pose ${new Date().toLocaleTimeString()}`);
  if (!name) return;
  let presets = [];
  try {
    presets = JSON.parse(localStorage.getItem(getPresetsKey()) || "[]");
  } catch {
    presets = [];
  }
  presets.push({
    name: name.trim(),
    jointsDeg: [...appState.targetJointsDeg],
    gripperPct: appState.targetGripperPct,
  });
  localStorage.setItem(getPresetsKey(), JSON.stringify(presets.slice(-8)));
  renderPresets();
}

let beforePlanner;
function switchControlTab(target) {
  const planning = target === "planner";
  if (planning !== document.body.classList.contains("planning")) {
    document.body.classList.toggle("planning", planning);
    if (planning) beforePlanner = appState.mainView;
    document.querySelector(`[data-main-view="${planning ? 'camera' : beforePlanner}"]`)?.click();
    history.replaceState(null, "", planning ? "/planner" : "/");
    el("open-planner").setAttribute("aria-pressed", String(planning));
    if (planning && window.matchMedia("(max-width: 739px)").matches && appState.robotId) {
      requestAnimationFrame(() => document.querySelector(".right-dock").scrollIntoView({block: "start"}));
    }
  }
  document.querySelectorAll("[data-control-tab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.controlTab === target);
    b.setAttribute("aria-selected", String(b.dataset.controlTab === target));
  });
  if (target === "joints") {
    appState.lastPosePreview = null;
    update3dTwin();
  }
  document.querySelectorAll(".control-tab-body").forEach((pane) => {
    pane.classList.toggle("active", pane.id === `tab-${target}`);
  });
}

function applyHealthToUI(health) {
  if (!health) return;
  appState.health = health;

  if (Array.isArray(health.robots) && health.robots.length > 0) {
    const sel = el("robot-select");
    for (const r of health.robots) {
      const opt = Array.from(sel?.options || []).find((o) => o.value === r.id);
      if (opt) {
        const label = r.alias || r.location_name || r.id.slice(0, 8);
        opt.textContent = `${label} (${r.readiness || "unknown"})`;
      }
    }
  }

  const sessCheck = health.checks?.session;
  if (sessCheck) {
    const prevConn = isConnectedToSession();
    const nextConn = Boolean(sessCheck.connected);
    if (nextConn) {
      if (!prevConn || appState.heldConnection?.connection_id !== sessCheck.connection_id) {
        appState.heldConnection = {
          connected: true,
          connection_id: sessCheck.connection_id,
          session: appState.session,
        };
      }
      hideBanner("session_drop");
    } else if (prevConn) {
      appState.heldConnection = { connected: false, connection_id: null, session: appState.session };
    }
    if (prevConn !== nextConn) {
      updateRecordingBadge();
      updateSessionButtons();
      renderSdkDiagnostics();
    }
  }

  const camRev = health.checks?.cameras?.cameras_revision;
  if (camRev != null) {
    if (appState.lastCamerasRevision !== null && camRev !== appState.lastCamerasRevision) {
      appState.lastCamerasRevision = camRev;
      void refreshCamerasSilently();
    } else if (appState.lastCamerasRevision === null) {
      appState.lastCamerasRevision = camRev;
    }
  }

  if (
    health.checks?.controller?.readiness === "ready"
    && appState.robotId
    && !appState.metadataRefreshPending
    && Object.keys(appState.bootstrap?.arm_profiles || {}).length === 0
  ) {
    appState.metadataRefreshPending = true;
    void apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/bootstrap`)
      .then((boot) => {
        if (boot.robot_id === appState.robotId && Object.keys(boot.arm_profiles || {}).length > 0) {
          appState.bootstrap = boot;
          syncSlidersFromState({ force: true });
          load3dModelForSelectedArm();
        }
      })
      .catch(() => {})
      .finally(() => {
        appState.metadataRefreshPending = false;
      });
  }

  const status = health.overall_status || "unknown";
  const fixesCount = health.autofix_count || 0;
  const pill = el("health-pill-btn");
  if (pill) {
    if (status === "ok") {
      pill.textContent = fixesCount > 0 ? `HEALTH OK · ${fixesCount} FIXED` : "HEALTH OK";
      pill.className = "status-pill badge-ok health-pill-btn";
    } else if (status === "warn") {
      pill.textContent = "DEGRADED";
      pill.className = "status-pill badge-warn health-pill-btn";
    } else if (status === "error") {
      pill.textContent = "FAULT";
      pill.className = "status-pill badge-danger health-pill-btn";
    } else {
      pill.textContent = "HEALTH --";
      pill.className = "status-pill health-pill-btn";
    }
  }

  const overallBadge = el("health-overall-badge");
  if (overallBadge) {
    overallBadge.textContent = status.toUpperCase();
    overallBadge.className =
      status === "ok"
        ? "status-pill badge-ok"
        : status === "warn"
          ? "status-pill badge-warn"
          : status === "error"
            ? "status-pill badge-danger"
            : "status-pill";
  }

  const sumText = el("health-summary-text");
  if (sumText) sumText.textContent = health.summary || "Monitoring…";

  const metaLine = el("health-meta-line");
  if (metaLine) {
    const checkedTxt = health.checked_at ? new Date(health.checked_at * 1000).toLocaleTimeString() : "--";
    const durTxt = health.duration_ms != null ? `${health.duration_ms} ms` : "--";
    const wdTxt = health.watchdog_running ? "Active" : "Paused";
    const handoff = health.handoff || {};
    const streak = Number(handoff.unhealthy_streak || 0);
    const thresh = Number(handoff.retry_threshold || 3);
    const retryTxt = streak > 0 ? ` · Retries: ${streak}/${thresh}` : "";
    metaLine.textContent = `Watchdog ${wdTxt} · Last check ${checkedTxt} (${durTxt}) · Auto-fixes: ${fixesCount}${retryTxt}`;
  }

  const handoffLine = el("health-handoff-line");
  if (handoffLine) {
    const h = health.handoff || {};
    const last = h.last_handoff;
    handoffLine.classList.remove("active", "error");
    if (last && last.status === "dispatched" && last.conversation_id) {
      const tsTxt = last.ts ? new Date(last.ts * 1000).toLocaleTimeString() : "--";
      handoffLine.classList.add("active");
      handoffLine.title = `Agent conversation://${last.conversation_id}`;
      handoffLine.textContent = `Last agent handoff [${tsTxt}]: ${last.conversation_id.slice(0, 8)} (${last.trigger || "auto"})`;
    } else if (last && last.status === "failed") {
      handoffLine.classList.add("error");
      handoffLine.textContent = `Agent handoff failed: ${last.error || "unknown error"}`;
    } else if (h.auto_handoff_agent) {
      const stateTxt = h.agent_available ? "ready" : "unconfigured";
      handoffLine.textContent = `Auto-handoff armed (${h.retry_threshold || 3} failed checks · Agent ${stateTxt})`;
    } else {
      handoffLine.textContent = "Auto-handoff paused";
    }
  }

  const grid = el("health-checks-grid");
  if (grid && health.checks) {
    const orderedKeys = ["api_auth", "controller", "arm", "session", "telemetry_stream", "cameras"];
    const entries = orderedKeys
      .filter((k) => health.checks[k])
      .map((k) => [k, health.checks[k]]);
    grid.innerHTML = entries
      .map(([, item]) => {
        const st = item.status || "unknown";
        return `<div class="health-check-cell status-${escapeHtml(st)}">
          <div class="health-check-head">
            <span>${escapeHtml(item.label || "")}</span>
            <span class="health-check-state mono">${escapeHtml(st)}</span>
          </div>
          <div class="health-check-detail mono">${escapeHtml(item.detail || "--")}</div>
        </div>`;
      })
      .join("");
  }

  const cfg = health.config;
  if (cfg) {
    if (el("chk-heal-autoconnect")) el("chk-heal-autoconnect").checked = Boolean(cfg.auto_connect_session);
    if (el("chk-heal-session")) el("chk-heal-session").checked = Boolean(cfg.auto_reconnect_session);
    if (el("chk-heal-streams")) el("chk-heal-streams").checked = Boolean(cfg.auto_restart_streams);
    if (el("chk-heal-faults")) el("chk-heal-faults").checked = Boolean(cfg.auto_clear_transient_faults);
    if (el("chk-heal-restore-power")) el("chk-heal-restore-power").checked = Boolean(cfg.auto_restore_power);
    if (el("chk-heal-enable")) el("chk-heal-enable").checked = Boolean(cfg.auto_enable_arm);
    if (el("chk-heal-agent")) el("chk-heal-agent").checked = cfg.auto_handoff_agent !== false;
  }

  const hLog = el("health-log");
  const events = health.events || [];
  if (el("health-log-count")) el("health-log-count").textContent = String(events.length);
  if (hLog) {
    if (events.length === 0) {
      hLog.innerHTML = `<div class="muted">No health events recorded yet.</div>`;
    } else {
      hLog.innerHTML = events
        .map((ev) => {
          const t = ev.ts ? new Date(ev.ts * 1000).toLocaleTimeString() : "--";
          const cls =
            ev.kind === "error"
              ? "log-err"
              : ev.kind === "warn"
                ? "log-warn"
                : ev.kind === "fix"
                  ? "log-fix"
                  : ev.kind === "ok"
                    ? "log-ok"
                    : "";
          const prefix = ev.kind === "fix" ? "[FIX] " : ev.kind === "warn" ? "[WARN] " : "";
          return `<div class="log-entry ${cls}"><span class="log-time">[${escapeHtml(t)}]</span><span>${escapeHtml(prefix + ev.message)}</span></div>`;
        })
        .join("");
    }
  }
}

function renderSdkDiagnostics() {
  const grid = el("sdk-diagnostics-grid");
  if (!grid) return;
  const b = appState.bootstrap;
  const arm = getSelectedArmState();
  const cells = [
    ["Robot ID", appState.robotId || "--"],
    ["Arm ID", arm?.arm || "--"],
    ["Server Instance", b?.instance?.id || "--"],
    ["Held Connection", appState.heldConnection?.connection_id || "Not connected"],
    ["Session ID", appState.session?.id || "None"],
    ["Recording", appState.session?.recording || b?.recording?.name || "None"],
    ["Feedback Sample", arm?.sampled_unix_nano || "--"],
    ["Surface Guard", b?.state?.surface_guard ? `Z=${b.state.surface_guard.surface_height_meters}m (leeway ${b.state.surface_guard.leeway_meters}m)` : "Off"],
  ];
  grid.innerHTML = cells
    .map(
      ([k, v]) =>
        `<div class="diag-cell"><div class="diag-k">${escapeHtml(k)}</div><div class="diag-v mono">${escapeHtml(v)}</div></div>`,
    )
    .join("");
}

function updateSdkSnippet() {
  const pre = el("sdk-snippet-pre");
  if (!pre) return;
  const arm = getSelectedArmState();
  const rads = appState.targetJointsDeg.map((d) => Number(deg2rad(d).toFixed(4)));
  const g = Number((appState.targetGripperPct / 100).toFixed(2));
  const spd = Number(deg2rad(appState.speedLimitDegPerSec).toFixed(3));
  pre.textContent =
`from hebbian_rua import RuaClient
from hebbian_rua.client.contract.server_api import JobJointsGoal, JobMove

async with RuaClient(robot="${appState.robotId || ""}") as client, client.session():
    arm = client.arm("${arm?.arm || "arm"}")
    await arm.enable()
    await arm.run_job([
        JobMove(
            goal=JobJointsGoal(joints=${JSON.stringify(rads)}),
            gripper_opening=${g},
            max_joint_speed=${spd},
        )
    ], purpose="Execute slider pose")`;
}

// ---------------- Event Bindings ----------------

function bindStaticEvents() {
  el("alert-banner-close").addEventListener("click", hideBanner);

  el("robot-select").addEventListener("change", (e) => selectRobot(e.target.value));
  el("arm-select").addEventListener("change", (e) => {
    appState.armName = e.target.value;
    appState.sliderArmKey = null;
    syncSlidersFromState({ force: true });
    syncCartesianFromState();
    load3dModelForSelectedArm();
    applyStateToUI(appState.robotState);
  });

  // Top bar actions
  el("btn-connect-session").addEventListener("click", handleConnectToggle);
  el("btn-enable-arm").addEventListener("click", handleEnableArm);
  el("btn-disable-arm").addEventListener("click", () => handleDisableArm(false));
  el("btn-disable-now").addEventListener("click", () => handleDisableArm(true));
  el("btn-clear-fault").addEventListener("click", async () => {
    try {
      if (!isConnectedToSession()) {
        await handleConnectToggle({ throwOnError: true });
      }
      const res = await sendControlCommand({ kind: "clear_fault" });
      if (res?.status === "refused") throw new Error(res.detail);
      hideBanner("arm_fault");
      logEvent("Fault cleared.", "ok");
    } catch (e) {
      showBanner(`Clear fault failed: ${e.message}`);
      logEvent(`Clear fault failed: ${e.message}`, "error");
    }
  });
  el("btn-approve-recovery").addEventListener("click", async () => {
    try {
      if (!isConnectedToSession()) {
        await handleConnectToggle({ throwOnError: true });
      }
      const res = await sendControlCommand({ kind: "approve_recovery" });
      if (res?.status === "refused") throw new Error(res.detail);
      hideBanner("arm_fault");
      logEvent("Recovery approved.", "ok");
    } catch (e) {
      showBanner(`Approve recovery failed: ${e.message}`);
      logEvent(`Approve recovery failed: ${e.message}`, "error");
    }
  });
  el("btn-estop").addEventListener("click", handleEstop);

  el("health-pill-btn")?.addEventListener("click", () => switchControlTab("health"));

  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      void handleEstop();
    }
  });

  // Main Frame view switcher
  document.querySelectorAll("[data-main-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-main-view]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      appState.mainView = btn.dataset.mainView;
      const stage = el("main-stage");
      stage.className = `main-stage view-${appState.mainView}`;
    });
  });

  el("btn-reset-view").addEventListener("click", () => twinController?.resetCamera());
  el("spotlight-cam-select").addEventListener("change", (e) => {
    appState.pinnedCamera = e.target.value;
    attachCameraMediaFeeds();
  });
  el("btn-spotlight-snap").addEventListener("click", () => downloadSnapshot(appState.pinnedCamera));
  el("btn-spotlight-fs")?.addEventListener("click", () => {
    const container = el("spotlight-container");
    if (document.fullscreenElement) void document.exitFullscreen();
    else void container?.requestFullscreen();
  });

  // Telemetry chart toolbar
  document.querySelectorAll("[data-chart-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-chart-mode]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      appState.chartMode = btn.dataset.chartMode;
      drawTelemetryChart();
    });
  });
  el("chk-show-commanded").addEventListener("change", (e) => {
    appState.showCommanded = e.target.checked;
    update3dTwin();
    drawTelemetryChart();
  });
  el("chk-show-target").addEventListener("change", (e) => {
    appState.showTarget = e.target.checked;
    update3dTwin();
    drawTelemetryChart();
  });
  el("telemetry-window-select").addEventListener("change", (e) => {
    appState.telemetryWindowSec = Number(e.target.value);
    drawTelemetryChart();
  });
  el("btn-pause-telemetry").addEventListener("click", () => {
    appState.telemetryPaused = !appState.telemetryPaused;
    el("btn-pause-telemetry").textContent = appState.telemetryPaused ? "Resume" : "Pause";
  });

  // Cameras controls
  el("camera-transport-select").addEventListener("change", (e) => {
    appState.cameraTransport = e.target.value;
    if (appState.robotId) void setupCamerasAndLiveKit(appState.robotId);
  });
  el("btn-refresh-cameras").addEventListener("click", async () => {
    if (!appState.robotId) return;
    try {
      const cams = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/cameras`);
      appState.bootstrap.cameras = cams;
      discoverCamerasFromBootstrap(appState.bootstrap);
      await setupCamerasAndLiveKit(appState.robotId);
    } catch (err) {
      logEvent(`Camera refresh error: ${err.message}`, "error");
    }
  });

  // Add Camera Modal (timestamp-enabled livekit-cameras publisher)
  let activeInviteUrl = "";
  const clearInviteSecrets = () => {
    activeInviteUrl = "";
    el("invite-url").value = "";
    el("invite-url").type = "password";
    el("btn-toggle-invite-url").textContent = "Reveal";
    el("invite-open-link").href = "#";
    el("invite-local-link").href = "#";
    el("invite-upstream-link").href = "#";
    el("invite-upstream-link").classList.add("hidden");
    el("invite-qr").replaceChildren();
    el("invite-copy-status").textContent = "";
    el("invite-result").classList.add("hidden");
    el("invite-error").classList.add("hidden");
  };
  const updateReplaceWarning = () => {
    const label = el("input-cam-label").value.trim();
    const warn = el("invite-replace-warn");
    const live = label && (appState.livekitTracks.has(label) || appState.cameras.some((c) => c.name === label && c.available));
    if (live) {
      warn.textContent = `'${label}' is currently connected. Starting a new stream with the same name replaces the previous publisher (existing stream stays live until the new one joins).`;
      warn.classList.remove("hidden");
    } else {
      warn.classList.add("hidden");
    }
  };
  const refreshPublisherModalStatus = async () => {
    const strip = el("publisher-status-strip");
    try {
      const url = appState.robotId
        ? `/api/robots/${encodeURIComponent(appState.robotId)}/cameras/sync-status`
        : "/api/publisher/status";
      const data = await apiJson(url);
      const pub = data.publisher || {};
      const clk = data.clock || {};
      const sub = data.subscriber || data.livekit_subscriber || {};
      const hostText = pub.https_running
        ? `HTTPS ${pub.https_page_url} (${pub.tls_mode === "local_ca" ? "local CA" : pub.tls_mode})`
        : pub.external_url
          ? `HTTPS ${pub.external_url}`
          : `Loopback only ${pub.local_page_url || "/cam/"}`;
      const clkText = clk.synced
        ? `UTC ${clk.reference} (${clk.offset_ms >= 0 ? "+" : ""}${clk.offset_ms.toFixed(1)}±${clk.uncertainty_ms.toFixed(1)} ms)`
        : "UTC unsynced";
      const subText = sub.available ? "LK-JPEG on" : "LK-JPEG off";
      strip.textContent = `${hostText} · ${clkText} · ${subText}`;
      for (const preset of ["overhead", "wormeye"]) {
        const badge = el(`preset-status-${preset}`);
        if (!badge) continue;
        const sc = sub.cameras?.[preset];
        const isLive = Boolean(sc?.latest) || appState.livekitTracks.has(preset);
        if (!isLive) {
          badge.textContent = "offline";
        } else if (sc?.latest?.captured_at_unix_ns) {
          badge.textContent = sc.latest.frame_id ? "live · TS+ID" : "live · TS";
        } else {
          badge.textContent = "live · no TS";
        }
      }
    } catch (err) {
      strip.textContent = `Publisher status unavailable: ${err.message}`;
    }
  };
  const closeCamModal = () => {
    clearInviteSecrets();
    el("modal-add-camera").classList.add("hidden");
  };
  el("btn-add-camera").addEventListener("click", () => {
    clearInviteSecrets();
    updateReplaceWarning();
    el("modal-add-camera").classList.remove("hidden");
    void refreshPublisherModalStatus();
  });
  el("btn-close-cam-modal").addEventListener("click", closeCamModal);
  el("modal-add-camera").addEventListener("click", (e) => {
    if (e.target === el("modal-add-camera")) closeCamModal();
  });
  el("input-cam-label").addEventListener("input", updateReplaceWarning);
  document.querySelectorAll("[data-cam-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      el("input-cam-label").value = btn.dataset.camPreset || "";
      updateReplaceWarning();
    });
  });
  el("btn-toggle-invite-url").addEventListener("click", () => {
    const inp = el("invite-url");
    const reveal = inp.type === "password";
    inp.type = reveal ? "text" : "password";
    el("btn-toggle-invite-url").textContent = reveal ? "Hide" : "Reveal";
  });
  el("btn-copy-invite").addEventListener("click", async () => {
    if (!activeInviteUrl) return;
    try {
      await navigator.clipboard.writeText(activeInviteUrl);
      el("invite-copy-status").textContent = "Invite link copied to clipboard.";
    } catch {
      el("invite-copy-status").textContent = "Clipboard blocked — click Reveal and copy manually.";
    }
  });
  el("btn-create-invite").addEventListener("click", async () => {
    const label = el("input-cam-label").value.trim();
    const errBox = el("invite-error");
    errBox.classList.add("hidden");
    if (!/^[a-z0-9_]{1,40}$/.test(label) || label.startsWith("sim_")) {
      errBox.textContent = "Use 1–40 lowercase letters, digits, or underscores (sim_ prefix reserved).";
      errBox.classList.remove("hidden");
      return;
    }
    const btn = el("btn-create-invite");
    btn.disabled = true;
    try {
      const inv = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/media/camera-invites`, {
        method: "POST",
        body: { label },
      });
      activeInviteUrl = inv.url || "";
      el("invite-name").textContent = inv.camera_name || label;
      el("invite-expiry").textContent = inv.expires_sgt ? `exp ${inv.expires_sgt}` : "";
      el("invite-url").type = "password";
      el("invite-url").value = activeInviteUrl;
      el("btn-toggle-invite-url").textContent = "Reveal";
      el("invite-copy-status").textContent = "";
      el("invite-open-link").href = inv.url || "#";
      el("invite-local-link").href = inv.local_url || inv.url || "#";
      const pub = inv.publisher || {};
      el("invite-spec").textContent = `${pub.resolution || "1280x720"} · ${pub.frame_rate || 15} fps · ${pub.timestamps_enabled ? "UTC TS + Frame ID" : "Standard"}`;
      const qrBox = el("invite-qr");
      qrBox.replaceChildren();
      if (inv.qr_code_image) {
        const img = document.createElement("img");
        img.src = inv.qr_code_image;
        img.alt = `Timestamped camera invite QR for ${inv.camera_name || label}`;
        qrBox.appendChild(img);
      } else {
        const msg = document.createElement("span");
        msg.className = "muted";
        msg.textContent = "QR unavailable (run Studio with .venv/bin/python). Use Copy phone link.";
        qrBox.appendChild(msg);
      }
      const tlsNote = el("invite-tls-note");
      const tlsFp = el("invite-tls-fp");
      const caLink = el("invite-ca-link");
      if (pub.tls_mode === "local_ca") {
        tlsNote.textContent = "Phones on the same Wi-Fi connect to the isolated HTTPS publisher (no robot control APIs exposed). On first visit, accept the certificate warning after verifying the SHA-256 fingerprint below, or install the local CA cert. Ensure macOS Firewall allows incoming connections to Python, or pass --publisher-url for a publicly trusted HTTPS host.";
        tlsFp.textContent = pub.cert_fingerprint_sha256 ? `Leaf SHA-256: ${pub.cert_fingerprint_sha256}` : "";
        if (pub.local_ca_url) {
          caLink.href = pub.local_ca_url;
          caLink.classList.remove("hidden");
        } else {
          caLink.classList.add("hidden");
        }
      } else if (pub.tls_mode === "external" || pub.tls_mode === "custom") {
        tlsNote.textContent = `Using ${pub.tls_mode} HTTPS certificate at ${pub.page_url}.`;
        tlsFp.textContent = pub.cert_fingerprint_sha256 ? `SHA-256: ${pub.cert_fingerprint_sha256}` : "";
        caLink.classList.add("hidden");
      } else {
        tlsNote.textContent = "HTTPS listener is off; only webcams on this computer (localhost) have a secure context.";
        tlsFp.textContent = "";
        caLink.classList.add("hidden");
      }
      const upLink = el("invite-upstream-link");
      if (inv.upstream_url) {
        upLink.href = inv.upstream_url;
        upLink.classList.remove("hidden");
      } else {
        upLink.classList.add("hidden");
      }
      el("invite-result").classList.remove("hidden");
      logEvent(`Created timestamped camera invite for '${inv.camera_name}' (token redacted).`, "ok");
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  });

  // Control Console Tabs
  document.querySelectorAll("[data-control-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchControlTab(btn.dataset.controlTab));
  });

  // Health & Auto-Heal Tab Controls
  el("btn-health-check")?.addEventListener("click", async () => {
    if (!appState.robotId) return;
    try {
      const snap = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/health/check`, {
        method: "POST",
        body: { auto_fix: false, probe_camera: true },
      });
      applyHealthToUI(snap);
      logEvent(`Health check completed (${snap.overall_status}).`, snap.overall_status === "ok" ? "ok" : "info");
    } catch (err) {
      logEvent(`Health check failed: ${err.message}`, "error");
    }
  });

  el("btn-health-autofix")?.addEventListener("click", async () => {
    if (!appState.robotId) return;
    try {
      const snap = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/health/autofix`, {
        method: "POST",
        body: {},
      });
      applyHealthToUI(snap);
      if (snap.fixes_applied?.length > 0) {
        logEvent(`Auto-fix applied: ${snap.fixes_applied.join("; ")}`, "ok");
      } else {
        logEvent(`Auto-fix check finished (${snap.summary}).`, "info");
      }
    } catch (err) {
      logEvent(`Auto-fix error: ${err.message}`, "error");
    }
  });

  el("btn-health-escalate")?.addEventListener("click", async () => {
    if (!appState.robotId) return;
    const btn = el("btn-health-escalate");
    if (btn) btn.disabled = true;
    try {
      const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/health/escalate`, {
        method: "POST",
        body: { force: true, trigger: "manual_ui" },
      });
      if (res.health) applyHealthToUI(res.health);
      const cid = res.handoff?.conversation_id;
      if (res.escalated && cid) {
        logEvent(`Handed over to agent (${cid}).`, "warn");
      } else {
        logEvent(`Agent handoff skipped: ${res.skipped_reason || "already active"}`, "info");
      }
    } catch (err) {
      logEvent(`Agent handoff failed: ${err.message}`, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  const pushHealConfig = async () => {
    if (!appState.robotId) return;
    try {
      const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/health/config`, {
        method: "POST",
        body: {
          auto_connect_session: el("chk-heal-autoconnect")?.checked ?? true,
          auto_reconnect_session: el("chk-heal-session").checked,
          auto_restart_streams: el("chk-heal-streams").checked,
          auto_clear_transient_faults: el("chk-heal-faults").checked,
          auto_restore_power: el("chk-heal-restore-power")?.checked ?? true,
          auto_enable_arm: el("chk-heal-enable").checked,
          auto_handoff_agent: el("chk-heal-agent")?.checked ?? true,
        },
      });
      if (res.health) applyHealthToUI(res.health);
    } catch (err) {
      logEvent(`Failed to update auto-heal policy: ${err.message}`, "error");
    }
  };
  [
    "chk-heal-autoconnect",
    "chk-heal-session",
    "chk-heal-streams",
    "chk-heal-faults",
    "chk-heal-restore-power",
    "chk-heal-enable",
    "chk-heal-agent",
  ].forEach((id) => {
    el(id)?.addEventListener("change", pushHealConfig);
  });

  el("btn-health-note")?.addEventListener("click", async () => {
    const inp = el("input-health-note");
    const msg = inp?.value.trim();
    if (!msg || !appState.robotId) return;
    try {
      const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/health/note`, {
        method: "POST",
        body: { kind: "info", message: msg },
      });
      inp.value = "";
      if (res.health) applyHealthToUI(res.health);
    } catch (err) {
      logEvent(`Failed to save health note: ${err.message}`, "error");
    }
  });
  el("input-health-note")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") el("btn-health-note")?.click();
  });

  // Joint Sliders Toolbar
  el("btn-sync-measured").addEventListener("click", () => {
    appState.lastPosePreview = null;
    syncSlidersFromState({ force: true });
  });
  el("btn-zero-pose").addEventListener("click", () => {
    appState.lastPosePreview = null;
    const profile = getSelectedArmProfile();
    const specs = profile?.joints || [];
    appState.targetJointsDeg = specs.map((sp) => clamp(0, sp.lower_deg, sp.upper_deg));
    buildMotorSlidersDOM(specs, getSelectedArmState()?.gripper_opening != null);
    scheduleCompileCheck();
    updateSdkSnippet();
    update3dTwin();
  });
  el("btn-rehome-arm").addEventListener("click", async () => {
    const arm = getSelectedArmState();
    if (!arm || !appState.robotId) return;
    if (!isConnectedToSession() || (arm.mode !== "holding" && arm.mode !== "moving")) {
      showBanner("Connect session and Enable Arm before rehoming.");
      return;
    }
    try {
      const res = await apiJson(`/api/robots/${encodeURIComponent(appState.robotId)}/jobs/run`, {
        method: "POST",
        body: {
          steps: [{ arms: { [arm.arm]: { kind: "rehome" } } }],
          purpose: "Rehome arm to saved enable pose",
          expected_revisions: { [arm.arm]: arm.revision ?? 0 },
        },
      });
      logEvent(`Rehome job ${String(res.run_id || "").slice(0, 8)} submitted.`, "ok");
    } catch (err) {
      showBanner(`Rehome failed: ${err.message}`);
      logEvent(`Rehome failed: ${err.message}`, "error");
    }
  });
  const setAutoFollow = (enabled) => {
    appState.autoFollowOnRelease = enabled;
    el("chk-auto-follow").checked = enabled;
    const cartAuto = el("chk-cart-auto-follow");
    if (cartAuto) cartAuto.checked = enabled;
    if (!enabled) pendingAutoMove = null;
  };
  setAutoFollow(appState.autoFollowOnRelease);
  el("chk-auto-follow").addEventListener("change", (e) => setAutoFollow(e.target.checked));
  el("chk-cart-auto-follow")?.addEventListener("change", (e) => setAutoFollow(e.target.checked));
  el("slider-speed-limit").addEventListener("input", (e) => {
    appState.speedLimitDegPerSec = Number(e.target.value);
    updateSpeedReadout();
    updateSdkSnippet();
  });
  el("btn-execute-joints").addEventListener("click", () => executeSliderTargets());
  el("btn-save-preset").addEventListener("click", saveCurrentPreset);

  // Cartesian Controls
  const bindCartAxis = (axisIdx, rangeId, numId) => {
    const r = el(rangeId);
    const n = el(numId);
    const setVal = (v, { dispatchIfAuto = false } = {}) => {
      appState.cartMm[axisIdx] = Number(v);
      r.value = String(v);
      n.value = String(v);
      if (dispatchIfAuto && appState.autoFollowOnRelease) {
        void dispatchSliderRelease("cartesian", "Cartesian slider move");
      } else {
        schedulePosePreview();
      }
    };
    bindRangeRelease(
      r,
      () => setVal(r.value),
      () => setVal(r.value, { dispatchIfAuto: true }),
    );
    n.addEventListener("change", () => setVal(n.value, { dispatchIfAuto: true }));
  };
  bindCartAxis(0, "cart-x", "cart-x-num");
  bindCartAxis(1, "cart-y", "cart-y-num");
  bindCartAxis(2, "cart-z", "cart-z-num");

  el("cart-approach").addEventListener("change", (e) => {
    appState.cartApproach = e.target.value;
    schedulePosePreview();
  });
  const setCartYaw = (v, { dispatchIfAuto = false } = {}) => {
    appState.cartYawDeg = Number(v);
    el("cart-yaw-val").textContent = `${appState.cartYawDeg}°`;
    if (dispatchIfAuto && appState.autoFollowOnRelease) {
      void dispatchSliderRelease("cartesian", "Cartesian yaw slider move");
    } else {
      schedulePosePreview();
    }
  };
  bindRangeRelease(
    el("cart-yaw"),
    () => setCartYaw(el("cart-yaw").value),
    () => setCartYaw(el("cart-yaw").value, { dispatchIfAuto: true }),
  );
  el("btn-cart-from-current").addEventListener("click", syncCartesianFromState);
  el("btn-cart-preview").addEventListener("click", runPosePreview);
  el("btn-move-pose").addEventListener("click", moveToPreviewedPose);
  el("btn-interactive-toggle").addEventListener("click", toggleInteractiveJob);

  el("btn-copy-snippet").addEventListener("click", async () => {
    await navigator.clipboard.writeText(el("sdk-snippet-pre").textContent);
    logEvent("Copied Python RUA SDK snippet to clipboard.", "ok");
  });
  el("btn-clear-log").addEventListener("click", () => {
    el("event-log").innerHTML = "";
  });

  window.addEventListener("resize", drawTelemetryChart);
  window.addEventListener("online", () => void runClientConnectionWatchdog({ force: true }));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      void runClientConnectionWatchdog();
    }
  });
}

void initApp();
