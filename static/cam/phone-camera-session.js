// Based on Hebbian-Robotics/livekit-cameras (MIT) src/phone-camera-session.ts @ b7a671d.
//
// Preserves:
//   - 720p (1280x720) @ 15 fps target, no simulcast, video-only (no microphone)
//   - Track.Source.Camera, VideoPresets.h720.encoding (maxFramerate: 15)
//   - adaptiveStream: false, dynacast: false
//   - facingMode: "environment" default, remembered lens in localStorage
//   - Automatic & fixed (0/90/180/270) orientation, zoom, screen wake lock
//   - Participant claim locking (never collides with Room viewer)
//
// Adds:
//   - LiveKit native per-frame metadata (`frameMetadata: { worker }` on Room,
//     `frameMetadata: { timestamp: true, frameId: true }` on publishTrack)
//   - UTC-synced metadata worker (`/cam/fm-synced.worker.js`) anchored via
//     main<->worker monotonic ping-pong + Studio SNTP-backed `/cam/api/time`
//   - Automatic reconnection with exponential backoff on unexpected disconnects
//     (stops cleanly on DUPLICATE_IDENTITY, PARTICIPANT_REMOVED, ROOM_DELETED,
//     CLIENT_INITIATED, or expired JWT)
//   - Non-secret diagnostic clock/metadata reporting (only when an invite `rk`
//     is present; never sends the LiveKit token)

import { errorMessage } from "./livekit-url.js";
import { phoneStartError } from "./phone-errors.js";
import { applyZoom, availableCameras, currentZoom, zoomRange } from "./phone-lenses.js";
import { orientedFrameSize } from "./phone-orientation.js";

export const PHONE_CAMERA_FRAME_RATE = 15;
const CHOSEN_CAMERA_KEY = "phone-camera-lens";
const WORKER_URL = "/cam/fm-synced.worker.js";
const MAX_RECONNECT_DELAY_MS = 15_000;
const REPORT_INTERVAL_MS = 4_000;

export function detectTransformSupport() {
  if (typeof window === "undefined") return "unsupported";
  if (typeof window.RTCRtpScriptTransform !== "undefined") return "RTCRtpScriptTransform";
  if (
    typeof window.RTCRtpSender !== "undefined" &&
    typeof window.RTCRtpSender.prototype?.createEncodedStreams === "function"
  ) {
    return "createEncodedStreams";
  }
  return "unsupported";
}

function captureOptions(VideoPresets, deviceId) {
  return {
    ...(deviceId ? { deviceId } : { facingMode: "environment" }),
    resolution: {
      ...VideoPresets.h720.resolution,
      frameRate: PHONE_CAMERA_FRAME_RATE,
    },
  };
}

function rememberedCamera() {
  try {
    return localStorage.getItem(CHOSEN_CAMERA_KEY) ?? undefined;
  } catch {
    return undefined;
  }
}

function rememberCamera(deviceId) {
  try {
    localStorage.setItem(CHOSEN_CAMERA_KEY, deviceId);
  } catch {
    // Streaming works even when browser storage is unavailable.
  }
}

