// Clock-synchronized LiveKit Frame Metadata worker (LKTS packet-trailer format).
//
// Wire-compatible with `livekit-client@2.26.3`'s `livekit-client.fm.worker.js`
// (Apache-2.0) and `FrameMetadataManager` message protocol:
//   - init -> initAck
//   - encode (createEncodedStreams or RTCRtpScriptTransform)
//   - decode (createEncodedStreams or RTCRtpScriptTransform)
//   - updateTrackId
//
// Extensions for trusted UTC clock synchronization & honest provenance:
//   - clockSync: { offsetUs, uncertaintyUs, synced, utcVerified, mode, anchored }
//   - clockPing: { seq } -> clockPong: { seq, workerNowMs, workerOriginMs }
//   - setSourceMode: { canvasRotated }
//   - getStats -> stats: { ... } (also emitted every ~500 ms while encoding)
//
// Timestamp semantics:
//   - Uses `encodedFrame.getMetadata().captureTime` when the browser supplies a
//     plausible DOMHighResTimeStamp on an unrotated direct camera track
//     (`basis = "browser_capture_time"`).
//   - Otherwise uses `performance.now()` inside the sender encoded-frame transform
//     (`basis = "browser_post_encode"`, or `"browser_canvas_encode"` when manual
//     canvas rotation is active). Never fabricates or subtracts a guessed encode delay.
//   - Applies the measured UTC offset (slewed smoothly after initial lock to avoid
//     backward jumps on small periodic re-syncs).

"use strict";

const MAGIC = new Uint8Array([0x4c, 0x4b, 0x54, 0x53]); // "LKTS"
const TAG_USER_TIMESTAMP = 1;
const TAG_FRAME_ID = 2;
const TAG_USER_DATA = 3;
const MAX_UINT32 = 0xffffffff;
const STEP_THRESHOLD_US = 200_000; // step directly on >200 ms offset correction
const MAX_SLEW_RATE = 0.05; // max 5% slew rate on small periodic re-syncs

let targetOffsetUs = 0;
let appliedOffsetUs = 0;
let hasClockLock = false;
let clockSynced = false;
let clockUtcVerified = false;
let clockMode = "unsynced";
let clockUncertaintyUs = null;
let lastSlewPerfMs = null;
let canvasRotated = false;

const stats = {
  framesEncoded: 0,
  framesStamped: 0,
  framesSkippedEmpty: 0,
  encodeErrors: 0,
  lastFrameId: 0,
  lastUserTimestampUs: 0,
  lastBasis: "none",
  hasCaptureTime: false,
  lastCaptureToEncodeMs: null,
  lastRtpTimestamp: null,
  appliedOffsetUs: 0,
  targetOffsetUs: 0,
  clockSynced: false,
  clockUtcVerified: false,
  clockMode: "unsynced",
  clockUncertaintyUs: null,
  transformApi: "unknown",
  metadataKeys: null,
  captureTimeSample: null,
};
let lastStatsPostMs = 0;

function hasAnyFeature(opts) {
  return Boolean(opts && (opts.timestamp || opts.frameId));
}

function writeUint64Xor(buf, offset, value) {
  const hi = Number((value >> 32n) & 0xffffffffn);
  const lo = Number(value & 0xffffffffn);
  buf[offset] = (hi >>> 24) ^ 0xff;
  buf[offset + 1] = ((hi >>> 16) & 0xff) ^ 0xff;
  buf[offset + 2] = ((hi >>> 8) & 0xff) ^ 0xff;
  buf[offset + 3] = (hi & 0xff) ^ 0xff;
  buf[offset + 4] = (lo >>> 24) ^ 0xff;
  buf[offset + 5] = ((lo >>> 16) & 0xff) ^ 0xff;
  buf[offset + 6] = ((lo >>> 8) & 0xff) ^ 0xff;
  buf[offset + 7] = (lo & 0xff) ^ 0xff;
}

function writeUint32Xor(buf, offset, value) {
  for (let i = 3; i >= 0; i -= 1) {
    buf[offset + (3 - i)] = ((value >>> (8 * i)) & 0xff) ^ 0xff;
  }
}

