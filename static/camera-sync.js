// Local display only. Never write these observations into planner inputs.
// Automatically prioritizes genuine publisher-side timestamps (LiveKit frame
// metadata or RUA JPEG header) when all three cameras supply them; otherwise
// seamlessly falls back to Option B calibrated local frame timing (or
// uncalibrated local buffered matching) without interrupting camera streams.
import { createClockSync } from './cam/clock-sync.js';

const names = ['overhead', 'wormeye', 'host2_arm23_wrist'];
const target = 50;
const maxAge = 2000;
const futureToleranceMs = 50; // Small guard for unsynced viewer clock before first /cam/api/time lock.
const clock = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Singapore', hour: '2-digit', minute: '2-digit', second: '2-digit',
  fractionalSecondDigits: 3, hour12: false,
});

export function metadataOptions() {
  if (!globalThis.RTCRtpScriptTransform && !globalThis.RTCRtpReceiver?.prototype.createEncodedStreams) return {};
  try {
    const worker = new Worker('/static/vendor/livekit-2.26.3/livekit-client.fm.worker.js');
    return { frameMetadata: { worker } };
  } catch (error) {
    console.warn('LiveKit metadata unavailable', error);
    return {};
  }
}

export function jpegTime(header) {
  return typeof header === 'string' && /^\d{19}$/.test(header) ? Number(BigInt(header) / 1000n) / 1000 : null;
}

export function videoTime(track, frame, origin) {
  const meta = frame.rtpTimestamp == null ? null : track.lookupFrameMetadata?.({ rtpTimestamp: frame.rtpTimestamp });
  if (typeof meta?.userTimestamp === 'bigint' && meta.userTimestamp > 0n) {
    const id = typeof meta.frameId === 'number' && meta.frameId > 0 ? meta.frameId : undefined;
    return { ms: Number(meta.userTimestamp) / 1000, source: 'LiveKit', isSource: true, id };
  }
  if (Number.isFinite(frame.captureTime)) {
    return { ms: origin + frame.captureTime, source: 'WebRTC estimate', isSource: false };
  }
  return { ms: null, source: 'No capture time', isSource: false };
}

export function isGenuineSourceFrame(frame) {
  return Boolean(
    frame
    && Number.isFinite(frame.capture)
    && frame.isSource !== false
    && frame.source !== 'WebRTC estimate'
    && frame.source !== 'No capture time',
  );
}

// All feeds use the same local monotonic clock when ANY source lacks a genuine
// publisher-side clock. Subtract the extra delay of each feed relative to the
// earliest shared-event arrival.
const historyMs = 5000;
const stallMs = 750;
const maxDelay = 1000;
const spread = times => Math.max(...times) - Math.min(...times);

export function eventDelays(times) {
  if (times.length !== 3 || !times.every(Number.isFinite) || spread(times) > maxDelay) return null;
  return times.map(t => t - Math.min(...times));
}

function sweepMatch(lists, reported, mode) {
  if (lists.some(q => !q.length)) return null;
  const anchor = Math.min(...lists.map(q => q[q.length - 1].t));
  const events = lists.flatMap((q, index) => q.filter(e => Math.abs(e.t - anchor) <= 150)
    .map(e => ({ ...e, index }))).sort((a, b) => a.t - b.t);
  const current = new Array(lists.length).fill(null);
  let best = null;
  for (const event of events) {
    current[event.index] = event;
    if (current.includes(null)) continue;
    const span = spread(current.map(e => e.t));
    // Prefer any candidate within the 50 ms target; within the narrow 150 ms
    // window pick the smallest span (tie-breaking toward the newest instant).
    if (!best) {
      best = { frames: current.map(e => e.frame), span, reported, mode };
    } else {
      const candOk = span <= target;
      const bestOk = best.span <= target;
      if ((candOk && !bestOk) || (candOk === bestOk && span <= best.span)) {
        best = { frames: current.map(e => e.frame), span, reported, mode };
      }
    }
  }
  return best;
}