async function createOrientedOutput(LocalVideoTrack, cameraTrack, orientation) {
  const source = document.createElement("video");
  source.muted = true;
  source.playsInline = true;
  source.srcObject = new MediaStream([cameraTrack.mediaStreamTrack]);
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  if (!context || typeof canvas.captureStream !== "function") {
    source.srcObject = null;
    throw new Error("This browser does not support rotating the camera stream");
  }
  let canvasTrack;
  let animationFrame = 0;
  let lastFrameTime = 0;
  const drawFrame = (time) => {
    if (
      source.videoWidth &&
      source.videoHeight &&
      time - lastFrameTime >= 1000 / PHONE_CAMERA_FRAME_RATE
    ) {
      const frame = orientedFrameSize(source.videoWidth, source.videoHeight, orientation);
      if (canvas.width !== frame.width || canvas.height !== frame.height) {
        canvas.width = frame.width;
        canvas.height = frame.height;
      }
      context.save();
      context.translate(canvas.width / 2, canvas.height / 2);
      context.rotate((Number(orientation) * Math.PI) / 180);
      context.drawImage(
        source,
        -source.videoWidth / 2,
        -source.videoHeight / 2,
        source.videoWidth,
        source.videoHeight,
      );
      context.restore();
      lastFrameTime = time;
    }
    animationFrame = requestAnimationFrame(drawFrame);
  };
  try {
    await source.play();
    const initialFrame = orientedFrameSize(
      source.videoWidth || 1280,
      source.videoHeight || 720,
      orientation,
    );
    canvas.width = initialFrame.width;
    canvas.height = initialFrame.height;
    canvasTrack = canvas.captureStream(PHONE_CAMERA_FRAME_RATE).getVideoTracks()[0];
    if (!canvasTrack) throw new Error("Could not create the rotated camera stream");
    const track = new LocalVideoTrack(canvasTrack, undefined, true);
    animationFrame = requestAnimationFrame(drawFrame);
    return {
      track,
      refresh: async () => {
        source.srcObject = new MediaStream([cameraTrack.mediaStreamTrack]);
        await source.play();
      },
      stop: () => {
        cancelAnimationFrame(animationFrame);
        track.stop();
        source.srcObject = null;
      },
    };
  } catch (error) {
    canvasTrack?.stop();
    source.srcObject = null;
    throw error;
  }
}

function isTokenExpired(expiresAt, clock) {
  if (expiresAt === undefined) return false;
  const nowSec = (clock ? clock.nowMs() : Date.now()) / 1000;
  return nowSec >= expiresAt - 2;
}

function isNonRetryableDisconnect(DisconnectReason, reason) {
  if (!DisconnectReason || reason === undefined || reason === null) return false;
  return (
    reason === DisconnectReason.CLIENT_INITIATED ||
    reason === DisconnectReason.DUPLICATE_IDENTITY ||
    reason === DisconnectReason.PARTICIPANT_REMOVED ||
    reason === DisconnectReason.ROOM_DELETED
  );
}

function disconnectReasonLabel(DisconnectReason, reason) {
  if (!DisconnectReason) return "Disconnected.";
  if (reason === DisconnectReason.DUPLICATE_IDENTITY) {
    return "Stopped because another device connected with this same camera name.";
  }
  if (reason === DisconnectReason.PARTICIPANT_REMOVED) {
    return "Removed from the LiveKit room.";
  }
  if (reason === DisconnectReason.ROOM_DELETED) {
    return "The LiveKit room was closed.";
  }
  return "Connection lost.";
}

