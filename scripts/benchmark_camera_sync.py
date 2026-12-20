#!/usr/bin/env python3
"""Read-only benchmark for RUA Studio camera synchronization & JPEG timestamps.

Never connects a robot control session, never sends commands/jobs, and never
initiates physical robot motion.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


def _get_json(url: str, *, ctx: Optional[ssl.SSLContext] = None, timeout: float = 8.0) -> Dict[str, Any]:
    with urllib.request.urlopen(url, context=ctx, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _get_jpeg(url: str, *, timeout: float = 8.0) -> Dict[str, Any]:
    t0 = time.time_ns()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read()
            t1 = time.time_ns()
            cap = r.headers.get("X-Captured-At-Unix-Ns")
            cap_ns = int(cap) if cap and cap.isdigit() else None
            return {
                "ok": True,
                "status": r.status,
                "bytes": len(body),
                "valid_jpeg": body.startswith(b"\xff\xd8") and body.endswith(b"\xff\xd9"),
                "rtt_ms": round((t1 - t0) / 1e6, 2),
                "captured_at_unix_ns": cap_ns,
                "captured_sgt": r.headers.get("X-Captured-Sgt"),
                "frame_id": r.headers.get("X-Frame-Id"),
                "transport": r.headers.get("X-Frame-Transport"),
                "timestamp_source": r.headers.get("X-Timestamp-Source"),
                "timestamp_kind": r.headers.get("X-Timestamp-Kind"),
                "verified_exposure": r.headers.get("X-Verified-Exposure"),
                "age_ms": round((t1 - cap_ns) / 1e6, 2) if cap_ns else None,
            }
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "status": 0, "error": str(exc)}


def _pct(vals: List[float], p: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    idx = (len(s) - 1) * (p / 100.0)
    lo, hi = math.floor(idx), math.ceil(idx)
    return round(s[lo] + (s[hi] - s[lo]) * (idx - lo), 2)


def _summarize(vals: List[float]) -> Optional[Dict[str, Any]]:
    if not vals:
        return None
    return {
        "n": len(vals),
        "min": round(min(vals), 2),
        "p50": _pct(vals, 50),
        "p95": _pct(vals, 95),
        "max": round(max(vals), 2),
        "mean": round(statistics.fmean(vals), 2),
        "stdev": round(statistics.pstdev(vals), 2) if len(vals) >= 2 else 0.0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only camera sync benchmark")
    ap.add_argument("--studio", default="http://127.0.0.1:8797")
    ap.add_argument("--robot", default="3a5b6731-c72f-4524-bbf5-ad978ca9bc4e")
    ap.add_argument("--cameras", default="overhead,wormeye,host2_arm23_wrist")
    ap.add_argument("--samples", type=int, default=30)
    ap.add_argument("--interval", type=float, default=0.2)
    ap.add_argument("--jpeg-rounds", type=int, default=5)
    ap.add_argument("--ca-cert", default=".tls/rua-cam-ca.crt")
    args = ap.parse_args()

    cams = [c.strip() for c in args.cameras.split(",") if c.strip()]
    base = args.studio.rstrip("/")
    rid = urllib.parse.quote(args.robot)

    status = _get_json(f"{base}/api/robots/{rid}/cameras/sync-status")
    pub = status.get("publisher") or {}
    https_check: Dict[str, Any] = {"tested": False}
    if pub.get("https_page_url") and Path(args.ca_cert).is_file():
        ctx = ssl.create_default_context(cafile=args.ca_cert)
        for label, url in [("lan", pub["https_page_url"]), ("loopback", pub.get("https_loopback_url"))]:
            if not url:
                continue
            time_url = urllib.parse.urljoin(url, "api/time")
            try:
                t0 = time.monotonic()
                payload = _get_json(time_url, ctx=ctx, timeout=5.0)
                dt = (time.monotonic() - t0) * 1000
                https_check[label] = {"ok": True, "url": time_url, "rtt_ms": round(dt, 2), "synced": payload.get("synced")}
            except Exception as exc:
                https_check[label] = {"ok": False, "url": time_url, "error": str(exc)}
        https_check["tested"] = True

    # Sample buffered sync-snapshot over time.
    source_spans: List[float] = []
    source_within_50 = 0
    preview_spans: List[float] = []
    preview_within_50 = 0
    preview_modes: Dict[str, int] = {}
    naive_spans: List[float] = []
    freshness_by_cam: Dict[str, List[float]] = {c: [] for c in cams}
    cam_qs = urllib.parse.quote(",".join(cams))

    for _ in range(args.samples):
        snap_src = _get_json(f"{base}/api/robots/{rid}/cameras/sync-snapshot?cameras={cam_qs}&allow_local=0")
        if snap_src.get("ok") and snap_src.get("span_ms") is not None:
            source_spans.append(float(snap_src["span_ms"]))
            if snap_src.get("within_50ms"):
                source_within_50 += 1
        snap_prev = _get_json(f"{base}/api/robots/{rid}/cameras/sync-snapshot?cameras={cam_qs}&allow_local=1")
        m = str(snap_prev.get("mode"))
        preview_modes[m] = preview_modes.get(m, 0) + 1
        if snap_prev.get("ok") and snap_prev.get("span_ms") is not None:
            preview_spans.append(float(snap_prev["span_ms"]))
            if snap_prev.get("within_50ms"):
                preview_within_50 += 1
        for c, f in (snap_prev.get("frames") or {}).items():
            if f.get("received_age_ms") is not None:
                freshness_by_cam.setdefault(c, []).append(float(f["received_age_ms"]))

        # Also compare naive latest-frame source span from sync-status.
        st = _get_json(f"{base}/api/robots/{rid}/cameras/sync-status")
        scams = (st.get("subscriber") or {}).get("cameras") or {}
        latest_ts = []
        for c in cams:
            cap = ((scams.get(c) or {}).get("latest") or {}).get("captured_at_unix_ns")
            if cap and str(cap).isdigit():
                latest_ts.append(int(cap))
        if len(latest_ts) == len(cams):
            naive_spans.append((max(latest_ts) - min(latest_ts)) / 1e6)
        time.sleep(args.interval)

    # Compare JPEG extraction: RUA HTTP vs backend LiveKit subscriber.
    jpeg_cmp: Dict[str, Any] = {"rua": {}, "livekit": {}, "rua_parallel_spans_ms": [], "livekit_parallel_spans_ms": []}
    for src in ("rua", "livekit"):
        per_cam: Dict[str, List[Dict[str, Any]]] = {c: [] for c in cams}
        for _ in range(args.jpeg_rounds):
            with ThreadPoolExecutor(max_workers=len(cams)) as pool:
                futs = {c: pool.submit(_get_jpeg, f"{base}/api/robots/{rid}/cameras/{urllib.parse.quote(c)}?source={src}") for c in cams}
                res = {c: f.result() for c, f in futs.items()}
            caps = []
            for c, r in res.items():
                per_cam[c].append(r)
                if r.get("captured_at_unix_ns"):
                    caps.append(r["captured_at_unix_ns"])
            if len(caps) == len(cams):
                jpeg_cmp[f"{src}_parallel_spans_ms"].append(round((max(caps) - min(caps)) / 1e6, 2))
            time.sleep(0.15)
        for c, rows in per_cam.items():
            ok_rows = [r for r in rows if r.get("ok")]
            jpeg_cmp[src][c] = {
                "ok": len(ok_rows),
                "total": len(rows),
                "with_timestamp": sum(1 for r in ok_rows if r.get("captured_at_unix_ns")),
                "with_frame_id": sum(1 for r in ok_rows if r.get("frame_id")),
                "rtt_ms": _summarize([r["rtt_ms"] for r in ok_rows]),
                "age_ms": _summarize([r["age_ms"] for r in ok_rows if r.get("age_ms") is not None]),
                "sample": ok_rows[-1] if ok_rows else (rows[-1] if rows else None),
            }

    final_status = _get_json(f"{base}/api/robots/{rid}/cameras/sync-status")
    report = {
        "cameras_tested": cams,
        "clock": final_status.get("clock"),
        "https_check": https_check,
        "publisher_reports": final_status.get("reports"),
        "subscriber_cameras": (final_status.get("subscriber") or {}).get("cameras"),
        "pairwise_source_skew": (final_status.get("subscriber") or {}).get("pairwise_source_skew"),
        "sync_matching": {
            "samples": args.samples,
            "source_buffered_span_ms": _summarize(source_spans),
            "source_within_50ms_count": source_within_50,
            "source_within_50ms_pct": round(100.0 * source_within_50 / len(source_spans), 1) if source_spans else None,
            "source_naive_latest_span_ms": _summarize(naive_spans),
            "preview_modes": preview_modes,
            "preview_span_ms": _summarize(preview_spans),
            "preview_within_50ms_count": preview_within_50,
            "preview_within_50ms_pct": round(100.0 * preview_within_50 / len(preview_spans), 1) if preview_spans else None,
            "selected_frame_rx_age_ms": {c: _summarize(v) for c, v in freshness_by_cam.items()},
        },
        "jpeg_comparison": jpeg_cmp,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