// Look around the newest instant all three queues can cover. Never search
// the entire history for a prettier spread at the expense of a frozen preview.
// Automatically prioritizes genuine source-side timestamps when all three feeds
// have them (even if Option B local delays were previously calibrated);
// otherwise falls back to calibrated or uncalibrated local timing.
export function matchFrames(queues, now, delays = null) {
  if (queues.length !== 3) return null;
  const latest = queues.map(q => q[q.length - 1]);
  if (latest.some(f => !f || f.local > now || now - f.local > stallMs)) return null;

  const allSource = latest.every(isGenuineSourceFrame);
  if (allSource) {
    const sourceLists = queues.map(q => q
      .filter(f => f.local <= now && now - f.local <= maxAge && isGenuineSourceFrame(f))
      .map(frame => ({ frame, t: frame.capture }))
      .sort((a, b) => a.t - b.t));
    const matched = sweepMatch(sourceLists, true, 'source');
    if (matched) return matched;
    // Source clocks are present on all three, but do not overlap within ±150 ms
    // (e.g. an unsynced publisher clock). Report the raw skew rather than
    // silently pretending local arrival equals synchronized capture.
    const rawSpan = spread(sourceLists.map(q => q[q.length - 1].t));
    const fallbackMode = delays ? 'calibrated_local' : 'uncalibrated_local';
    const localLists = queues.map((q, i) => q
      .filter(f => f.local <= now && now - f.local <= maxAge)
      .map(frame => ({ frame, t: frame.local - (delays?.[i] ?? 0) })));
    const fallback = sweepMatch(localLists, false, fallbackMode);
    return fallback ? { ...fallback, sourceSkewMs: rawSpan, fallbackReason: 'source_clocks_diverged' } : null;
  }

  const mode = delays ? 'calibrated_local' : 'uncalibrated_local';
  const lists = queues.map((q, i) => q
    .filter(f => f.local <= now && now - f.local <= maxAge)
    .map(frame => ({ frame, t: frame.local - (delays?.[i] ?? 0) }))
    .filter(e => Number.isFinite(e.t)));
  return sweepMatch(lists, false, mode);
}

/** Pairwise source-clock match for any 2 feeds that have genuine source timestamps. */
export function matchSourcePair(qA, qB, now) {
  const la = qA[qA.length - 1];
  const lb = qB[qB.length - 1];
  if (!la || !lb || now - la.local > stallMs || now - lb.local > stallMs) return null;
  if (!isGenuineSourceFrame(la) || !isGenuineSourceFrame(lb)) return null;
  const lists = [qA, qB].map(q => q
    .filter(f => f.local <= now && now - f.local <= maxAge && isGenuineSourceFrame(f))
    .map(frame => ({ frame, t: frame.capture }))
    .sort((a, b) => a.t - b.t));
  return sweepMatch(lists, true, 'source_pair');
}

function kindLabel(kind) {
  switch (kind) {
    case 'browser_capture_time': return 'captureTime';
    case 'browser_post_encode': return 'post-encode';
    case 'browser_canvas_encode': return 'canvas post-encode';
    case 'publisher_reported': return 'publisher-reported';
    default: return '';
  }
}

