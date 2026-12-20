"""Trusted backend LiveKit subscriber producing exact timestamped JPEGs.

Why this exists alongside RUA's `GET /cameras/{name}`:
- RUA's `livekit-camera-frames` subscriber preserves `user_timestamp` as
  `x-captured-at-unix-ns` (when the publisher advertises `PTF_USER_TIMESTAMP`),
  but drops `frame_id` and retains only ONE latest frame per track (no ring
  buffer for sub-50 ms cross-camera matching).
- Independent HTTP GETs to RUA Cloud add ~60–150 ms of extra latency and TLS/RTT
  jitter, and share RUA's `MAX_IN_FLIGHT = 4` camera proxy semaphore.
- This subscriber joins RUA's primary and `shared_cameras` LiveKit rooms as a
  hidden, subscribe-only viewer (`GET /media/access-token`, completely separate
  from the robot control session so exclusive-session checks are untouched).
- It buffers decoded `VideoFrame`s per camera, encodes upright JPEGs lazily from
  the EXACT frame whose `user_timestamp` and `frame_id` are returned, and
  performs buffered sweep-line triplet matching targeting `< 50 ms` skew.

Safety invariant:
- `captured_at_unix_ns` is populated ONLY from a nonzero publisher-supplied
  `FrameMetadata.user_timestamp` (multiplied by 1000). It is NEVER derived from
  `VideoFrameEvent.timestamp_us`, local arrival time, or Option B delay offsets.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
import math
import statistics
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from camera_publisher import PublisherReportStore
from clock_sync import UtcClockService, format_sgt_ns

log = logging.getLogger("rua_lk_sub")

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
    from livekit import rtc  # type: ignore

    LIVEKIT_SUBSCRIBER_AVAILABLE = True
    LIVEKIT_IMPORT_ERROR: Optional[str] = None
except Exception as _exc:  # pragma: no cover - optional dependency fallback
    cv2 = None  # type: ignore
    np = None  # type: ignore
    rtc = None  # type: ignore
    LIVEKIT_SUBSCRIBER_AVAILABLE = False
    LIVEKIT_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

JPEG_QUALITY = 85  # Matches Hebbian livekit-cameras camera_media::rgb_to_jpeg
DEFAULT_BUFFER_LEN = 36  # ~2.4 s at 15 fps (covers MAX_AGE = 2.0 s)
DEFAULT_TARGET_SPAN_NS = 50_000_000  # 50 ms target
DEFAULT_MAX_SPAN_NS = 250_000_000  # 250 ms hard survey limit (matches sorting/views.py)
DEFAULT_MAX_AGE_NS = 2_000_000_000  # 2.0 s freshness limit (matches sorting/views.py)
DEFAULT_STALL_NS = 1_000_000_000  # 1.0 s stream stall threshold
DEFAULT_ANCHOR_WINDOW_NS = 150_000_000  # 150 ms around newest common instant
METRICS_WINDOW = 120  # ~8 s of rolling stats at 15 fps
RECONCILE_INTERVAL_S = 15.0
MAX_RECONNECT_S = 20.0

# Rotation enum values match livekit.rtc.VideoRotation (0, 1, 2, 3).
ROT_0 = 0
ROT_90 = 1
ROT_180 = 2
ROT_270 = 3


def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 2)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    val = s[lo] + (s[hi] - s[lo]) * (idx - lo)
    return round(val, 2)


def _stats_summary(values: Sequence[float]) -> Optional[Dict[str, float]]:
    if not values:
        return None
    return {
        "count": len(values),
        "latest": round(values[-1], 2),
        "min": round(min(values), 2),
        "p50": _percentile(values, 50) or 0.0,
        "p95": _percentile(values, 95) or 0.0,
        "max": round(max(values), 2),
        "mean": round(statistics.fmean(values), 2),
        "stdev": round(statistics.pstdev(values), 2) if len(values) >= 2 else 0.0,
    }


def encode_video_frame_jpeg(frame: Any, rotation: int = ROT_0, quality: int = JPEG_QUALITY) -> Tuple[bytes, int, int]:
    """Convert a `livekit.rtc.VideoFrame` to an upright JPEG matching `livekit-camera-frames`."""
    if cv2 is None or np is None:
        raise RuntimeError("opencv-python-headless and numpy are required for JPEG encoding.")
    w = int(frame.width)
    h = int(frame.height)
    if w <= 0 or h <= 0:
        raise ValueError("Invalid video frame dimensions.")

    ftype = int(frame.type)
    i420_type = int(rtc.VideoBufferType.I420) if rtc is not None else 5
    if ftype == i420_type and w % 2 == 0 and h % 2 == 0:
        expected = w * h * 3 // 2
        buf = np.frombuffer(frame.data, dtype=np.uint8, count=expected)
        bgr = cv2.cvtColor(buf.reshape((h * 3 // 2, w)), cv2.COLOR_YUV2BGR_I420)
    elif rtc is not None:
        bgra_frame = frame.convert(rtc.VideoBufferType.BGRA)
        buf = np.frombuffer(bgra_frame.data, dtype=np.uint8, count=w * h * 4)
        bgr = buf.reshape((h, w, 4))[:, :, :3]
    else:
        raise ValueError(f"Unsupported video frame type: {ftype}")

    rot = int(rotation)
    if rot == ROT_90:
        bgr = cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
    elif rot == ROT_180:
        bgr = cv2.rotate(bgr, cv2.ROTATE_180)
    elif rot == ROT_270:
        bgr = cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)

    ok, encoded = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise ValueError("JPEG encoding failed.")
    out_h, out_w = bgr.shape[:2]
    return encoded.tobytes(), int(out_w), int(out_h)


def extract_frame_metadata(meta: Any) -> Tuple[Optional[int], Optional[int]]:
    """Extract `(captured_at_unix_ns, frame_id)` strictly from genuine FrameMetadata."""
    if meta is None:
        return None, None
    ts_ns: Optional[int] = None
    frame_id: Optional[int] = None
    has_field = getattr(meta, "HasField", None)
    try:
        has_ts = has_field("user_timestamp") if callable(has_field) else getattr(meta, "user_timestamp", 0) is not None
    except ValueError:
        has_ts = True
    if has_ts:
        raw_ts = getattr(meta, "user_timestamp", None)
        if isinstance(raw_ts, int) and not isinstance(raw_ts, bool) and raw_ts > 0:
            ts_ns = raw_ts * 1_000
    try:
        has_id = has_field("frame_id") if callable(has_field) else getattr(meta, "frame_id", 0) is not None
    except ValueError:
        has_id = True
    if has_id:
        raw_id = getattr(meta, "frame_id", None)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
            frame_id = raw_id
    return ts_ns, frame_id


@dataclass
class BufferedFrame:
    camera: str
    track_sid: str
    width: int
    height: int
    rotation: int
    captured_at_unix_ns: Optional[int]  # ONLY from publisher FrameMetadata.user_timestamp
    frame_id: Optional[int]  # ONLY from publisher FrameMetadata.frame_id
    render_timestamp_us: int  # WebRTC local monotonic timestamp (NEVER treated as UTC!)
    received_mono_ns: int
    received_wall_ns: int
    received_utc_ns: int
    utc_synced_at_rx: bool
    raw_frame: Any = field(repr=False, default=None)
    _jpeg: Optional[bytes] = field(repr=False, default=None)
    _out_size: Optional[Tuple[int, int]] = field(repr=False, default=None)
    _encode_lock: threading.Lock = field(repr=False, default_factory=threading.Lock)

    @property
    def upright_size(self) -> Tuple[int, int]:
        if self._out_size is not None:
            return self._out_size
        if int(self.rotation) in (ROT_90, ROT_270):
            return (self.height, self.width)
        return (self.width, self.height)

    def to_jpeg(self, quality: int = JPEG_QUALITY) -> bytes:
        with self._encode_lock:
            if self._jpeg is not None:
                return self._jpeg
            if self.raw_frame is None:
                raise ValueError(f"No frame payload available for {self.camera}.")
            jpeg, out_w, out_h = encode_video_frame_jpeg(self.raw_frame, self.rotation, quality=quality)
            self._jpeg = jpeg
            self._out_size = (out_w, out_h)
            return jpeg


@dataclass(frozen=True)
class MatchResult:
    ok: bool
    mode: str  # "source_timestamp" | "calibrated_local" | "uncalibrated_local" | "none"
    source_verified: bool  # True ONLY when matched on genuine publisher-side timestamps
    frames: Dict[str, BufferedFrame]
    span_ns: Optional[int]
    within_target: bool
    reason: str = ""
    missing: Tuple[str, ...] = ()
    untimed: Tuple[str, ...] = ()


def _sweep_best(
    names: Sequence[str],
    series: Mapping[str, List[Tuple[int, BufferedFrame]]],
    *,
    target_span_ns: int,
    anchor_window_ns: int,
) -> Optional[Tuple[Dict[str, BufferedFrame], int]]:
    """Find the tightest-span tuple near the newest instant covered by all streams."""
    if any(not series.get(n) for n in names):
        return None
    anchor = min(series[n][-1][0] for n in names)
    events: List[Tuple[int, int, BufferedFrame]] = []
    for idx, name in enumerate(names):
        for t, frame in series[name]:
            if abs(t - anchor) <= anchor_window_ns:
                events.append((t, idx, frame))
    if not events:
        return None
    events.sort(key=lambda item: item[0])
    current: List[Optional[Tuple[int, BufferedFrame]]] = [None] * len(names)
    best_frames: Optional[Dict[str, BufferedFrame]] = None
    best_span: Optional[int] = None
    best_newest: int = -1
    for t, idx, frame in events:
        current[idx] = (t, frame)
        if any(c is None for c in current):
            continue
        ts = [c[0] for c in current if c is not None]
        span = max(ts) - min(ts)
        newest = min(ts)
        # Prefer any tuple within target; among candidates in the same tier, pick
        # the smallest span (tie-break: freshest) within the narrow anchor window.
        if best_span is None:
            take = True
        else:
            cand_ok = span <= target_span_ns
            best_ok = best_span <= target_span_ns
            if cand_ok != best_ok:
                take = cand_ok
            elif span != best_span:
                take = span < best_span
            else:
                take = newest > best_newest
        if take:
            best_span = span
            best_newest = newest
            best_frames = {names[i]: current[i][1] for i in range(len(names)) if current[i] is not None}
    if best_frames is None or best_span is None:
        return None
    return best_frames, best_span


def match_buffered_frames(
    buffers: Mapping[str, Sequence[BufferedFrame]],
    names: Sequence[str],
    *,
    now_mono_ns: int,
    now_wall_ns: int,
    after_ns: int = 0,
    target_span_ns: int = DEFAULT_TARGET_SPAN_NS,
    max_span_ns: int = DEFAULT_MAX_SPAN_NS,
    max_age_ns: int = DEFAULT_MAX_AGE_NS,
    stall_ns: int = DEFAULT_STALL_NS,
    allow_local_fallback: bool = False,
    local_delays_ns: Optional[Mapping[str, int]] = None,
    anchor_window_ns: int = DEFAULT_ANCHOR_WINDOW_NS,
) -> MatchResult:
    """Match one frame per camera, prioritizing genuine source-side timestamps."""
    missing: List[str] = []
    latest: Dict[str, BufferedFrame] = {}
    for name in names:
        q = buffers.get(name)
        if not q:
            missing.append(name)
            continue
        last = q[-1]
        if last.received_mono_ns > now_mono_ns or now_mono_ns - last.received_mono_ns > stall_ns:
            missing.append(name)
            continue
        latest[name] = last

    if missing:
        return MatchResult(
            ok=False,
            mode="none",
            source_verified=False,
            frames={},
            span_ns=None,
            within_target=False,
            reason=f"Missing or stalled stream: {', '.join(missing)}.",
            missing=tuple(missing),
        )

    untimed = [n for n in names if latest[n].captured_at_unix_ns is None]
    if not untimed:
        series: Dict[str, List[Tuple[int, BufferedFrame]]] = {}
        for name in names:
            items = [
                (f.captured_at_unix_ns, f)
                for f in buffers[name]
                if f.captured_at_unix_ns is not None
                and f.captured_at_unix_ns > after_ns
                and 0 <= now_wall_ns - f.captured_at_unix_ns <= max_age_ns
                and 0 <= now_mono_ns - f.received_mono_ns <= max_age_ns
            ]
            items.sort(key=lambda pair: pair[0])
            series[name] = items
        empty = [n for n in names if not series[n]]
        if empty:
            return MatchResult(
                ok=False,
                mode="source_timestamp",
                source_verified=False,
                frames=latest,
                span_ns=None,
                within_target=False,
                reason=f"Stale, repeated or future camera timestamp: {', '.join(empty)}.",
            )
        # Try narrow fresh window first, then widen to max_span_ns so we still report
        # exact skew when one stream lags slightly.
        picked = _sweep_best(names, series, target_span_ns=target_span_ns, anchor_window_ns=anchor_window_ns)
        if picked is None and max_span_ns > anchor_window_ns:
            picked = _sweep_best(names, series, target_span_ns=target_span_ns, anchor_window_ns=max_span_ns)
        if picked is None:
            raw_ts = [series[n][-1][0] for n in names]
            raw_span = max(raw_ts) - min(raw_ts)
            return MatchResult(
                ok=False,
                mode="source_timestamp",
                source_verified=False,
                frames={n: series[n][-1][1] for n in names},
                span_ns=raw_span,
                within_target=False,
                reason=f"Camera capture times differ by {raw_span / 1e6:.1f} ms (no overlapping window).",
            )
        frames, span_ns = picked
        if span_ns > max_span_ns:
            return MatchResult(
                ok=False,
                mode="source_timestamp",
                source_verified=False,
                frames=frames,
                span_ns=span_ns,
                within_target=False,
                reason=f"Camera capture times differ by {span_ns / 1e6:.1f} ms (limit {max_span_ns / 1e6:.0f} ms).",
            )
        return MatchResult(
            ok=True,
            mode="source_timestamp",
            source_verified=True,
            frames=frames,
            span_ns=span_ns,
            within_target=span_ns <= target_span_ns,
        )

    if not allow_local_fallback:
        return MatchResult(
            ok=False,
            mode="none",
            source_verified=False,
            frames=latest,
            span_ns=None,
            within_target=False,
            reason=f"No capture timestamp: {', '.join(untimed)}.",
            untimed=tuple(untimed),
        )

    # Preview/diagnostic-only Option B fallback: NEVER sets captured_at_unix_ns.
    calibrated = bool(local_delays_ns)
    local_series: Dict[str, List[Tuple[int, BufferedFrame]]] = {}
    for name in names:
        delay = int(local_delays_ns.get(name, 0)) if local_delays_ns else 0
        items = [
            (f.received_mono_ns - delay, f)
            for f in buffers[name]
            if 0 <= now_mono_ns - f.received_mono_ns <= max_age_ns
        ]
        items.sort(key=lambda pair: pair[0])
        local_series[name] = items
    picked = _sweep_best(names, local_series, target_span_ns=target_span_ns, anchor_window_ns=anchor_window_ns)
    mode = "calibrated_local" if calibrated else "uncalibrated_local"
    if picked is None:
        return MatchResult(
            ok=False,
            mode=mode,
            source_verified=False,
            frames=latest,
            span_ns=None,
            within_target=False,
            reason="No overlapping local-arrival frame window yet.",
            untimed=tuple(untimed),
        )
    frames, span_ns = picked
    return MatchResult(
        ok=True,
        mode=mode,
        source_verified=False,
        frames=frames,
        span_ns=span_ns,
        within_target=span_ns <= target_span_ns,
        reason=f"Local-arrival fallback (missing source timestamp: {', '.join(untimed)}).",
        untimed=tuple(untimed),
    )


class _CameraTrackState:
    def __init__(self, camera: str, track_sid: str, room_key: str, mime_type: str, features: Sequence[int]) -> None:
        self.camera = camera
        self.track_sid = track_sid
        self.room_key = room_key
        self.mime_type = mime_type
        self.features = list(features)
        self.buffer: Deque[BufferedFrame] = deque(maxlen=DEFAULT_BUFFER_LEN)
        self.frames_received = 0
        self.frames_with_timestamp = 0
        self.frames_with_frame_id = 0
        self.dropped_frame_ids = 0
        self.duplicate_frame_ids = 0
        self.out_of_order_timestamps = 0
        self.last_frame_id: Optional[int] = None
        self.last_captured_ns: Optional[int] = None
        self.first_rx_mono_ns: Optional[int] = None
        self.last_rx_mono_ns: Optional[int] = None
        self.rx_times_mono_ns: Deque[int] = deque(maxlen=METRICS_WINDOW)
        self.inter_frame_ms: Deque[float] = deque(maxlen=METRICS_WINDOW)
        self.capture_interval_ms: Deque[float] = deque(maxlen=METRICS_WINDOW)
        self.latency_ms: Deque[float] = deque(maxlen=METRICS_WINDOW)
        self.rfc3550_jitter_ms: float = 0.0
        self._prev_transit_ms: Optional[float] = None
        self.subscribed_at = time.time()

    def push(self, frame: BufferedFrame) -> None:
        self.frames_received += 1
        if self.first_rx_mono_ns is None:
            self.first_rx_mono_ns = frame.received_mono_ns
        if self.last_rx_mono_ns is not None:
            dt_ms = (frame.received_mono_ns - self.last_rx_mono_ns) / 1e6
            if 0 <= dt_ms <= 5000:
                self.inter_frame_ms.append(dt_ms)
        self.last_rx_mono_ns = frame.received_mono_ns
        self.rx_times_mono_ns.append(frame.received_mono_ns)

        if frame.captured_at_unix_ns is not None:
            self.frames_with_timestamp += 1
            if self.last_captured_ns is not None:
                if frame.captured_at_unix_ns < self.last_captured_ns:
                    self.out_of_order_timestamps += 1
                else:
                    cdt = (frame.captured_at_unix_ns - self.last_captured_ns) / 1e6
                    if 0 <= cdt <= 5000:
                        self.capture_interval_ms.append(cdt)
            self.last_captured_ns = frame.captured_at_unix_ns
            transit_ms = (frame.received_utc_ns - frame.captured_at_unix_ns) / 1e6
            self.latency_ms.append(transit_ms)
            if self._prev_transit_ms is not None:
                d = abs(transit_ms - self._prev_transit_ms)
                self.rfc3550_jitter_ms += (d - self.rfc3550_jitter_ms) / 16.0
            self._prev_transit_ms = transit_ms

        if frame.frame_id is not None:
            self.frames_with_frame_id += 1
            if self.last_frame_id is not None:
                if frame.frame_id == self.last_frame_id:
                    self.duplicate_frame_ids += 1
                elif frame.frame_id > self.last_frame_id:
                    gap = frame.frame_id - self.last_frame_id - 1
                    if gap > 0 and gap < 10_000:
                        self.dropped_frame_ids += gap
                elif self.last_frame_id == 0xFFFFFFFF and frame.frame_id == 1:
                    pass  # clean uint32 wrap
            self.last_frame_id = frame.frame_id

        self.buffer.append(frame)

    def fps(self, now_mono_ns: int) -> float:
        if self.first_rx_mono_ns is None:
            return 0.0
        window_ns = 3_000_000_000
        cutoff = now_mono_ns - window_ns
        recent_count = sum(1 for t in self.rx_times_mono_ns if t >= cutoff)
        if recent_count == 0:
            return 0.0
        elapsed_s = min(3.0, max(0.5, (now_mono_ns - self.first_rx_mono_ns) / 1e9))
        return round(recent_count / elapsed_s, 2)


def build_frame_provenance(
    frame: BufferedFrame,
    report: Optional[Dict[str, Any]],
    *,
    now_mono_ns: int,
    now_utc_ns: int,
) -> Dict[str, Any]:
    """Build an honest provenance record for a single buffered frame."""
    has_ts = frame.captured_at_unix_ns is not None
    fresh_report = report if (report and report.get("fresh")) else None
    if has_ts:
        source = "livekit_frame_metadata"
        if fresh_report and fresh_report.get("timestamp_basis") in (
            "browser_capture_time",
            "browser_post_encode",
            "browser_canvas_encode",
        ):
            kind = fresh_report["timestamp_basis"]
        else:
            # e.g. native Rust livekit-camera-publisher (host receipt time) or
            # a publisher without an active Studio clock-report.
            kind = "publisher_reported"
    else:
        source = "none"
        kind = "none"

    out_w, out_h = frame.upright_size
    rx_age_ms = max(0.0, (now_mono_ns - frame.received_mono_ns) / 1e6)
    cap_age_ms = (
        (now_utc_ns - frame.captured_at_unix_ns) / 1e6
        if frame.captured_at_unix_ns is not None
        else None
    )
    return {
        "camera": frame.camera,
        "transport": "livekit_subscriber",
        "track_sid": frame.track_sid,
        "width": out_w,
        "height": out_h,
        "rotation_deg": int(frame.rotation) * 90,
        "captured_at_unix_ns": str(frame.captured_at_unix_ns) if has_ts else None,
        "captured_sgt": format_sgt_ns(frame.captured_at_unix_ns) if has_ts else None,
        "frame_id": frame.frame_id,
        "timestamp_source": source,
        "timestamp_kind": kind,
        "verified_exposure": False,  # No hardware-triggered sensor exposure clock on this rig.
        "clock_synced": fresh_report["clock_synced"] if fresh_report else None,
        "utc_verified": fresh_report["utc_verified"] if fresh_report else None,
        "clock_mode": fresh_report["clock_mode"] if fresh_report else ("unknown_remote_host" if has_ts else "none"),
        "clock_offset_ms": fresh_report["clock_offset_ms"] if fresh_report else None,
        "clock_uncertainty_ms": fresh_report["clock_uncertainty_ms"] if fresh_report else None,
        "encode_ms": fresh_report["encode_ms"] if fresh_report else None,
        "orientation": fresh_report["orientation"] if fresh_report else None,
        "received_age_ms": round(rx_age_ms, 2),
        "capture_age_ms": round(cap_age_ms, 2) if cap_age_ms is not None else None,
        "received_sgt": format_sgt_ns(frame.received_utc_ns),
    }


def _feature_names(features: Sequence[int]) -> List[str]:
    mapping = {0: "USER_TIMESTAMP", 1: "FRAME_ID", 2: "USER_DATA"}
    return [mapping.get(int(f), str(f)) for f in features]


class LiveKitSubscriberManager:
    """Manages hidden, subscribe-only LiveKit room connections per robot."""

    def __init__(
        self,
        get_media_access: Callable[[str], Dict[str, Any]],
        *,
        clock: UtcClockService,
        report_store: Optional[PublisherReportStore] = None,
        enabled: bool = True,
    ) -> None:
        self._get_media_access = get_media_access
        self._clock = clock
        self._reports = report_store
        self.enabled = bool(enabled) and LIVEKIT_SUBSCRIBER_AVAILABLE
        self.unavailable_reason = (
            None if self.enabled else (LIVEKIT_IMPORT_ERROR or "Disabled by configuration")
        )
        self._lock = threading.RLock()
        self._tracks: Dict[str, Dict[str, _CameraTrackState]] = {}  # robot_id -> cam -> state
        self._room_status: Dict[str, Dict[str, Dict[str, Any]]] = {}  # robot_id -> room_key -> status
        self._desired_robots: set[str] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._robot_tasks: Dict[str, asyncio.Task[Any]] = {}
        self._closed = False

        if self.enabled:
            # Silence noisy libwebrtc SDP/codec warnings in Studio logs.
            logging.getLogger("livekit").setLevel(logging.ERROR)

    @property
    def available(self) -> bool:
        return self.enabled and not self._closed

    def _ensure_loop(self) -> None:
        if not self.available:
            return
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            ready = threading.Event()

            def runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                stop_ev = asyncio.Event()
                with self._lock:
                    self._loop = loop
                    self._stop_event = stop_ev
                ready.set()
                try:
                    loop.run_until_complete(stop_ev.wait())
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                finally:
                    loop.close()

            self._thread = threading.Thread(target=runner, name="rua-livekit-sub", daemon=True)
            self._thread.start()
        ready.wait(timeout=5.0)

    def ensure_robot(self, robot_id: str) -> None:
        if not self.available or not robot_id:
            return
        self._ensure_loop()
        with self._lock:
            if robot_id in self._desired_robots:
                return
            self._desired_robots.add(robot_id)
            loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(self._start_robot_task, robot_id)

    def _start_robot_task(self, robot_id: str) -> None:
        if self._closed or robot_id in self._robot_tasks:
            return
        assert self._loop is not None
        self._robot_tasks[robot_id] = self._loop.create_task(self._supervise_robot(robot_id))

    async def _fetch_access(self, robot_id: str) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._get_media_access, robot_id)

    async def _supervise_robot(self, robot_id: str) -> None:
        room_tasks: Dict[str, asyncio.Task[Any]] = {}
        try:
            while not self._closed:
                try:
                    access = await self._fetch_access(robot_id)
                    desired: Dict[str, Tuple[str, str]] = {}
                    if access.get("server_url") and access.get("token"):
                        desired["__primary__"] = (access["server_url"], access["token"])
                    for sc in access.get("shared_cameras") or []:
                        if sc.get("name") and sc.get("server_url") and sc.get("token"):
                            desired[str(sc["name"])] = (sc["server_url"], sc["token"])

                    for key in list(room_tasks):
                        if key not in desired:
                            room_tasks.pop(key).cancel()
                    for key, (url, token) in desired.items():
                        existing = room_tasks.get(key)
                        if existing is None or existing.done():
                            room_tasks[key] = asyncio.create_task(
                                self._run_room(robot_id, key, url, token)
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.debug("LiveKit subscriber access refresh for %s failed: %s", robot_id, exc)
                await asyncio.sleep(RECONCILE_INTERVAL_S)
        finally:
            for t in room_tasks.values():
                t.cancel()
            if room_tasks:
                await asyncio.gather(*room_tasks.values(), return_exceptions=True)

    def _set_room_status(self, robot_id: str, room_key: str, **fields: Any) -> None:
        with self._lock:
            rmap = self._room_status.setdefault(robot_id, {})
            cur = rmap.get(room_key, {})
            cur.update(fields, updated_at=time.time())
            rmap[room_key] = cur

    async def _run_room(self, robot_id: str, room_key: str, initial_url: str, initial_token: str) -> None:
        backoff = 1.0
        url: Optional[str] = initial_url
        token: Optional[str] = initial_token
        while not self._closed:
            room = rtc.Room()
            disconnected = asyncio.Event()
            stream_tasks: Dict[str, asyncio.Task[Any]] = {}

            def cam_name(participant: Any) -> str:
                return str(participant.identity) if room_key == "__primary__" else room_key

            def on_subscribed(track: Any, pub: Any, participant: Any) -> None:
                if track.kind != rtc.TrackKind.KIND_VIDEO:
                    return
                try:
                    pub.set_enabled(True)
                    if hasattr(pub, "set_video_quality"):
                        pub.set_video_quality(rtc.VideoQuality.HIGH)
                except Exception:
                    pass
                sid = str(pub.sid or track.sid)
                name = cam_name(participant)
                features: List[int] = []
                info = getattr(pub, "_info", None)
                if info is not None:
                    features = [int(x) for x in getattr(info, "frame_metadata_features", [])]
                mime = str(getattr(pub, "mime_type", "") or "")
                old = stream_tasks.pop(sid, None)
                if old:
                    old.cancel()
                stream_tasks[sid] = asyncio.create_task(
                    self._consume_track(robot_id, room_key, name, sid, mime, features, track)
                )

            def on_unsubscribed(track: Any, pub: Any, participant: Any) -> None:
                sid = str(getattr(pub, "sid", None) or getattr(track, "sid", ""))
                t = stream_tasks.pop(sid, None)
                if t:
                    t.cancel()
                name = cam_name(participant)
                with self._lock:
                    tmap = self._tracks.get(robot_id, {})
                    cur = tmap.get(name)
                    if cur and cur.track_sid == sid:
                        del tmap[name]

            def on_disconnected(*_args: Any) -> None:
                disconnected.set()

            room.on("track_subscribed", on_subscribed)
            room.on("track_unsubscribed", on_unsubscribed)
            room.on("disconnected", on_disconnected)

            try:
                if not url or not token:
                    access = await self._fetch_access(robot_id)
                    if room_key == "__primary__":
                        url, token = access.get("server_url"), access.get("token")
                    else:
                        match = next(
                            (sc for sc in (access.get("shared_cameras") or []) if sc.get("name") == room_key),
                            None,
                        )
                        if not match:
                            self._set_room_status(robot_id, room_key, state="removed")
                            return
                        url, token = match.get("server_url"), match.get("token")
                    if not url or not token:
                        raise RuntimeError("Missing LiveKit media access token")

                self._set_room_status(robot_id, room_key, state="connecting", error=None)
                await room.connect(url, token, options=rtc.RoomOptions(auto_subscribe=True, connect_timeout=8.0))
                # Consume the short-lived (30 s) join token; always fetch a fresh one on reconnect.
                url, token = None, None
                backoff = 1.0
                self._set_room_status(robot_id, room_key, state="connected", room=room.name, error=None)
                log.info("LiveKit subscriber connected: robot=%s key=%s", robot_id[:8], room_key)

                # Attach any already-subscribed tracks.
                for p in room.remote_participants.values():
                    for pub in p.track_publications.values():
                        if pub.track is not None and pub.kind == rtc.TrackKind.KIND_VIDEO:
                            sid = str(pub.sid)
                            if sid not in stream_tasks:
                                on_subscribed(pub.track, pub, p)

                await disconnected.wait()
                self._set_room_status(robot_id, room_key, state="disconnected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                url, token = None, None
                self._set_room_status(robot_id, room_key, state="error", error=str(exc))
                log.debug("LiveKit subscriber room %s error: %s", room_key, exc)
            finally:
                for t in stream_tasks.values():
                    t.cancel()
                if stream_tasks:
                    await asyncio.gather(*stream_tasks.values(), return_exceptions=True)
                with self._lock:
                    tmap = self._tracks.get(robot_id, {})
                    for cname in [k for k, v in tmap.items() if v.room_key == room_key]:
                        del tmap[cname]
                try:
                    await room.disconnect()
                except Exception:
                    pass

            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, MAX_RECONNECT_S)

    async def _consume_track(
        self,
        robot_id: str,
        room_key: str,
        camera: str,
        sid: str,
        mime: str,
        features: List[int],
        track: Any,
    ) -> None:
        state = _CameraTrackState(camera, sid, room_key, mime, features)
        with self._lock:
            self._tracks.setdefault(robot_id, {})[camera] = state
        stream = rtc.VideoStream.from_track(track=track, capacity=8)
        try:
            async for ev in stream:
                rx_mono = time.monotonic_ns()
                rx_wall = time.time_ns()
                utc_ok, utc_off, _ = self._clock.offset_and_uncertainty_ns()
                rx_utc = rx_wall + (utc_off if utc_ok else 0)
                cap_ns, frame_id = extract_frame_metadata(ev.metadata)
                bf = BufferedFrame(
                    camera=camera,
                    track_sid=sid,
                    width=int(ev.frame.width),
                    height=int(ev.frame.height),
                    rotation=int(ev.rotation),
                    captured_at_unix_ns=cap_ns,
                    frame_id=frame_id,
                    render_timestamp_us=int(ev.timestamp_us),
                    received_mono_ns=rx_mono,
                    received_wall_ns=rx_wall,
                    received_utc_ns=rx_utc,
                    utc_synced_at_rx=utc_ok,
                    raw_frame=ev.frame,
                )
                with self._lock:
                    cur = self._tracks.get(robot_id, {}).get(camera)
                    if cur is state:
                        state.push(bf)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("LiveKit video stream %s (%s) ended: %s", camera, sid, exc)
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass
            with self._lock:
                tmap = self._tracks.get(robot_id, {})
                if tmap.get(camera) is state:
                    del tmap[camera]

    def _report_for(self, robot_id: str, camera: str) -> Optional[Dict[str, Any]]:
        return self._reports.get(robot_id, camera) if self._reports is not None else None

    def get_latest_frame(
        self,
        robot_id: str,
        camera: str,
        *,
        max_rx_age_ns: int = DEFAULT_MAX_AGE_NS,
    ) -> Optional[Tuple[bytes, Dict[str, Any]]]:
        """Return `(jpeg_bytes, provenance)` for the newest buffered frame, if fresh."""
        if not self.available:
            return None
        self.ensure_robot(robot_id)
        now_mono = time.monotonic_ns()
        now_utc = self._clock.utc_now_ns()
        with self._lock:
            state = self._tracks.get(robot_id, {}).get(camera)
            if not state or not state.buffer:
                return None
            bf = state.buffer[-1]
        if now_mono - bf.received_mono_ns > max_rx_age_ns:
            return None
        jpeg = bf.to_jpeg()
        prov = build_frame_provenance(
            bf, self._report_for(robot_id, camera), now_mono_ns=now_mono, now_utc_ns=now_utc
        )
        return jpeg, prov

    def match_cameras(
        self,
        robot_id: str,
        names: Sequence[str],
        *,
        after_ns: int = 0,
        target_span_ns: int = DEFAULT_TARGET_SPAN_NS,
        max_span_ns: int = DEFAULT_MAX_SPAN_NS,
        max_age_ns: int = DEFAULT_MAX_AGE_NS,
        stall_ns: int = DEFAULT_STALL_NS,
        allow_local_fallback: bool = False,
        local_delays_ns: Optional[Mapping[str, int]] = None,
    ) -> Tuple[MatchResult, Dict[str, Dict[str, Any]]]:
        """Match buffered frames across `names` and return `(MatchResult, provenance_by_cam)`."""
        if not self.available:
            return (
                MatchResult(
                    ok=False, mode="none", source_verified=False, frames={},
                    span_ns=None, within_target=False, reason="LiveKit subscriber unavailable.",
                    missing=tuple(names),
                ),
                {},
            )
        self.ensure_robot(robot_id)
        now_mono = time.monotonic_ns()
        now_wall = time.time_ns()
        now_utc = self._clock.utc_now_ns()
        with self._lock:
            tmap = self._tracks.get(robot_id, {})
            buffers = {n: list(tmap[n].buffer) if n in tmap else [] for n in names}
        res = match_buffered_frames(
            buffers,
            names,
            now_mono_ns=now_mono,
            now_wall_ns=now_wall,
            after_ns=after_ns,
            target_span_ns=target_span_ns,
            max_span_ns=max_span_ns,
            max_age_ns=max_age_ns,
            stall_ns=stall_ns,
            allow_local_fallback=allow_local_fallback,
            local_delays_ns=local_delays_ns,
        )
        prov = {
            n: build_frame_provenance(
                bf, self._report_for(robot_id, n), now_mono_ns=now_mono, now_utc_ns=now_utc
            )
            for n, bf in res.frames.items()
        }
        return res, prov

    def snapshot(self, robot_id: str, rig_cameras: Sequence[str] = ("overhead", "wormeye", "host2_arm23_wrist")) -> Dict[str, Any]:
        """Return live per-camera timing, latency, jitter, freshness, and sync metrics."""
        now_mono = time.monotonic_ns()
        now_wall = time.time_ns()
        now_utc = self._clock.utc_now_ns()
        cameras_out: Dict[str, Any] = {}
        buffers: Dict[str, List[BufferedFrame]] = {}
        with self._lock:
            rooms = {k: dict(v) for k, v in self._room_status.get(robot_id, {}).items()}
            tmap = dict(self._tracks.get(robot_id, {}))
            for name, st in sorted(tmap.items()):
                buf = list(st.buffer)
                buffers[name] = buf
                last = buf[-1] if buf else None
                report = self._report_for(robot_id, name)
                prov = (
                    build_frame_provenance(last, report, now_mono_ns=now_mono, now_utc_ns=now_utc)
                    if last is not None
                    else None
                )
                cameras_out[name] = {
                    "camera": name,
                    "track_sid": st.track_sid,
                    "room_key": st.room_key,
                    "mime_type": st.mime_type,
                    "advertised_features": _feature_names(st.features),
                    "buffered_frames": len(buf),
                    "frames_received": st.frames_received,
                    "frames_with_timestamp": st.frames_with_timestamp,
                    "frames_with_frame_id": st.frames_with_frame_id,
                    "dropped_frame_ids": st.dropped_frame_ids,
                    "duplicate_frame_ids": st.duplicate_frame_ids,
                    "out_of_order_timestamps": st.out_of_order_timestamps,
                    "fps": st.fps(now_mono),
                    "rfc3550_jitter_ms": round(st.rfc3550_jitter_ms, 2) if st.frames_with_timestamp >= 2 else None,
                    "inter_frame_ms": _stats_summary(list(st.inter_frame_ms)),
                    "capture_interval_ms": _stats_summary(list(st.capture_interval_ms)),
                    "latency_ms": _stats_summary(list(st.latency_ms)),
                    "latest": prov,
                    "publisher_report": report,
                }

        # Evaluate 3-camera rig sync (source-only AND with local fallback for diagnostics).
        source_match = match_buffered_frames(
            buffers, rig_cameras, now_mono_ns=now_mono, now_wall_ns=now_wall, allow_local_fallback=False
        )
        preview_match = (
            source_match
            if source_match.ok
            else match_buffered_frames(
                buffers, rig_cameras, now_mono_ns=now_mono, now_wall_ns=now_wall, allow_local_fallback=True
            )
        )

        # Pairwise source-timestamp skew for every pair of currently timestamped cameras.
        timed = [
            n for n, buf in sorted(buffers.items())
            if buf and buf[-1].captured_at_unix_ns is not None and now_mono - buf[-1].received_mono_ns <= DEFAULT_STALL_NS
        ]
        pairwise: Dict[str, Any] = {}
        for i in range(len(timed)):
            for j in range(i + 1, len(timed)):
                a, b = timed[i], timed[j]
                pm = match_buffered_frames(
                    buffers, (a, b), now_mono_ns=now_mono, now_wall_ns=now_wall, allow_local_fallback=False
                )
                pairwise[f"{a}<->{b}"] = {
                    "ok": pm.ok,
                    "span_ms": round(pm.span_ns / 1e6, 2) if pm.span_ns is not None else None,
                    "within_50ms": pm.within_target,
                    "reason": pm.reason or None,
                }

        def _fmt_match(m: MatchResult) -> Dict[str, Any]:
            return {
                "ok": m.ok,
                "mode": m.mode,
                "source_verified": m.source_verified,
                "span_ms": round(m.span_ns / 1e6, 2) if m.span_ns is not None else None,
                "within_50ms": m.within_target,
                "reason": m.reason or None,
                "missing": list(m.missing),
                "untimed": list(m.untimed),
                "selected": {
                    n: {
                        "captured_at_unix_ns": str(f.captured_at_unix_ns) if f.captured_at_unix_ns else None,
                        "captured_sgt": format_sgt_ns(f.captured_at_unix_ns),
                        "frame_id": f.frame_id,
                        "received_age_ms": round((now_mono - f.received_mono_ns) / 1e6, 2),
                    }
                    for n, f in m.frames.items()
                },
            }

        return {
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "robot_id": robot_id,
            "sgt_now": format_sgt_ns(now_utc, include_date=True),
            "rooms": rooms,
            "cameras": cameras_out,
            "rig_cameras": list(rig_cameras),
            "source_match": _fmt_match(source_match),
            "preview_match": _fmt_match(preview_match),
            "pairwise_source_skew": pairwise,
        }

    def close(self) -> None:
        self._closed = True
        with self._lock:
            loop = self._loop
            stop_ev = self._stop_event
            thread = self._thread
        if loop and stop_ev and loop.is_running():
            loop.call_soon_threadsafe(stop_ev.set)
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=4.0)