/** Owns all resources for one camera session, from permission through disconnect. */
export function startCameraSession({
  connection,
  claimRoomConnection,
  preview,
  orientation,
  clock,
  autoReconnect = true,
  onState,
  onStatus,
  onControls,
  onVideoFlow,
  onTelemetry,
}) {
  const LK = window.LivekitClient;
  if (!LK) {
    onStatus("LiveKit client SDK failed to load. Reload this page.");
    onState("idle");
    return null;
  }
  const {
    ConnectionState,
    DefaultReconnectPolicy,
    DisconnectReason,
    LocalVideoTrack,
    Room,
    RoomEvent,
    Track,
    VideoPresets,
    createLocalVideoTrack,
  } = LK;

  const releaseConnection = claimRoomConnection(connection);
  if (!releaseConnection) {
    onStatus("Leave the room in Room viewer or use a separate viewer token in Setup.");
    onState("idle");
    return null;
  }

  const lifetime = new AbortController();
  const { signal } = lifetime;
  let room;
  let worker;
  let camera;
  let publishedTrack;
  let selectedOrientation = orientation;
  let allowAutoReconnect = Boolean(autoReconnect);
  let pendingAdjustment = Promise.resolve();
  let output;
  let wakeLock;
  let controls;
  let sampleTimer;
  let reconnectTimer;
  let reportTimer;
  let reconnectAttempt = 0;
  let reconnectCount = 0;
  let sessionState = "starting";
  let videoFlow = "waiting";
  let workerStats = null;
  let workerOriginDeltaUs = 0; // (mainEpoch - workerEpoch) at the same instant
  let pingSeq = 0;
  const pendingPings = new Map();
  let rtpStats = { width: null, height: null, fps: null, codec: null, encodeMs: null, framesSent: 0 };
  const transformSupport = detectTransformSupport();
  let metadataEnabled = false;
  let lastReportAt = 0;

  function setState(next) {
    sessionState = next;
    onState(next);
  }

  function setFlow(next) {
    videoFlow = next;
    onVideoFlow(next);
  }

  function emitTelemetry() {
    onTelemetry?.({
      transformSupport,
      metadataEnabled,
      workerStats: workerStats ? { ...workerStats } : null,
      rtp: { ...rtpStats },
      orientation: selectedOrientation,
      reconnectCount,
      reconnectAttempt,
      state: sessionState,
      videoFlow,
    });
  }

  function pushClockToWorker({ step = false } = {}) {
    if (!worker || !clock) return;
    const snap = clock.snapshot();
    const offsetUs = snap.synced ? Math.round(snap.offsetUs + workerOriginDeltaUs) : 0;
    worker.postMessage({
      kind: "clockSync",
      data: {
        offsetUs,
        uncertaintyUs: snap.uncertaintyMs !== null ? Math.round(snap.uncertaintyMs * 1000) : null,
        synced: snap.synced,
        utcVerified: snap.utcVerified,
        mode: snap.mode,
        step,
      },
    });
  }

  function pingWorkerClock() {
    if (!worker) return;
    const seq = ++pingSeq;
    pendingPings.set(seq, performance.now());
    worker.postMessage({ kind: "clockPing", seq });
  }

  function createMetadataWorker() {
    if (transformSupport === "unsupported") return undefined;
    try {
      const w = new Worker(WORKER_URL);
      // Use addEventListener so LiveKit's FrameMetadataManager (which assigns
      // worker.onmessage) never overwrites our stats/clockPong listener.
      w.addEventListener("message", (event) => {
        const msg = event.data;
        if (!msg || typeof msg !== "object") return;
        if (msg.kind === "stats" && msg.data) {
          const prevBasis = workerStats?.lastBasis;
          const prevApi = workerStats?.transformApi;
          workerStats = msg.data;
          emitTelemetry();
          if (workerStats.lastBasis !== prevBasis || workerStats.transformApi !== prevApi) {
            void sendClockReport(true);
          }
        } else if (msg.kind === "clockPong") {
          const t0 = pendingPings.get(msg.seq);
          pendingPings.delete(msg.seq);
          if (t0 === undefined) return;
          const t2 = performance.now();
          if (t2 - t0 <= 25) {
            const mainMidEpoch = performance.timeOrigin + (t0 + t2) / 2;
            const workerEpoch = msg.workerOriginMs + msg.workerNowMs;
            workerOriginDeltaUs = Math.round((mainMidEpoch - workerEpoch) * 1000);
            pushClockToWorker();
          }
        }
      });
      w.postMessage({
        kind: "setSourceMode",
        data: { canvasRotated: selectedOrientation !== "automatic" },
      });
      return w;
    } catch (err) {
      console.warn("Could not start frame metadata worker:", err);
      return undefined;
    }
  }

  const unsubscribeClock = clock
    ? clock.subscribe(() => {
        pushClockToWorker();
        pingWorkerClock();
        void sendClockReport(false);
      })
    : () => {};

  async function sendClockReport(force = false) {
    if (!connection.reportKey) return;
    const now = performance.now();
    if (!force && now - lastReportAt < 1500) return;
    lastReportAt = now;
    const snap = clock ? clock.snapshot() : null;
    const payload = {
      state: sessionState === "streaming" && videoFlow === "stalled" ? "stalled" : sessionState,
      metadata_enabled: metadataEnabled,
      clock_synced: Boolean(snap?.synced),
      utc_verified: Boolean(snap?.utcVerified),
      clock_mode: snap?.mode || "unsynced",
      clock_offset_ms: snap?.synced ? snap.offsetMs : null,
      clock_uncertainty_ms: snap?.uncertaintyMs ?? null,
      min_rtt_ms: snap?.minRttMs ?? null,
      jitter_ms: snap?.jitterMs ?? null,
      server_uncertainty_ms: snap?.serverUncertaintyMs ?? null,
      timestamp_basis: workerStats?.lastBasis || "none",
      transform_api: workerStats?.transformApi && workerStats.transformApi !== "unknown"
        ? workerStats.transformApi
        : transformSupport,
      orientation: selectedOrientation,
      frames_stamped: workerStats?.framesStamped ?? 0,
      last_frame_id: workerStats?.lastFrameId ?? 0,
      last_user_timestamp_us: workerStats?.lastUserTimestampUs ?? 0,
      has_capture_time: Boolean(workerStats?.hasCaptureTime),
      fps: rtpStats.fps,
      width: rtpStats.width,
      height: rtpStats.height,
      encode_ms: rtpStats.encodeMs,
      codec: rtpStats.codec,
      reconnect_count: reconnectCount,
    };
    try {
      await fetch("/cam/api/clock-report", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Report-Key": connection.reportKey,
        },
        body: JSON.stringify(payload),
        cache: "no-store",
        credentials: "omit",
        keepalive: force,
      });
    } catch {
      // Diagnostic reporting is best-effort and never interrupts streaming.
    }
  }

  function teardownRoomOnly() {
    clearTimeout(sampleTimer);
    sampleTimer = undefined;
    const oldRoom = room;
    const oldWorker = worker;
    room = undefined;
    worker = undefined;
    pendingPings.clear();
    if (oldRoom) {
      oldRoom
        .off(RoomEvent.Reconnecting, handleReconnecting)
        .off(RoomEvent.Reconnected, handleReconnected)
        .off(RoomEvent.Disconnected, handleDisconnected);
      return oldRoom
        .disconnect(false)
        .catch(() => {})
        .finally(() => {
          try {
            oldRoom.dispose?.();
          } catch {
            // ignore
          }
          try {
            oldWorker?.terminate();
          } catch {
            // ignore
          }
        });
    }
    try {
      oldWorker?.terminate();
    } catch {
      // ignore
    }
    return Promise.resolve();
  }

  function stop({ reportState = "stopped" } = {}) {
    if (signal.aborted) return;
    lifetime.abort();
    clearTimeout(reconnectTimer);
    clearInterval(reportTimer);
    unsubscribeClock();
    sessionState = reportState;
    void sendClockReport(true);
    void wakeLock?.release().catch(() => {});
    if (preview) publishedTrack?.detach(preview);
    output?.stop();
    camera?.stop();
    void teardownRoomOnly().finally(releaseConnection);
  }

  async function keepScreenAwake() {
    if (wakeLock || !("wakeLock" in navigator)) return;
    try {
      const lock = await navigator.wakeLock.request("screen");
      if (signal.aborted || wakeLock) {
        await lock.release();
        return;
      }
      wakeLock = lock;
      lock.addEventListener(
        "release",
        () => {
          if (wakeLock === lock) wakeLock = undefined;
        },
        { once: true },
      );
    } catch {
      // Streaming still works without a wake lock.
    }
  }

  async function updateControls(track) {
    const cameras = await availableCameras().catch(() => []);
    if (signal.aborted) return;
    const device = track.mediaStreamTrack;
    const range = zoomRange(device);
    controls = {
      cameras,
      activeCameraId: device.getSettings().deviceId,
      zoom: range ? { range, value: currentZoom(device) ?? range.min } : null,
    };
    onControls(controls);
  }

  async function changeZoom(value) {
    if (!camera || !controls?.zoom || signal.aborted) return;
    const updated = { ...controls, zoom: { ...controls.zoom, value } };
    controls = updated;
    onControls(updated);
    try {
      await applyZoom(camera.mediaStreamTrack, value);
    } catch {
      if (signal.aborted || controls !== updated) return;
      controls = { ...updated, zoom: null };
      onControls(controls);
    }
  }

  async function restartCamera(deviceId) {
    if (!camera || signal.aborted) return;
    try {
      await camera.restartTrack(
        deviceId ? captureOptions(VideoPresets, { exact: deviceId }) : undefined,
      );
      if (signal.aborted) {
        camera.stop();
        return;
      }
      if (output) {
        await output.refresh();
      } else {
        await publishedTrack?.replaceTrack(camera.mediaStreamTrack, true);
        await publishedTrack?.unmute();
      }
      if (signal.aborted) return;
      if (deviceId) rememberCamera(deviceId);
    } catch (error) {
      if (signal.aborted) return;
      const action = deviceId ? "switch" : "restart";
      onStatus(`Could not ${action} camera: ${errorMessage(error, "unknown error")}`);
    }
    await updateControls(camera);
  }

  function adjust(work) {
    const adjustment = pendingAdjustment.then(work);
    pendingAdjustment = adjustment.catch(() => {});
    return adjustment;
  }

  async function rotateCamera(next) {
    if (!camera || !publishedTrack || signal.aborted || next === selectedOrientation) return;
    const previousTrack = output?.track.mediaStreamTrack ?? camera.mediaStreamTrack;
    const replacement =
      next === "automatic"
        ? undefined
        : await createOrientedOutput(LocalVideoTrack, camera, next);
    if (signal.aborted) {
      replacement?.stop();
      return;
    }
    try {
      await publishedTrack.replaceTrack(
        replacement?.track.mediaStreamTrack ?? camera.mediaStreamTrack,
        true,
      );
    } catch (error) {
      if (!signal.aborted) {
        try {
          await publishedTrack.replaceTrack(previousTrack, true);
        } catch {
          onStatus("Could not restore the camera stream.");
          failSession();
        }
      }
      replacement?.stop();
      throw error;
    }
    if (signal.aborted) {
      replacement?.stop();
      return;
    }
    output?.stop();
    output = replacement;
    selectedOrientation = next;
    worker?.postMessage({
      kind: "setSourceMode",
      data: { canvasRotated: selectedOrientation !== "automatic" },
    });
    emitTelemetry();
    void sendClockReport(true);
  }

  function failSession() {
    if (signal.aborted) return;
    stop({ reportState: "error" });
    onState("idle");
  }

  function handleReconnecting() {
    if (signal.aborted) return;
    setState("reconnecting");
    onStatus("Reconnecting to LiveKit…");
    emitTelemetry();
    void sendClockReport(true);
  }

  function handleReconnected() {
    if (signal.aborted) return;
    reconnectCount += 1;
    reconnectAttempt = 0;
    setState("streaming");
    onStatus("Connected to the room.");
    void clock?.syncNow({ probes: 5, warmup: true, spacingMs: 25 });
    emitTelemetry();
    void sendClockReport(true);
  }

  function scheduleReconnect(reasonText) {
    if (signal.aborted) return;
    if (isTokenExpired(connection.token.expiresAt, clock)) {
      onStatus("This camera link has expired. Create a new invite in RUA Studio (+ Cam).");
      failSession();
      return;
    }
    reconnectAttempt += 1;
    const delay = Math.min(1000 * 2 ** Math.min(reconnectAttempt - 1, 4), MAX_RECONNECT_DELAY_MS);
    setState("reconnecting");
    setFlow("waiting");
    onStatus(`${reasonText} Reconnecting in ${(delay / 1000).toFixed(0)}s (attempt ${reconnectAttempt})…`);
    emitTelemetry();
    void sendClockReport(true);
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(() => {
      if (signal.aborted) return;
      void connectAndPublish({ isReconnect: true });
    }, delay);
  }

  function handleDisconnected(reason) {
    if (signal.aborted) return;
    const label = disconnectReasonLabel(DisconnectReason, reason);
    if (!allowAutoReconnect || isNonRetryableDisconnect(DisconnectReason, reason)) {
      onStatus(`${label} Tap Start streaming to try again.`);
      failSession();
      return;
    }
    void teardownRoomOnly().then(() => {
      if (!signal.aborted) scheduleReconnect(label);
    });
  }

  function resume() {
    if (signal.aborted || document.hidden) return;
    void keepScreenAwake();
    if (camera?.mediaStreamTrack.readyState === "ended") {
      void adjust(() => restartCamera());
    }
    if (sessionState === "reconnecting" && reconnectTimer !== undefined && navigator.onLine) {
      clearTimeout(reconnectTimer);
      reconnectTimer = undefined;
      void connectAndPublish({ isReconnect: true });
    } else if (room?.state === ConnectionState.Disconnected) {
      handleDisconnected(undefined);
    }
  }

  function monitorVideo(track) {
    clearTimeout(sampleTimer);
    let previousFrames = 0;
    let previousEncoded = 0;
    let previousEncodeTime = 0;
    let lastProgress = performance.now();
    let lastSampleAt = performance.now();

    async function sample() {
      const report = await track.getRTCStatsReport().catch(() => undefined);
      if (signal.aborted || publishedTrack !== track) return;
      let frames = 0;
      let encoded = 0;
      let totalEncodeTime = 0;
      let width = null;
      let height = null;
      let codecId = null;
      const codecs = new Map();
      report?.forEach((entry) => {
        if (entry.type === "codec" && entry.id) {
          codecs.set(entry.id, entry.mimeType || null);
        }
        if (entry.type === "outbound-rtp" && entry.kind === "video") {
          if (typeof entry.framesSent === "number") frames += entry.framesSent;
          if (typeof entry.framesEncoded === "number") encoded += entry.framesEncoded;
          if (typeof entry.totalEncodeTime === "number") totalEncodeTime += entry.totalEncodeTime;
          if (typeof entry.frameWidth === "number" && entry.frameWidth > 0) width = entry.frameWidth;
          if (typeof entry.frameHeight === "number" && entry.frameHeight > 0) height = entry.frameHeight;
          if (entry.codecId) codecId = entry.codecId;
        }
      });
      const now = performance.now();
      const dtSec = Math.max(0.1, (now - lastSampleAt) / 1000);
      const fps = frames >= previousFrames ? (frames - previousFrames) / dtSec : 0;
      const dEnc = encoded - previousEncoded;
      const encodeMs =
        dEnc > 0 && totalEncodeTime >= previousEncodeTime
          ? ((totalEncodeTime - previousEncodeTime) / dEnc) * 1000
          : rtpStats.encodeMs;
      const settings = track.mediaStreamTrack?.getSettings?.() || {};
      rtpStats = {
        width: width || settings.width || null,
        height: height || settings.height || null,
        fps: Math.round(fps * 10) / 10,
        codec: (codecId && codecs.get(codecId)) || rtpStats.codec,
        encodeMs: encodeMs !== null ? Math.round(encodeMs * 10) / 10 : null,
        framesSent: frames,
      };
      if (frames > previousFrames) {
        lastProgress = now;
        setFlow("sending");
      } else if (now - lastProgress >= 4000) {
        setFlow("stalled");
      }
      previousFrames = frames;
      previousEncoded = encoded;
      previousEncodeTime = totalEncodeTime;
      lastSampleAt = now;
      emitTelemetry();
      sampleTimer = setTimeout(() => void sample(), 1000);
    }
    void sample();
  }

  async function connectAndPublish({ isReconnect = false } = {}) {
    let stage = "connect";
    try {
      if (isTokenExpired(connection.token.expiresAt, clock)) {
        throw new Error("Invite token expired");
      }
      if (camera?.mediaStreamTrack.readyState === "ended") {
        await restartCamera();
      }
      // Create a fresh LocalVideoTrack wrapper when reconnecting so sender state is clean,
      // while keeping the underlying MediaStreamTrack open (no extra permission prompt).
      if (isReconnect) {
        if (preview) publishedTrack?.detach(preview);
        publishedTrack = new LocalVideoTrack(
          output?.track.mediaStreamTrack ?? camera.mediaStreamTrack,
          undefined,
          true,
        );
        if (preview) publishedTrack.attach(preview);
      }

      worker = createMetadataWorker();
      metadataEnabled = Boolean(worker);
      if (worker) {
        pushClockToWorker({ step: true });
        pingWorkerClock();
      }

      const reconnectPolicy = DefaultReconnectPolicy
        ? new DefaultReconnectPolicy([0, 500, 1000, 2000, 4000, 8000, 12000])
        : undefined;
      room = new Room({
        adaptiveStream: false,
        dynacast: false,
        stopLocalTrackOnUnpublish: false,
        ...(reconnectPolicy ? { reconnectPolicy } : {}),
        ...(worker ? { frameMetadata: { worker } } : {}),
      });
      await room.connect(connection.serverUrl, connection.token.value, {
        autoSubscribe: false,
      });
      if (signal.aborted) {
        await teardownRoomOnly();
        return;
      }

      stage = "publish";
      await room.localParticipant.publishTrack(publishedTrack, {
        name: connection.token.identity,
        source: Track.Source.Camera,
        simulcast: false,
        videoEncoding: {
          ...VideoPresets.h720.encoding,
          maxFramerate: PHONE_CAMERA_FRAME_RATE,
        },
        ...(metadataEnabled ? { frameMetadata: { timestamp: true, frameId: true } } : {}),
      });
      if (signal.aborted) {
        await teardownRoomOnly();
        return;
      }

      room
        .on(RoomEvent.Reconnecting, handleReconnecting)
        .on(RoomEvent.Reconnected, handleReconnected)
        .on(RoomEvent.Disconnected, handleDisconnected);

      if (isReconnect) reconnectCount += 1;
      reconnectAttempt = 0;
      setState("streaming");
      onStatus(
        metadataEnabled
          ? "Connected · publishing with LiveKit frame timestamps & IDs."
          : "Connected · browser lacks encoded-frame transform (no frame timestamps).",
      );
      void keepScreenAwake();
      monitorVideo(publishedTrack);
      emitTelemetry();
      void sendClockReport(true);
    } catch (error) {
      if (signal.aborted) return;
      await teardownRoomOnly();
      if (isReconnect && allowAutoReconnect && !isTokenExpired(connection.token.expiresAt, clock)) {
        scheduleReconnect(`Reconnect failed (${errorMessage(error, "network error")}).`);
        return;
      }
      onStatus(
        phoneStartError(
          error,
          stage,
          connection.token.expiresAt,
          (clock ? clock.nowMs() : Date.now()) / 1000,
        ),
      );
      failSession();
    }
  }

  async function publish() {
    let stage = "camera";
    try {
      setState("starting");
      setFlow("waiting");
      onStatus("Syncing clock & opening camera…");
      emitTelemetry();

      // Kick off a fast initial UTC clock sync in parallel with camera permission.
      const initialSync =
        clock && !clock.snapshot().synced
          ? Promise.race([
              clock.syncNow({ probes: 6, warmup: true, spacingMs: 25, timeoutMs: 2000 }),
              new Promise((r) => setTimeout(r, 1500)),
            ])
          : Promise.resolve();

      const preferredCameraId = rememberedCamera();
      camera = await createLocalVideoTrack(
        captureOptions(
          VideoPresets,
          preferredCameraId ? { ideal: preferredCameraId } : undefined,
        ),
      );
      if (signal.aborted) {
        camera.stop();
        return;
      }

      stage = "prepare";
      if (orientation !== "automatic") {
        output = await createOrientedOutput(LocalVideoTrack, camera, orientation);
        if (signal.aborted) {
          output.stop();
          return;
        }
      }
      publishedTrack = new LocalVideoTrack(
        output?.track.mediaStreamTrack ?? camera.mediaStreamTrack,
        undefined,
        true,
      );
      if (preview) publishedTrack.attach(preview);

      await initialSync;
      if (signal.aborted) return;

      onStatus("Connecting to LiveKit…");
      document.addEventListener("visibilitychange", resume, { signal });
      window.addEventListener("online", resume, { signal });
      reportTimer = setInterval(() => {
        if (!signal.aborted) void sendClockReport(false);
      }, REPORT_INTERVAL_MS);

      await connectAndPublish({ isReconnect: false });
      if (!signal.aborted && camera) {
        await updateControls(camera);
      }
    } catch (error) {
      if (signal.aborted) return;
      onStatus(
        phoneStartError(
          error,
          stage,
          connection.token.expiresAt,
          (clock ? clock.nowMs() : Date.now()) / 1000,
        ),
      );
      failSession();
    }
  }

  void publish();
  return {
    stop: () => {
      stop({ reportState: "stopped" });
      onState("idle");
    },
    retryNow: () => {
      if (signal.aborted || sessionState !== "reconnecting") return;
      clearTimeout(reconnectTimer);
      reconnectTimer = undefined;
      void connectAndPublish({ isReconnect: true });
    },
    setAutoReconnect: (enabled) => {
      allowAutoReconnect = Boolean(enabled);
    },
    switchCamera: (deviceId) => adjust(() => restartCamera(deviceId)),
    rotateCamera: (next) => adjust(() => rotateCamera(next)),
    changeZoom,
  };
}
