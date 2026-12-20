"""Tests for UTC clock sync, isolated HTTPS publisher, LiveKit subscriber, and sync safety."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import ssl
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from app import RuaWebServer
from camera_publisher import (
    PublisherHost,
    PublisherHttpsServer,
    PublisherReportStore,
    ensure_tls_certificates,
    render_qr_svg_data_url,
    rewrite_camera_invite,
)
from clock_sync import NtpSample, UtcClockService, format_sgt_ns, select_consensus
from livekit_subscriber import (
    BufferedFrame,
    LIVEKIT_SUBSCRIBER_AVAILABLE,
    ROT_0,
    ROT_90,
    ROT_180,
    ROT_270,
    _CameraTrackState,
    build_frame_provenance,
    encode_video_frame_jpeg,
    extract_frame_metadata,
    match_buffered_frames,
)
from rua_sdk_bridge import RuaConfig, RuaSdkClient
try:
    from sorting.views import CAMERAS, STATION_ROBOT, provenance_issue, survey  # type: ignore[import-not-found]
    _HAS_SORTING_VIEWS = True
except ImportError:
    _HAS_SORTING_VIEWS = False
    CAMERAS = STATION_ROBOT = provenance_issue = survey = None  # type: ignore[assignment]


def _fake_jwt(sub: str, room: str = "rua-room", exp: int = 1_900_000_000) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp, 'video': {'room': room, 'canPublish': True, 'canPublishSources': ['camera'], 'canSubscribe': False}})}.sig"


def _ntp(server: str, offset_ms: float, unc_ms: float, *, stratum: int = 1, delay_ms: float = 4.0) -> NtpSample:
    return NtpSample(
        server=server,
        address="127.0.0.1",
        stratum=stratum,
        offset_ns=int(offset_ms * 1e6),
        delay_ns=int(delay_ms * 1e6),
        root_delay_ns=0,
        root_dispersion_ns=int(max(0.0, unc_ms - delay_ms / 2) * 1e6),
        uncertainty_ns=int(unc_ms * 1e6),
        sampled_mono_ns=time.monotonic_ns(),
        sampled_wall_ns=time.time_ns(),
    )


def _bf(
    cam: str,
    rx_mono_ms: float,
    cap_ms: float | None,
    *,
    frame_id: int | None = None,
    jpeg: bytes = b"\xff\xd8\xff\xe0test\xff\xd9",
) -> BufferedFrame:
    rx_ns = int(round(rx_mono_ms * 1_000)) * 1_000
    cap_ns = int(round(cap_ms * 1_000)) * 1_000 if cap_ms is not None else None
    return BufferedFrame(
        camera=cam,
        track_sid=f"TR_{cam}",
        width=1280,
        height=720,
        rotation=ROT_0,
        captured_at_unix_ns=cap_ns,
        frame_id=frame_id,
        render_timestamp_us=123456,
        received_mono_ns=rx_ns,
        received_wall_ns=rx_ns,
        received_utc_ns=rx_ns,
        utc_synced_at_rx=True,
        _jpeg=jpeg,
    )


class ClockSyncTests(unittest.TestCase):
    def test_format_sgt(self) -> None:
        # 2026-12-20T05:45:00.123Z == 2026-12-20 13:45:00.123 SGT
        ns = 1_797_745_500_123_456_000
        self.assertEqual(format_sgt_ns(ns), "13:45:00.123 SGT")
        self.assertEqual(format_sgt_ns(ns, include_date=True), "2026-12-20 13:45:00.123 SGT")
        self.assertIsNone(format_sgt_ns(None))
        self.assertIsNone(format_sgt_ns(0))

    def test_consensus_rejects_falseticker(self) -> None:
        samples = [
            _ntp("good1", 3.0, 5.0),
            _ntp("good2", 3.5, 8.0),
            _ntp("bad", 500.0, 2.0),  # low claimed uncertainty, but disagrees with majority
        ]
        res = select_consensus(samples)
        assert res is not None
        best, offset_ns, unc_ns, inliers = res
        self.assertEqual(best.server, "good1")
        self.assertEqual(offset_ns, 3_000_000)
        self.assertEqual(unc_ns, 5_000_000)
        self.assertEqual({s.server for s in inliers}, {"good1", "good2"})

    def test_consensus_all_disagree_widens_uncertainty(self) -> None:
        samples = [_ntp("a", 0.0, 2.0), _ntp("b", 100.0, 2.0), _ntp("c", 300.0, 2.0)]
        res = select_consensus(samples)
        assert res is not None
        _best, offset_ns, unc_ns, _inliers = res
        self.assertEqual(offset_ns, 100_000_000)
        self.assertGreaterEqual(unc_ns, 150_000_000)

    def test_service_unsynced_and_synced_payload(self) -> None:
        def fake_query(host: str, timeout: float = 1.5) -> NtpSample:
            return _ntp(host, 10.0, 6.0)

        svc = UtcClockService(servers=("s1", "s2"), probes_per_server=1, query_fn=fake_query)
        before = svc.time_exchange_payload(time.time_ns(), time.monotonic_ns())
        self.assertFalse(before["synced"])
        self.assertIsNone(before["server_uncertainty_ms"])

        snap = svc.sync_now()
        self.assertTrue(snap["synced"])
        self.assertAlmostEqual(snap["offset_ms"], 10.0, places=2)
        t_wall = time.time_ns()
        t_mono = time.monotonic_ns()
        ex = svc.time_exchange_payload(t_wall, t_mono)
        self.assertTrue(ex["synced"])
        self.assertEqual(ex["t1_ns"], str(t_wall + 10_000_000))
        self.assertGreaterEqual(ex["t2_us"], ex["t1_us"])

        # A noisy transient Wi-Fi spike must not overwrite a fresh tight lock.
        svc._query_fn = lambda host, timeout=1.5: _ntp(host, 95.0, 80.0, delay_ms=150.0)
        after_spike = svc.sync_now()
        self.assertAlmostEqual(after_spike["offset_ms"], 10.0, places=2)
        self.assertLess(after_spike["uncertainty_ms"], 10.0)

        # Mark last sync 20 minutes old -> stale and no longer synced.
        svc._last_sync_mono_ns = time.monotonic_ns() - 1200 * 10**9
        stale = svc.snapshot()
        self.assertFalse(stale["synced"])
        self.assertTrue(stale["stale"])


class PublisherAndHttpsTests(unittest.TestCase):
    def test_invite_rewrite_keeps_credentials_in_fragment_only(self) -> None:
        store = PublisherReportStore()
        tok = _fake_jwt("overhead", room="rua-abc", exp=int(time.time()) + 3600)
        raw = {
            "camera_name": "overhead",
            "server_url": "wss://rua-production-hebbian.livekit.cloud",
            "token": tok,
            "url": f"https://hebbian-robotics.github.io/livekit-cameras/#url=wss%3A%2F%2Frua-production-hebbian.livekit.cloud&token={tok}",
            "qr_code_image": "data:image/svg+xml;base64,OLD",
        }
        inv = rewrite_camera_invite(
            raw,
            robot_id="r1",
            page_url="https://192.168.100.63:8443/cam/",
            local_page_url="http://127.0.0.1:8795/cam/",
            report_store=store,
        )
        parsed = urllib.parse.urlsplit(inv["url"])
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "192.168.100.63:8443")
        self.assertEqual(parsed.path, "/cam/")
        self.assertEqual(parsed.query, "")  # Never leak tokens in query string!
        frag = dict(urllib.parse.parse_qsl(parsed.fragment))
        self.assertEqual(frag["url"], raw["server_url"])
        self.assertEqual(frag["token"], tok)
        self.assertIn("rk", frag)
        self.assertEqual(inv["room"], "rua-abc")
        self.assertEqual(inv["camera_name"], "overhead")
        self.assertTrue(inv["qr_code_image"].startswith("data:image/svg+xml;base64,"))
        svg = base64.b64decode(inv["qr_code_image"].split(",", 1)[1]).decode("utf-8")
        self.assertIn("<svg", svg)

        # External publisher URL must NOT receive the local Studio report key.
        ext = rewrite_camera_invite(
            raw,
            robot_id="r1",
            page_url="https://cams.example.com/cam/",
            local_page_url="http://127.0.0.1:8795/cam/",
            report_store=store,
            include_report_key_in_primary=False,
        )
        ext_frag = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(ext["url"]).fragment))
        self.assertNotIn("rk", ext_frag)

    def test_report_store_auth_and_sanitization(self) -> None:
        store = PublisherReportStore()
        key = store.issue_key("r1", "wormeye")
        self.assertIsNone(store.record("wrong-key-12345", {"state": "streaming"}))
        saved = store.record(
            key,
            {
                "state": "streaming",
                "metadata_enabled": True,
                "clock_synced": True,
                "utc_verified": True,
                "clock_mode": "utc_sntp",
                "clock_offset_ms": 2.3456,
                "clock_uncertainty_ms": 7.89,
                "timestamp_basis": "browser_post_encode",
                "transform_api": "RTCRtpScriptTransform",
                "last_frame_id": 42,
                "token": "SHOULD_NEVER_BE_STORED",
            },
        )
        assert saved is not None
        self.assertNotIn("token", saved)
        self.assertEqual(saved["clock_offset_ms"], 2.346)
        self.assertEqual(saved["last_frame_id"], 42)
        self.assertTrue(saved["fresh"])

    def test_isolated_https_server_tls_and_strict_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tls_dir = Path(tmp) / "tls"
            tls = ensure_tls_certificates(tls_dir, extra_ips=["127.0.0.1"], extra_hosts=["localhost"])
            self.assertEqual(os.stat(tls.key_path).st_mode & 0o777, 0o600)
            assert tls.ca_cert_path is not None
            # Re-running with same SANs reuses the existing cert.
            tls2 = ensure_tls_certificates(tls_dir, extra_ips=["127.0.0.1"], extra_hosts=["localhost"])
            self.assertEqual(tls.fingerprint_sha256, tls2.fingerprint_sha256)
            # Changing SANs regenerates leaf cert while keeping CA.
            tls3 = ensure_tls_certificates(tls_dir, extra_ips=["127.0.0.1", "10.0.0.5"], extra_hosts=["localhost"])
            self.assertEqual(tls.ca_fingerprint_sha256, tls3.ca_fingerprint_sha256)
            self.assertNotEqual(tls.fingerprint_sha256, tls3.fingerprint_sha256)

            clock = UtcClockService(auto_start=False)
            store = PublisherReportStore()
            rk = store.issue_key("r1", "overhead")
            srv = PublisherHttpsServer(("127.0.0.1", 0), tls=tls3, clock=clock, report_store=store)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            ctx = ssl.create_default_context(cafile=str(tls3.ca_cert_path))
            try:
                for ok_path in (
                    "/cam/",
                    "/cam/app.js",
                    "/cam/fm-synced.worker.js",
                    "/cam/clock-sync.js",
                    "/cam/api/time",
                    "/cam/ca.crt",
                    "/cam/health",
                    "/static/vendor/livekit-2.26.3/livekit-client.umd.js",
                ):
                    with urllib.request.urlopen(f"https://127.0.0.1:{port}{ok_path}", context=ctx, timeout=5) as r:
                        self.assertEqual(r.status, 200, ok_path)
                        self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
                        self.assertIn("worker-src 'self'", r.headers.get("Content-Security-Policy", ""))
                        self.assertIn("camera=(self)", r.headers.get("Permissions-Policy", ""))
                        self.assertIn("microphone=()", r.headers.get("Permissions-Policy", ""))

                for blocked in (
                    "/api/health",
                    "/api/robots",
                    "/api/robots/r1/state",
                    "/api/robots/r1/media/access-token",
                    "/api/planner",
                    "/static/app.js",
                    "/static/index.html",
                    "/cam/../app.js",
                    "/cam/..%2fapp.js",
                    "/cam/rua-cam-ca.key",
                ):
                    with self.assertRaises(urllib.error.HTTPError, msg=blocked) as cm:
                        urllib.request.urlopen(f"https://127.0.0.1:{port}{blocked}", context=ctx, timeout=5)
                    self.assertEqual(cm.exception.code, 404, blocked)

                # Blocked POST to robot control
                req_cmd = urllib.request.Request(
                    f"https://127.0.0.1:{port}/api/robots/r1/commands",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(req_cmd, context=ctx, timeout=5)
                self.assertEqual(cm.exception.code, 404)

                # clock-report requires valid report key
                bad_rep = urllib.request.Request(
                    f"https://127.0.0.1:{port}/cam/api/clock-report",
                    data=b'{"state":"streaming"}',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(bad_rep, context=ctx, timeout=5)
                self.assertEqual(cm.exception.code, 401)

                good_rep = urllib.request.Request(
                    f"https://127.0.0.1:{port}/cam/api/clock-report",
                    data=b'{"state":"streaming","clock_synced":true,"utc_verified":true,"clock_mode":"utc_sntp","clock_offset_ms":1.5,"clock_uncertainty_ms":4.2,"timestamp_basis":"browser_post_encode","last_frame_id":9}',
                    headers={"Content-Type": "application/json", "X-Report-Key": rk},
                    method="POST",
                )
                with urllib.request.urlopen(good_rep, context=ctx, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                self.assertEqual(store.get("r1", "overhead")["last_frame_id"], 9)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_qr_render(self) -> None:
        data_url = render_qr_svg_data_url("https://127.0.0.1:8443/cam/#url=wss%3A%2F%2Fx&token=abc")
        self.assertIsNotNone(data_url)
        assert data_url is not None
        self.assertTrue(data_url.startswith("data:image/svg+xml;base64,"))


class LiveKitSubscriberTests(unittest.TestCase):
    def test_extract_frame_metadata_strict(self) -> None:
        self.assertEqual(extract_frame_metadata(None), (None, None))
        self.assertEqual(extract_frame_metadata(SimpleNamespace(user_timestamp=0, frame_id=0)), (None, None))
        self.assertEqual(
            extract_frame_metadata(SimpleNamespace(user_timestamp=1797745913693279, frame_id=77)),
            (1797745913693279000, 77),
        )

    @unittest.skipUnless(LIVEKIT_SUBSCRIBER_AVAILABLE, "livekit/cv2/numpy required")
    def test_jpeg_rotation_matches_livekit_camera_frames(self) -> None:
        import cv2
        import numpy as np
        from livekit import rtc

        # Left half dark (Y=32), right half bright (Y=220), 32x16 I420.
        w, h = 32, 16
        y = np.empty((h, w), dtype=np.uint8)
        y[:, :16] = 32
        y[:, 16:] = 220
        u = np.full((h // 2, w // 2), 128, dtype=np.uint8)
        v = np.full((h // 2, w // 2), 128, dtype=np.uint8)
        raw = y.tobytes() + u.tobytes() + v.tobytes()
        vf = rtc.VideoFrame(w, h, rtc.VideoBufferType.I420, raw)
        for rot, dims, dark, bright in [
            (ROT_0, (32, 16), (4, 8), (28, 8)),
            (ROT_90, (16, 32), (8, 4), (8, 28)),
            (ROT_180, (32, 16), (28, 8), (4, 8)),
            (ROT_270, (16, 32), (8, 28), (8, 4)),
        ]:
            jpeg, out_w, out_h = encode_video_frame_jpeg(vf, rot)
            self.assertEqual((out_w, out_h), dims)
            img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
            self.assertEqual((img.shape[1], img.shape[0]), dims)
            self.assertLess(int(img[dark[1], dark[0]]), 50, f"rot={rot}")
            self.assertGreater(int(img[bright[1], bright[0]]), 200, f"rot={rot}")

    def test_match_15fps_worst_case_phase_and_asymmetric_latency_under_50ms(self) -> None:
        # Three 15 fps (66.67 ms) streams with worst-case 0 / 22.2 / 44.4 ms phase
        # offsets and very different network latencies (50 / 220 / 90 ms).
        base = 1_700_000_000_000.0
        now_ms = base + 1000.0
        period = 1000.0 / 15.0
        specs = [("overhead", 0.0, 50.0), ("wormeye", 22.2, 220.0), ("wrist", 44.4, 90.0)]
        buffers = {}
        for name, phase, lat in specs:
            q = []
            for k in range(20):
                cap = base + phase + k * period
                rx = cap + lat
                if rx <= now_ms:
                    q.append(_bf(name, rx, cap, frame_id=k + 1))
            buffers[name] = q
        res = match_buffered_frames(
            buffers,
            ["overhead", "wormeye", "wrist"],
            now_mono_ns=int(now_ms * 1e6),
            now_wall_ns=int(now_ms * 1e6),
            # Even with Option B delays supplied, source timestamps MUST win!
            local_delays_ns={"overhead": 0, "wormeye": 170_000_000, "wrist": 40_000_000},
            allow_local_fallback=True,
        )
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.mode, "source_timestamp")
        self.assertTrue(res.source_verified)
        assert res.span_ns is not None
        self.assertLessEqual(res.span_ns, 45_000_000)
        self.assertTrue(res.within_target)

    def test_match_never_fabricates_timestamp_on_untimed_stream(self) -> None:
        base = 1_700_000_000_000.0
        now_ms = base + 500.0
        buffers = {
            "overhead": [_bf("overhead", base + 450, None)],
            "wormeye": [_bf("wormeye", base + 460, None)],
            "wrist": [_bf("wrist", base + 455, base + 390)],
        }
        strict = match_buffered_frames(
            buffers, ["overhead", "wormeye", "wrist"],
            now_mono_ns=int(now_ms * 1e6), now_wall_ns=int(now_ms * 1e6),
            allow_local_fallback=False,
        )
        self.assertFalse(strict.ok)
        self.assertFalse(strict.source_verified)
        self.assertEqual(strict.untimed, ("overhead", "wormeye"))

        fb = match_buffered_frames(
            buffers, ["overhead", "wormeye", "wrist"],
            now_mono_ns=int(now_ms * 1e6), now_wall_ns=int(now_ms * 1e6),
            allow_local_fallback=True,
            local_delays_ns={"overhead": 0, "wormeye": 10_000_000, "wrist": 5_000_000},
        )
        self.assertTrue(fb.ok)
        self.assertEqual(fb.mode, "calibrated_local")
        self.assertFalse(fb.source_verified)
        self.assertEqual(fb.span_ns, 0)
        self.assertIsNone(fb.frames["overhead"].captured_at_unix_ns)
        self.assertIsNone(fb.frames["wormeye"].captured_at_unix_ns)

    def test_track_state_counts_drops_duplicates_and_wrap(self) -> None:
        st = _CameraTrackState("overhead", "TR_1", "__primary__", "video/VP8", [0, 1])
        st.push(_bf("overhead", 100, 50, frame_id=1))
        st.push(_bf("overhead", 166, 116, frame_id=1))  # dup
        st.push(_bf("overhead", 232, 182, frame_id=4))  # dropped 2, 3
        st.push(_bf("overhead", 298, 170, frame_id=5))  # out of order ts
        self.assertEqual(st.duplicate_frame_ids, 1)
        self.assertEqual(st.dropped_frame_ids, 2)
        self.assertEqual(st.out_of_order_timestamps, 1)
        st.last_frame_id = 0xFFFFFFFF
        st.push(_bf("overhead", 364, 240, frame_id=1))  # clean wrap
        self.assertEqual(st.dropped_frame_ids, 2)

    def test_track_state_fps_does_not_spike_on_post_stall_burst(self) -> None:
        st = _CameraTrackState("overhead", "TR_1", "__primary__", "video/VP8", [])
        st.push(_bf("overhead", 0, None))
        # Simulate a 5-second stall followed by 2 frames arriving 1 ms apart.
        st.push(_bf("overhead", 5000, None))
        st.push(_bf("overhead", 5001, None))
        fps = st.fps(int(5002 * 1_000_000))
        self.assertLess(fps, 2.0)

    @unittest.skipUnless(_HAS_SORTING_VIEWS, 'Autonomy module not installed')
    def test_provenance_honesty_and_survey_safety(self) -> None:
        now = time.time_ns()
        stamps = dict(overhead=now - 50_000_000, wormeye=now - 70_000_000, wrist=now - 60_000_000)
        self.assertEqual(provenance_issue(stamps, {}), "")
        self.assertIn("Unsynchronized", provenance_issue(stamps, {"overhead": {"clock_synced": False}}))
        self.assertIn("UTC", provenance_issue(stamps, {"overhead": {"clock_synced": True, "utc_verified": False}}))
        self.assertIn("canvas", provenance_issue(stamps, {"wormeye": {"timestamp_kind": "browser_canvas_encode"}}))
        self.assertIn("100 ms", provenance_issue(stamps, {"overhead": {"clock_uncertainty_ms": 120.0}}))
        wide = dict(overhead=now - 10_000_000, wormeye=now - 210_000_000, wrist=now - 100_000_000)
        self.assertIn(
            "250 ms",
            provenance_issue(wide, {"overhead": {"clock_uncertainty_ms": 30.0}, "wormeye": {"clock_uncertainty_ms": 30.0}}),
        )
        # Good UTC-synced provenance passes while native wrist has clock_synced=None.
        good_prov = {
            "overhead": {"clock_synced": True, "utc_verified": True, "clock_uncertainty_ms": 8.0, "timestamp_kind": "browser_post_encode", "frame_id": 10},
            "wormeye": {"clock_synced": True, "utc_verified": True, "clock_uncertainty_ms": 9.0, "timestamp_kind": "browser_capture_time", "frame_id": 22},
            "wrist": {"clock_synced": None, "utc_verified": None, "timestamp_kind": "publisher_reported"},
        }
        self.assertEqual(provenance_issue(stamps, good_prov), "")

        fake_sdk = SimpleNamespace(
            get_synced_camera_survey=lambda *a, **kw: {
                "frames": {
                    r: (b"\xff\xd8" + r.encode() + b"\xff\xd9", dict(good_prov[r], captured_at_unix_ns=str(stamps[r])))
                    for r in ("overhead", "wormeye", "wrist")
                },
                "mode": "source_timestamp",
                "span_ns": 20_000_000,
            }
        )
        s = survey(fake_sdk, STATION_ROBOT, threading.Event(), inspection=False)
        self.assertEqual(s.issue, "")
        self.assertEqual(s.sync_mode, "livekit_source_timestamp")
        self.assertEqual(s.metadata(1)["overhead"]["frame_id"], 10)
        self.assertEqual(s.metadata(1)["wormeye"]["timestamp_kind"], "browser_capture_time")

        # Unsynced publisher rejected for motion, allowed for inspection.
        bad_prov = dict(good_prov, overhead=dict(good_prov["overhead"], clock_synced=False))
        fake_sdk.get_synced_camera_survey = lambda *a, **kw: {
            "frames": {
                r: (b"\xff\xd8" + r.encode() + b"\xff\xd9", dict(bad_prov[r], captured_at_unix_ns=str(stamps[r])))
                for r in ("overhead", "wormeye", "wrist")
            },
            "mode": "source_timestamp",
        }
        with self.assertRaisesRegex(ValueError, "Unsynchronized"):
            survey(fake_sdk, STATION_ROBOT, threading.Event(), inspection=False)
        s_insp = survey(fake_sdk, STATION_ROBOT, threading.Event(), inspection=True)
        self.assertIn("Unsynchronized", s_insp.issue)

    def test_build_frame_provenance_never_claims_verified_exposure(self) -> None:
        bf = _bf("overhead", 1000, 950, frame_id=5)
        prov = build_frame_provenance(bf, None, now_mono_ns=1_000_000_000, now_utc_ns=1_000_000_000)
        self.assertFalse(prov["verified_exposure"])
        self.assertEqual(prov["timestamp_source"], "livekit_frame_metadata")
        self.assertEqual(prov["timestamp_kind"], "publisher_reported")
        self.assertEqual(prov["frame_id"], 5)


class StudioCameraRoutesTests(unittest.TestCase):
    def test_invite_rewrite_and_camera_headers(self) -> None:
        cfg = RuaConfig(api_url="http://127.0.0.1:8792", default_robot="r1", rua_bin=None, native_sdk_installed=False)
        sdk = RuaSdkClient(cfg)
        clock = UtcClockService(auto_start=False)
        store = PublisherReportStore()
        host = PublisherHost(
            clock=clock,
            report_store=store,
            external_url="https://cam.example.test/cam/",
            https_enabled=False,
        )
        server = RuaWebServer(("127.0.0.1", 0), sdk, clock=clock, report_store=store, publisher_host=host)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        tok = _fake_jwt("overhead", exp=int(time.time()) + 3600)
        try:
            with patch.object(
                sdk,
                "create_camera_invite",
                return_value={
                    "camera_name": "overhead",
                    "server_url": "wss://example.livekit.cloud",
                    "token": tok,
                    "url": f"https://hebbian-robotics.github.io/livekit-cameras/#url=wss%3A%2F%2Fexample.livekit.cloud&token={tok}",
                },
            ):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/robots/r1/media/camera-invites",
                    data=json.dumps({"label": "overhead"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get_all("Cache-Control"), ["no-store, private"])
                    self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
                    body = json.loads(r.read().decode())
                    self.assertTrue(body["url"].startswith("https://cam.example.test/cam/#"))
                    self.assertTrue(body["local_url"].startswith(f"http://127.0.0.1:{port}/cam/#"))
                    self.assertTrue(body["qr_code_image"].startswith("data:image/svg+xml;base64,"))

            # Untimed JPEG omits X-Captured-At-Unix-Ns; timed LiveKit JPEG includes X-Frame-Id.
            with patch.object(sdk, "get_camera_jpeg", return_value=(b"\xff\xd8\xff\xd9", None)):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/robots/r1/cameras/wormeye", timeout=5) as r:
                    self.assertIsNone(r.headers.get("X-Captured-At-Unix-Ns"))
                    self.assertEqual(r.headers.get("X-Timestamp-Source"), "none")
                    self.assertEqual(r.headers.get("X-Verified-Exposure"), "false")

            sdk.livekit_subscriber = SimpleNamespace(
                available=True,
                get_latest_frame=lambda rid, name: (
                    b"\xff\xd8\xff\xd9",
                    {
                        "transport": "livekit_subscriber",
                        "captured_at_unix_ns": "1797745500123000000",
                        "frame_id": 123,
                        "timestamp_source": "livekit_frame_metadata",
                        "timestamp_kind": "browser_post_encode",
                        "verified_exposure": False,
                        "clock_synced": True,
                        "utc_verified": True,
                        "clock_offset_ms": 2.1,
                        "clock_uncertainty_ms": 6.5,
                    },
                ),
                ensure_robot=lambda rid: None,
                snapshot=lambda rid, cams: {"available": True, "cameras": {}, "rooms": {}, "pairwise_source_skew": {}},
                close=lambda: None,
            )
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/robots/r1/cameras/overhead", timeout=5) as r:
                self.assertEqual(r.headers.get("X-Captured-At-Unix-Ns"), "1797745500123000000")
                self.assertEqual(r.headers.get("X-Frame-Id"), "123")
                self.assertEqual(r.headers.get("X-Timestamp-Source"), "livekit_frame_metadata")
                self.assertEqual(r.headers.get("X-Timestamp-Kind"), "browser_post_encode")
                self.assertEqual(r.headers.get("X-Captured-Sgt"), "13:45:00.123 SGT")
                self.assertEqual(r.headers.get("X-Verified-Exposure"), "false")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/robots/r1/cameras/sync-status", timeout=5) as r:
                self.assertEqual(r.status, 200)
                data = json.loads(r.read().decode())
                self.assertIn("clock", data)
                self.assertIn("subscriber", data)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/cam/api/time", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("t1_us", json.loads(r.read().decode()))
        finally:
            server.shutdown()
            sdk.close()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