function readUint64Xor(buf, offset) {
  const hi = BigInt(
    (((buf[offset] ^ 0xff) << 24) |
      ((buf[offset + 1] ^ 0xff) << 16) |
      ((buf[offset + 2] ^ 0xff) << 8) |
      (buf[offset + 3] ^ 0xff)) >>> 0,
  );
  const lo = BigInt(
    (((buf[offset + 4] ^ 0xff) << 24) |
      ((buf[offset + 5] ^ 0xff) << 16) |
      ((buf[offset + 6] ^ 0xff) << 8) |
      (buf[offset + 7] ^ 0xff)) >>> 0,
  );
  return (hi << 32n) | lo;
}

function readUint32Xor(buf, offset, len) {
  let out = 0;
  for (let i = 0; i < len; i += 1) {
    out = (out << 8) | (buf[offset + i] ^ 0xff);
  }
  return out >>> 0;
}

function appendTrailer(payload, userTimestampUs, frameId) {
  const hasTs = userTimestampUs !== 0n;
  const hasId = frameId !== 0;
  if (!hasTs && !hasId) return payload;
  const trailerLen = (hasTs ? 10 : 0) + (hasId ? 6 : 0) + 5;
  const out = new Uint8Array(payload.length + trailerLen);
  let pos = 0;
  out.set(payload, pos);
  pos += payload.length;
  if (hasTs) {
    out[pos++] = TAG_USER_TIMESTAMP ^ 0xff; // 254
    out[pos++] = 8 ^ 0xff; // 247
    writeUint64Xor(out, pos, userTimestampUs);
    pos += 8;
  }
  if (hasId) {
    out[pos++] = TAG_FRAME_ID ^ 0xff; // 253
    out[pos++] = 4 ^ 0xff; // 251
    writeUint32Xor(out, pos, frameId);
    pos += 4;
  }
  out[pos++] = trailerLen ^ 0xff;
  out.set(MAGIC, pos);
  return out;
}

function stripTrailer(input) {
  const bytes = input instanceof Uint8Array ? input : new Uint8Array(input);
  if (bytes.length < 5) return { data: bytes };
  const magicStart = bytes.length - MAGIC.length;
  for (let i = 0; i < MAGIC.length; i += 1) {
    if (bytes[magicStart + i] !== MAGIC[i]) return { data: bytes };
  }
  const trailerLen = bytes[bytes.length - 5] ^ 0xff;
  if (trailerLen < 5 || trailerLen > bytes.length) return { data: bytes };
  const tlvStart = bytes.length - trailerLen;
  const tlvEnd = bytes.length - 5;
  const stripped = bytes.subarray(0, tlvStart);
  let pos = tlvStart;
  let found = false;
  const metadata = { userTimestamp: 0n, frameId: 0 };
  while (pos + 2 <= tlvEnd) {
    const tag = bytes[pos++] ^ 0xff;
    const len = bytes[pos++] ^ 0xff;
    if (pos + len > tlvEnd) break;
    if (tag === TAG_USER_TIMESTAMP && len === 8) {
      metadata.userTimestamp = readUint64Xor(bytes, pos);
      found = true;
    } else if (tag === TAG_FRAME_ID && len === 4) {
      metadata.frameId = readUint32Xor(bytes, pos, len);
      found = true;
    } else if (tag === TAG_USER_DATA) {
      const userData = new Uint8Array(len);
      for (let i = 0; i < len; i += 1) userData[i] = bytes[pos + i] ^ 0xff;
      metadata.userData = userData;
      found = true;
    }
    pos += len;
  }
  return found ? { data: stripped, metadata } : { data: bytes };
}

function extractRtpTimestamp(frame) {
  try {
    const m = frame.getMetadata();
    if (typeof m.rtpTimestamp === "number") return m.rtpTimestamp;
    if (typeof m.timestamp === "number") return m.timestamp;
  } catch {
    // ignore
  }
  if (typeof frame.timestamp === "number") return frame.timestamp;
  return undefined;
}

function extractSsrc(frame) {
  try {
    const m = frame.getMetadata();
    if (typeof m.synchronizationSource === "number") return m.synchronizationSource;
  } catch {
    // ignore
  }
  return 0;
}

