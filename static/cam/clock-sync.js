// NTP/Cristian 4-timestamp browser clock synchronization against Studio's
// SNTP-disciplined `/cam/api/time` endpoint, with Singapore time (UTC+8) formatting.
//
// Offset convention:
//   trustedUtcMs = (performance.timeOrigin + performance.now()) + offsetMs
// Never claims `utcVerified: true` unless the server reports an active, non-stale
// upstream NTP consensus.

const DRIFT_PPM = 15; // 15 ppm = 0.015 ms/s conservative quartz drift bound
const MAX_SAMPLE_RTT_MS = 1500;
const STALE_AFTER_MS = 180_000;

const sgtTimeFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Singapore",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  fractionalSecondDigits: 3,
  hour12: false,
});

const sgtDateTimeFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Singapore",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

export function formatSgtMs(epochMs, { includeDate = false, suffix = true } = {}) {
  if (!Number.isFinite(epochMs) || epochMs <= 0) return "--";
  try {
    const text = includeDate ? sgtDateTimeFmt.format(epochMs) : sgtTimeFmt.format(epochMs);
    return suffix ? `${text} SGT` : text;
  } catch {
    return "--";
  }
}

export function formatSgtUs(epochUs, opts) {
  if (typeof epochUs === "bigint") {
    if (epochUs <= 0n) return "--";
    return formatSgtMs(Number(epochUs) / 1000, opts);
  }
  if (!Number.isFinite(epochUs) || epochUs <= 0) return "--";
  return formatSgtMs(epochUs / 1000, opts);
}

function median(values) {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function sleep(ms, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const id = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(id);
      resolve();
    }, { once: true });
  });
}

/**
 * Combine 4-timestamp samples using an NTP-style lowest-RTT filter.
 * Exported for deterministic unit testing.
 */
export function filterClockSamples(samples) {
  const valid = samples.filter(
    (s) =>
      s &&
      Number.isFinite(s.offsetMs) &&
      Number.isFinite(s.rttMs) &&
      s.rttMs >= 0 &&
      s.rttMs <= MAX_SAMPLE_RTT_MS,
  );
  if (!valid.length) return null;
  const byRtt = [...valid].sort((a, b) => a.rttMs - b.rttMs);
  const keepCount = Math.min(3, byRtt.length);
  const best = byRtt.slice(0, keepCount);
  const primary = best[0];
  const offsetMs = median(best.map((s) => s.offsetMs));
  const jitterMs =
    best.length >= 2
      ? median(best.map((s) => Math.abs(s.offsetMs - offsetMs)))
      : 0;
  const minRttMs = primary.rttMs;
  const halfRttMs = minRttMs / 2;
  const utcVerified = best.every((s) => s.serverSynced === true);
  const serverUncMs =
    utcVerified && Number.isFinite(primary.serverUncertaintyMs)
      ? Math.max(0, primary.serverUncertaintyMs)
      : null;
  const uncertaintyMs =
    serverUncMs !== null
      ? halfRttMs + serverUncMs + jitterMs
      : halfRttMs + jitterMs;
  return {
    offsetMs,
    offsetUs: Math.round(offsetMs * 1000),
    minRttMs,
    halfRttMs,
    jitterMs,
    serverUncertaintyMs: serverUncMs,
    serverOffsetMs: Number.isFinite(primary.serverOffsetMs) ? primary.serverOffsetMs : null,
    baseUncertaintyMs: uncertaintyMs,
    utcVerified,
    reference: primary.reference || (utcVerified ? "sntp" : "studio-host-unsynced"),
    stratum: primary.stratum ?? null,
    sampleCount: valid.length,
    keptCount: keepCount,
  };
}