export function setupSync() {
  const get = id => document.getElementById(id);
  const dialog = get('camera-sync');
  const result = get('sync-result');
  const clockLine = get('sync-clock');
  const backendLine = get('sync-backend');
  const guide = get('sync-guide');
  const freeze = get('sync-freeze');
  const apply = get('sync-apply');
  const resetButton = get('sync-reset');
  const rows = names.map((name, i) => {
    const section = document.createElement('section');
    const title = document.createElement('strong');
    title.textContent = ['Overhead', 'Worm’s-eye', 'Wrist'][i];
    const canvas = document.createElement('canvas');
    canvas.width = 256;
    canvas.height = 144;
    const label = document.createElement('div');
    label.className = 'sync-data';
    const slider = document.createElement('input');
    slider.type = 'range';
    slider.min = '0';
    slider.step = '1';
    slider.hidden = true;
    slider.setAttribute('aria-label', `${title.textContent} event frame`);
    slider.addEventListener('input', () => { slider.dataset.chosen = 'yes'; render(); });
    section.append(title, canvas, label, slider);
    get('sync-frames').append(section);
    return { name, canvas, label, slider, queue: [], problem: '', jitterMs: 0, prevTransitMs: null, lastLatencyMs: null };
  });

  let timer = null;
  let statusTimer = null;
  let delays = null;
  let frozen = false;
  let robotId = null;
  let backendStatus = null;
  const utcClock = createClockSync({ endpoint: '/cam/api/time', intervalMs: 30_000 });

  const selected = () => rows.map(r => r.queue[Number(r.slider.value)]);
  const queues = () => rows.map(r => r.queue);

  function updateGuide(usingSource = false) {
    if (frozen) return;
    if (usingSource) {
      guide.textContent = delays
        ? 'All three feeds carry publisher timestamps — source timing is prioritized automatically. Saved Option B delays remain on standby if a timestamp drops out.'
        : 'All three feeds carry publisher timestamps — matching directly on source timestamps (software-stamped, not hardware-triggered exposure).';
    } else {
      guide.textContent = delays
        ? 'Option B fallback active: event offsets applied for this session. Check a second shared event. Source timestamps will take over automatically once all three feeds provide them.'
        : 'Option B fallback (uncalibrated): with the robot stationary, show one short light change in all three cameras, then click Calibrate delay within 2 seconds — or reconnect overhead/wormeye via + Cam for UTC-synced LiveKit timestamps.';
    }
  }

  function resume() {
    frozen = false;
    for (const row of rows) {
      row.queue.length = 0;
      row.slider.hidden = true;
      row.prevTransitMs = null;
      row.jitterMs = 0;
      row.lastLatencyMs = null;
    }
    freeze.textContent = 'Calibrate delay';
    apply.hidden = true;
    resetButton.disabled = !delays;
    updateGuide(false);
  }

  function reset() {
    delays = null;
    resume();
    if (dialog.open) render();
  }

  function clear(name) {
    const row = rows.find(r => r.name === name);
    if (!row) return;
    // Clear only the affected stream's buffer and invalidate Option B local
    // delay calibration (since a reconnect can change arrival delay) without
    // wiping healthy sibling previews.
    row.queue.length = 0;
    row.problem = '';
    row.prevTransitMs = null;
    row.jitterMs = 0;
    row.lastLatencyMs = null;
    if (delays) {
      delays = null;
      resetButton.disabled = true;
    }
    if (frozen) resume();
    if (dialog.open) render();
  }

  async function pollBackendStatus() {
    if (!dialog.open || !robotId) return;
    try {
      const res = await fetch(`/api/robots/${encodeURIComponent(robotId)}/cameras/sync-status`, { cache: 'no-store' });
      if (!res.ok) return;
      backendStatus = await res.json();
    } catch {
      // Non-fatal; browser-side sync continues independently.
    }
  }

  function sample(name, image, timing, local) {
    const row = rows.find(r => r.name === name);
    if (!row || !dialog.open || frozen || document.hidden) return;
    const q = row.queue;
    const last = q[q.length - 1];
    if (last && local - last.local > stallMs) {
      // Reset only this row's queue and Option B delays; keep other feeds alive.
      q.length = 0;
      delays = null;
      resetButton.disabled = true;
      row.prevTransitMs = null;
      row.jitterMs = 0;
    }
    // Cap memory even when a publisher switches from 15 to 60 fps.
    if (q.length && local - q[q.length - 1].local < 28) return;
    const width = image.videoWidth || image.naturalWidth;
    const height = image.videoHeight || image.naturalHeight;
    if (!width || !height) return;

    const wallUtc = utcClock.nowMs();
    let capture = timing.ms;
    let isSource = Boolean(timing.isSource && Number.isFinite(capture));
    let source = timing.source;
    row.problem = '';

    if (Number.isFinite(capture)) {
      const age = wallUtc - capture;
      if (age < -futureToleranceMs || age > maxAge) {
        row.problem = age < 0
          ? `Future timestamp (${Math.round(-age)} ms ahead) · using local fallback`
          : `Stale timestamp (${Math.round(age)} ms old) · using local fallback`;
        // Do NOT drop the live video frame or wipe sibling streams; simply refuse
        // to treat the invalid timestamp as a usable capture clock.
        capture = null;
        isSource = false;
        source = age < 0 ? 'Rejected (future)' : 'Rejected (stale)';
      } else if (isSource) {
        const transit = age;
        row.lastLatencyMs = transit;
        if (row.prevTransitMs !== null) {
          row.jitterMs += (Math.abs(transit - row.prevTransitMs) - row.jitterMs) / 16;
        }
        row.prevTransitMs = transit;
      }
    }

    const prev = q[q.length - 1];
    if (prev && isSource && prev.isSource && capture === prev.capture) return;
    if (prev && isSource && prev.isSource && capture < prev.capture) {
      row.problem = 'Non-monotonic source timestamp (clock step)';
    }

    let thumb;
    while (q.length && (q.length >= 90 || local - q[0].local > historyMs)) thumb = q.shift().thumb;
    if (!thumb) {
      thumb = document.createElement('canvas');
      thumb.width = 256;
      thumb.height = 144;
    }
    const ctx = thumb.getContext('2d');
    ctx.clearRect(0, 0, 256, 144);
    const scale = Math.min(256 / width, 144 / height);
    ctx.drawImage(image, (256 - width * scale) / 2, (144 - height * scale) / 2, width * scale, height * scale);
    q.push({
      local,
      capture,
      isSource,
      source,
      id: timing.id ?? null,
      kind: timing.kind ?? null,
      thumb,
    });
  }

  function render() {
    const now = performance.now();
    const wallUtc = utcClock.nowMs();
    const cSnap = utcClock.snapshot();
    if (clockLine) {
      const sgt = `${clock.format(wallUtc)} SGT`;
      if (cSnap.utcVerified) {
        const sign = cSnap.offsetMs >= 0 ? '+' : '';
        clockLine.textContent = `Reference: ${sgt} · UTC synced (${cSnap.reference || 'SNTP'}) · browser offset ${sign}${cSnap.offsetMs.toFixed(1)} ms ±${(cSnap.uncertaintyMs ?? 0).toFixed(1)} ms`;
      } else if (cSnap.synced) {
        clockLine.textContent = `Reference: ${sgt} · Studio host clock (upstream NTP unverified) · ±${(cSnap.uncertaintyMs ?? 0).toFixed(1)} ms vs host`;
      } else {
        clockLine.textContent = `Reference: ${sgt} · Browser local clock (syncing UTC…)`;
      }
    }

    const available = queues().map(q => q.map(f => {
      if (f.capture != null && (wallUtc - f.capture < -futureToleranceMs || wallUtc - f.capture > maxAge)) {
        return { ...f, capture: null, isSource: false };
      }
      return f;
    }));
    const match = frozen ? null : matchFrames(available, now, delays);
    const frames = frozen ? selected() : match?.frames || available.map(q => q[q.length - 1]);
    freeze.disabled = !frozen && (!match || rows.some(r => r.queue.length < 3));
    const reports = backendStatus?.reports || {};
    const subCams = backendStatus?.subscriber?.cameras || {};

    if (frozen) {
      const offsets = eventDelays(frames.map(f => f.local));
      apply.disabled = !offsets || rows.some(r => !r.slider.dataset.chosen);
      result.textContent = offsets
        ? `Frozen · relative arrival delay: ${offsets.map(d => Math.round(d)).join(' / ')} ms`
        : 'Selected frames are over 1 second apart. Choose the same event.';
    } else if (match) {
      let modeText;
      if (match.reported) {
        modeText = 'Source timestamps (publisher-reported)';
      } else if (match.mode === 'calibrated_local') {
        modeText = 'Event-adjusted local (Option B fallback)';
      } else {
        modeText = 'Local only · uncalibrated (Option B fallback)';
      }
      const extra = [];
      if (match.fallbackReason === 'source_clocks_diverged' && Number.isFinite(match.sourceSkewMs)) {
        extra.push(`source clocks diverged by ${match.sourceSkewMs.toFixed(0)} ms`);
      }
      if (!match.reported) {
        // Show pairwise source skew whenever 2 of 3 cameras already have genuine timestamps.
        const pairs = [];
        for (let i = 0; i < 3; i += 1) {
          for (let j = i + 1; j < 3; j += 1) {
            const pm = matchSourcePair(available[i], available[j], now);
            if (pm) pairs.push(`${names[i]}↔${names[j]} ${pm.span.toFixed(1)} ms`);
          }
        }
        if (pairs.length) extra.push(`source pair: ${pairs.join(', ')}`);
      }
      result.textContent = `${modeText} · spread ${match.span.toFixed(1)} ms · ${match.span <= target ? 'within' : 'outside'} 50 ms target${extra.length ? ` · ${extra.join(' · ')}` : ''}`;
      updateGuide(match.reported);
    } else {
      result.textContent = 'No complete match · showing available frames independently';
      updateGuide(false);
    }

    if (backendLine) {
      const sub = backendStatus?.subscriber;
      if (!sub) {
        backendLine.textContent = 'Backend LiveKit JPEG subscriber: checking…';
      } else if (!sub.available) {
        backendLine.textContent = `Backend LiveKit JPEG subscriber: off (${sub.unavailable_reason || 'using RUA HTTP JPEG'})`;
      } else {
        const sm = sub.source_match;
        const pm = sub.preview_match;
        const summary = sm?.ok
          ? `source-matched ${sm.span_ms.toFixed(1)} ms (${sm.within_50ms ? '≤50 ms' : '>50 ms'})`
          : pm?.ok
            ? `local-arrival ${pm.span_ms.toFixed(1)} ms (untimed: ${(sm?.untimed || []).join(', ') || 'none'})`
            : (sm?.reason || 'waiting for streams');
        const pairStr = Object.entries(sub.pairwise_source_skew || {})
          .filter(([, v]) => v.span_ms != null)
          .map(([k, v]) => `${k}: ${v.span_ms.toFixed(1)} ms`)
          .join(' · ');
        backendLine.textContent = `Backend JPEG subscriber: ${summary}${pairStr ? ` · pairs [${pairStr}]` : ''}`;
      }
    }

    rows.forEach((row, i) => {
      const { canvas, label, problem, name } = row;
      const frame = frames[i];
      const ctx = canvas.getContext('2d');
      ctx.clearRect(0, 0, 256, 144);
      if (!frame || (!match && !frozen && now - frame.local > stallMs)) {
        label.textContent = problem || (frame ? 'Stream stalled' : 'Waiting for frames');
        return;
      }
      ctx.drawImage(frame.thumb, 0, 0);
      const rep = reports[name]?.fresh ? reports[name] : null;
      const sc = subCams[name];
      const k = kindLabel(frame.kind || rep?.timestamp_basis || sc?.latest?.timestamp_kind);
      const fid = frame.id != null ? ` #${frame.id}` : '';
      let sourceLine;
      if (frame.capture == null) {
        sourceLine = frame.source === 'No capture time' ? 'No source timestamp' : frame.source;
      } else if (frame.isSource) {
        sourceLine = `${frame.source}${k ? ` (${k})` : ''} ${clock.format(frame.capture)} SGT${fid}`;
      } else {
        sourceLine = `${frame.source} (unverified) ${clock.format(frame.capture)} SGT`;
      }
      const offset = !frozen && !match?.reported && delays ? ` −${Math.round(delays[i])} ms` : '';
      const localSgt = clock.format(performance.timeOrigin + frame.local + (cSnap.synced ? cSnap.offsetMs : 0));
      const parts = [`Rx ${localSgt}${offset}`, sourceLine];
      if (frame.isSource && row.lastLatencyMs != null) {
        parts.push(`lat ${row.lastLatencyMs.toFixed(0)} ms · jit ${row.jitterMs.toFixed(1)} ms`);
      }
      if (rep && rep.clock_uncertainty_ms != null) {
        const s = (rep.clock_offset_ms ?? 0) >= 0 ? '+' : '';
        parts.push(`clk ${rep.utc_verified ? 'UTC' : rep.clock_mode} ${s}${(rep.clock_offset_ms ?? 0).toFixed(1)}±${rep.clock_uncertainty_ms.toFixed(1)} ms`);
      }
      if (sc?.fps) {
        parts.push(`${sc.fps.toFixed(1)} fps`);
      }
      if (problem) parts.push(problem);
      label.textContent = parts.join(' · ');
    });
  }

  freeze.onclick = () => {
    if (frozen) { resume(); render(); return; }
    if (!matchFrames(queues(), performance.now(), delays)) return;
    frozen = true;
    for (const { slider, queue } of rows) {
      slider.max = String(queue.length - 1);
      slider.value = slider.max;
      slider.hidden = false;
      delete slider.dataset.chosen;
    }
    guide.textContent = 'Frozen history: move each slider to the first frame of the same light change. Use arrow keys for single frames. Cancel if the event is not visible in every view.';
    freeze.textContent = 'Cancel';
    apply.hidden = false;
    resetButton.disabled = true;
    render();
  };
  apply.onclick = () => {
    if (!frozen || apply.disabled) return;
    const offsets = eventDelays(selected().map(f => f.local));
    if (!offsets) return;
    delays = offsets;
    resume();
    render();
  };
  resetButton.onclick = reset;
  get('btn-sync').onclick = () => {
    dialog.showModal();
    reset();
    utcClock.start();
    void pollBackendStatus();
    timer = setInterval(() => { if (!frozen) render(); }, 100);
    statusTimer = setInterval(() => { void pollBackendStatus(); }, 1500);
  };
  dialog.addEventListener('close', () => {
    clearInterval(timer);
    clearInterval(statusTimer);
    utcClock.stop();
    reset();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && dialog.open) reset();
  });
  return {
    clear,
    reset,
    setRobot(id) {
      robotId = id || null;
      backendStatus = null;
      if (dialog.open) void pollBackendStatus();
    },
    jpeg(feed, image, header, extra = {}) {
      if (!dialog.open) return;
      const ms = jpegTime(header);
      const idNum = extra.frameId && /^\d+$/.test(extra.frameId) ? Number(extra.frameId) : undefined;
      sample(
        feed.name,
        image,
        {
          ms,
          source: ms != null ? (extra.source === 'livekit_frame_metadata' ? 'LiveKit JPEG' : 'RUA JPEG') : 'No capture time',
          isSource: ms != null,
          id: idNum,
          kind: extra.kind || null,
        },
        performance.now(),
      );
    },
    video(feed, video) {
      if (!names.includes(feed.name)) return () => {};
      let handle;
      const observe = (_, frame) => {
        handle = video.requestVideoFrameCallback(observe);
        if (!dialog.open || frozen) return;
        const local = performance.now();
        sample(feed.name, video, videoTime(feed.track, frame, performance.timeOrigin), local);
      };
      if (video.requestVideoFrameCallback) handle = video.requestVideoFrameCallback(observe);
      else rows.find(r => r.name === feed.name).problem = 'Browser lacks video frame callbacks';
      return () => {
        if (handle != null) video.cancelVideoFrameCallback(handle);
        clear(feed.name);
      };
    },
  };
}