function currentOffsetUs(workerNowMs) {
  if (!hasClockLock) return 0;
  if (lastSlewPerfMs === null) {
    lastSlewPerfMs = workerNowMs;
    appliedOffsetUs = targetOffsetUs;
    return appliedOffsetUs;
  }
  const dtMs = Math.max(0, workerNowMs - lastSlewPerfMs);
  lastSlewPerfMs = workerNowMs;
  const diff = targetOffsetUs - appliedOffsetUs;
  if (Math.abs(diff) > STEP_THRESHOLD_US) {
    appliedOffsetUs = targetOffsetUs;
  } else if (diff !== 0) {
    const maxStep = Math.max(1, Math.round(dtMs * 1000 * MAX_SLEW_RATE));
    if (Math.abs(diff) <= maxStep) appliedOffsetUs = targetOffsetUs;
    else appliedOffsetUs += Math.sign(diff) * maxStep;
  }
  return appliedOffsetUs;
}

function emitStats(force = false) {
  const now = performance.now();
  if (!force && now - lastStatsPostMs < 500) return;
  lastStatsPostMs = now;
  stats.appliedOffsetUs = Math.round(appliedOffsetUs);
  stats.targetOffsetUs = Math.round(targetOffsetUs);
  stats.clockSynced = clockSynced;
  stats.clockUtcVerified = clockUtcVerified;
  stats.clockMode = clockMode;
  stats.clockUncertaintyUs = clockUncertaintyUs;
  try {
    postMessage({ kind: "stats", data: { ...stats } });
  } catch {
    // ignore
  }
}

const decodeTracks = new Map();

function setupDecode(readable, writable, trackId, hasPacketTrailer) {
  const entry = { trackId, hasPacketTrailer };
  decodeTracks.set(trackId, entry);
  const transform = new TransformStream({
    transform(frame, controller) {
      try {
        if (entry.hasPacketTrailer && frame.data.byteLength > 0) {
          const parsed = stripTrailer(frame.data);
          if (parsed.metadata) {
            frame.data = parsed.data.buffer.slice(
              parsed.data.byteOffset,
              parsed.data.byteOffset + parsed.data.byteLength,
            );
            const rtpTimestamp = extractRtpTimestamp(frame);
            if (rtpTimestamp !== undefined && entry.trackId) {
              postMessage({
                kind: "metadata",
                data: {
                  trackId: entry.trackId,
                  rtpTimestamp,
                  ssrc: extractSsrc(frame),
                  metadata: parsed.metadata,
                },
              });
            }
          }
        }
      } catch {
        // Never drop a video frame on metadata parse errors.
      }
      controller.enqueue(frame);
    },
  });
  readable.pipeThrough(transform).pipeTo(writable).catch(() => {
    decodeTracks.delete(entry.trackId);
  });
}

function setupEncode(readable, writable, packetTrailer, apiName) {
  stats.transformApi = apiName;
  if (!hasAnyFeature(packetTrailer)) {
    readable.pipeTo(writable).catch(() => {});
    emitStats(true);
    return;
  }
  let frameId = 0;
  let lastTsUs = 0n;
  const transform = new TransformStream({
    transform(frame, controller) {
      try {
        stats.framesEncoded += 1;
        if (frame.data.byteLength === 0) {
          stats.framesSkippedEmpty += 1;
          controller.enqueue(frame);
          return;
        }
        const workerNowMs = performance.now();
        let meta = null;
        try {
          meta = typeof frame.getMetadata === "function" ? frame.getMetadata() : null;
        } catch {
          meta = null;
        }
        if (stats.metadataKeys === null && meta && typeof meta === "object") {
          stats.metadataKeys = Object.keys(meta);
          if ("captureTime" in meta) {
            stats.captureTimeSample =
              typeof meta.captureTime === "number" ? meta.captureTime : String(meta.captureTime);
          }
        }
        const rtp = extractRtpTimestamp(frame);
        if (rtp !== undefined) stats.lastRtpTimestamp = rtp;

        let samplePerfMs = workerNowMs;
        let basis = canvasRotated ? "browser_canvas_encode" : "browser_post_encode";
        if (
          !canvasRotated &&
          meta &&
          typeof meta.captureTime === "number" &&
          Number.isFinite(meta.captureTime) &&
          meta.captureTime > 0
        ) {
          const ageMs = workerNowMs - meta.captureTime;
          if (ageMs >= -5 && ageMs <= 2000) {
            samplePerfMs = meta.captureTime;
            basis = "browser_capture_time";
            stats.hasCaptureTime = true;
            stats.lastCaptureToEncodeMs = Math.round(Math.max(0, ageMs) * 100) / 100;
          }
        }

        let tsUs = 0n;
        if (packetTrailer.timestamp) {
          const offsetUs = currentOffsetUs(workerNowMs);
          const epochUsNum = Math.round((performance.timeOrigin + samplePerfMs) * 1000) + Math.round(offsetUs);
          if (Number.isFinite(epochUsNum) && epochUsNum > 0) {
            tsUs = BigInt(epochUsNum);
            // Keep strictly monotonic across sub-5 ms timer quantization jitter,
            // while still allowing a real >5 ms backward step (e.g. initial UTC lock).
            if (lastTsUs > 0n && tsUs <= lastTsUs && lastTsUs - tsUs < 5000n) {
              tsUs = lastTsUs + 1n;
            }
            lastTsUs = tsUs;
          }
        }

        let outId = 0;
        if (packetTrailer.frameId) {
          frameId = frameId === MAX_UINT32 ? 1 : frameId + 1;
          outId = frameId;
        }

        const src = new Uint8Array(frame.data);
        const stamped = appendTrailer(src, tsUs, outId);
        if (stamped.byteLength !== src.byteLength) {
          frame.data = stamped.buffer.slice(stamped.byteOffset, stamped.byteOffset + stamped.byteLength);
          stats.framesStamped += 1;
          stats.lastFrameId = outId;
          stats.lastUserTimestampUs = Number(tsUs);
          stats.lastBasis = tsUs > 0n ? basis : "none";
        }
        emitStats(stats.framesStamped === 1);
      } catch {
        stats.encodeErrors += 1;
      }
      controller.enqueue(frame);
    },
  });
  readable.pipeThrough(transform).pipeTo(writable).catch(() => {});
  emitStats(true);
}