export function createClockSync({
  endpoint = "/cam/api/time",
  intervalMs = 30_000,
  onChange = () => {},
} = {}) {
  let state = {
    mode: "unsynced", // "unsynced" | "syncing" | "studio_host" | "utc_sntp"
    synced: false, // true when locked to Studio's time endpoint (check utcVerified for NTP UTC)
    utcVerified: false,
    stale: true,
    offsetMs: 0,
    offsetUs: 0,
    baseUncertaintyMs: null,
    uncertaintyMs: null,
    minRttMs: null,
    halfRttMs: null,
    jitterMs: null,
    serverUncertaintyMs: null,
    serverOffsetMs: null,
    reference: null,
    stratum: null,
    sampleCount: 0,
    lastSyncPerfMs: null,
    lastError: null,
    syncCount: 0,
  };
  let timer = null;
  let inFlight = null;
  let stopped = false;
  const listeners = new Set([onChange]);

  function snapshot() {
    if (!state.synced || state.lastSyncPerfMs === null) {
      return { ...state };
    }
    const ageMs = Math.max(0, performance.now() - state.lastSyncPerfMs);
    const driftMs = (ageMs * DRIFT_PPM) / 1_000_000;
    const stale = ageMs > STALE_AFTER_MS;
    const uncertaintyMs =
      state.baseUncertaintyMs !== null ? state.baseUncertaintyMs + driftMs : null;
    return {
      ...state,
      stale,
      synced: !stale,
      utcVerified: state.utcVerified && !stale,
      mode: stale ? "unsynced" : state.mode,
      uncertaintyMs,
      ageMs,
    };
  }

  function emit() {
    const snap = snapshot();
    for (const fn of listeners) {
      try {
        fn(snap);
      } catch {
        // Ignore UI listener errors.
      }
    }
  }

  async function probeOnce(signal) {
    const t0Perf = performance.now();
    const res = await fetch(endpoint, {
      method: "GET",
      cache: "no-store",
      credentials: "omit",
      signal,
    });
    const t3Perf = performance.now();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = await res.json();
    const t1Ms = Number(body.t1_us) / 1000;
    const t2Ms = Number(body.t2_us) / 1000;
    if (!Number.isFinite(t1Ms) || !Number.isFinite(t2Ms)) {
      throw new Error("Invalid time payload");
    }
    const t0Epoch = performance.timeOrigin + t0Perf;
    const t3Epoch = performance.timeOrigin + t3Perf;
    const serverProcMs = Math.max(0, t2Ms - t1Ms);
    const rttMs = Math.max(0, t3Perf - t0Perf - serverProcMs);
    const offsetMs = (t1Ms - t0Epoch + (t2Ms - t3Epoch)) / 2;
    return {
      offsetMs,
      rttMs,
      serverSynced: body.synced === true && body.stale !== true,
      serverUncertaintyMs:
        typeof body.server_uncertainty_ms === "number" ? body.server_uncertainty_ms : null,
      serverOffsetMs:
        typeof body.server_offset_ms === "number" ? body.server_offset_ms : null,
      reference: typeof body.reference === "string" ? body.reference : null,
      stratum: typeof body.stratum === "number" ? body.stratum : null,
    };
  }

  async function syncNow({ probes = 7, warmup = true, spacingMs = 35, timeoutMs = 4000 } = {}) {
    if (inFlight) return inFlight;
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), timeoutMs);
    if (!state.synced) {
      state = { ...state, mode: "syncing" };
      emit();
    }
    inFlight = (async () => {
      try {
        // Warm up HTTP/1.1 keep-alive / TLS connection so handshake latency is excluded.
        if (warmup) {
          try {
            await probeOnce(controller.signal);
          } catch {
            // Proceed; real probes will record any persistent failure.
          }
        }
        const samples = [];
        let lastErr = null;
        for (let i = 0; i < probes && !controller.signal.aborted && !stopped; i += 1) {
          try {
            samples.push(await probeOnce(controller.signal));
          } catch (err) {
            lastErr = err instanceof Error ? err.message : String(err);
          }
          if (i + 1 < probes && spacingMs > 0) {
            await sleep(spacingMs, controller.signal);
          }
        }
        const filtered = filterClockSamples(samples);
        if (filtered) {
          state = {
            ...state,
            ...filtered,
            synced: true,
            stale: false,
            mode: filtered.utcVerified ? "utc_sntp" : "studio_host",
            uncertaintyMs: filtered.baseUncertaintyMs,
            lastSyncPerfMs: performance.now(),
            lastError: null,
            syncCount: state.syncCount + 1,
          };
        } else {
          state = {
            ...state,
            mode: state.synced ? state.mode : "unsynced",
            lastError: lastErr || "No low-latency clock samples received",
          };
        }
        emit();
        return snapshot();
      } finally {
        clearTimeout(deadline);
        inFlight = null;
      }
    })();
    return inFlight;
  }

  function nowMs() {
    const snap = snapshot();
    return performance.timeOrigin + performance.now() + (snap.synced ? snap.offsetMs : 0);
  }

  function onVisibilityOrOnline() {
    if (!stopped && !document.hidden) {
      void syncNow({ probes: 5, warmup: true, spacingMs: 25 });
    }
  }

  function start() {
    stopped = false;
    if (timer !== null) return;
    void syncNow();
    timer = setInterval(() => {
      if (!stopped) void syncNow({ probes: 5, warmup: true, spacingMs: 30 });
    }, intervalMs);
    window.addEventListener("online", onVisibilityOrOnline);
    document.addEventListener("visibilitychange", onVisibilityOrOnline);
  }

  function stop() {
    stopped = true;
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
    window.removeEventListener("online", onVisibilityOrOnline);
    document.removeEventListener("visibilitychange", onVisibilityOrOnline);
  }

  function subscribe(fn) {
    listeners.add(fn);
    return () => listeners.delete(fn);
  }

  return { start, stop, syncNow, snapshot, nowMs, subscribe };
}