self.onmessage = (event) => {
  const msg = event.data;
  if (!msg || typeof msg !== "object") return;
  switch (msg.kind) {
    case "init":
      postMessage({ kind: "initAck" });
      break;
    case "decode":
      setupDecode(
        msg.data.readableStream,
        msg.data.writableStream,
        msg.data.trackId,
        msg.data.hasPacketTrailer,
      );
      break;
    case "encode":
      setupEncode(
        msg.data.readableStream,
        msg.data.writableStream,
        msg.data.packetTrailer,
        "createEncodedStreams",
      );
      break;
    case "updateTrackId": {
      const entry = decodeTracks.get(msg.data.oldTrackId);
      if (entry) {
        entry.trackId = msg.data.newTrackId;
        entry.hasPacketTrailer = msg.data.hasPacketTrailer;
        decodeTracks.delete(msg.data.oldTrackId);
        decodeTracks.set(msg.data.newTrackId, entry);
      }
      break;
    }
    case "clockPing":
      postMessage({
        kind: "clockPong",
        seq: msg.seq,
        workerNowMs: performance.now(),
        workerOriginMs: performance.timeOrigin,
      });
      break;
    case "clockSync": {
      const d = msg.data || {};
      if (typeof d.offsetUs === "number" && Number.isFinite(d.offsetUs)) {
        targetOffsetUs = Math.round(d.offsetUs);
        if (!hasClockLock || d.step === true) {
          appliedOffsetUs = targetOffsetUs;
          lastSlewPerfMs = performance.now();
        }
        hasClockLock = Boolean(d.synced);
        if (!hasClockLock) {
          appliedOffsetUs = 0;
          targetOffsetUs = 0;
        }
      }
      clockSynced = Boolean(d.synced);
      clockUtcVerified = Boolean(d.utcVerified);
      clockMode = typeof d.mode === "string" ? d.mode : "unsynced";
      clockUncertaintyUs =
        typeof d.uncertaintyUs === "number" && Number.isFinite(d.uncertaintyUs)
          ? Math.round(d.uncertaintyUs)
          : null;
      emitStats(true);
      break;
    }
    case "setSourceMode":
      canvasRotated = Boolean(msg.data?.canvasRotated);
      emitStats(true);
      break;
    case "getStats":
      emitStats(true);
      break;
    default:
      break;
  }
};

if (self.RTCTransformEvent) {
  self.onrtctransform = (event) => {
    const transformer = event.transformer;
    const opts = transformer.options || {};
    if (opts.kind === "encode") {
      setupEncode(transformer.readable, transformer.writable, opts.packetTrailer, "RTCRtpScriptTransform");
    } else {
      setupDecode(transformer.readable, transformer.writable, opts.trackId, true);
    }
  };
}
