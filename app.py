#!/usr/bin/env python3
"""Local web server for RUA Studio: all cameras, motor sliders, Main Frame telemetry & control."""

from __future__ import annotations

import argparse
import base64
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import queue
import re
import signal
import sys
import threading
import time
from typing import Any, Dict, Optional, Tuple
import urllib.parse
import webbrowser

from camera_publisher import (
    PublisherHost,
    PublisherReportStore,
    handle_cam_get,
    handle_cam_post,
)
from clock_sync import UtcClockService, format_sgt_ns
from livekit_subscriber import LIVEKIT_SUBSCRIBER_AVAILABLE, LiveKitSubscriberManager
from contextlib import nullcontext

try:
    from planner import Planner  # type: ignore[import-not-found]
    from sorting.views import CAMERAS as RIG_CAMERAS  # type: ignore[import-not-found]
    from studio_policy import load_station, manual_control  # type: ignore[import-not-found]
    AUTONOMY_MODULE_AVAILABLE = True
except ImportError:
    AUTONOMY_MODULE_AVAILABLE = False
    RIG_CAMERAS = {"overhead": "overhead", "wormeye": "wormeye", "wrist": "host2_arm23_wrist"}

    class Planner:  # type: ignore[no-redef]
        def __init__(self, sdk, *, policy=None):
            self.sdk = sdk
            self.policy = policy
            self.worker = None

        def snapshot(self):
            return {
                "id": None,
                "active": False,
                "phase": "Locked",
                "execute": False,
                "goal": "",
                "summary": "Autonomy Module (sorting & planner) is encrypted in autonomy-module.tar.gz.enc.",
                "model": "gpt-6.3-astra",
                "missing": ["Decrypt autonomy-module.tar.gz.enc to enable tabletop sorting."],
                "policy_installed": False,
                "station": None,
                "camera_rig": {"robot": "3a5b6731-c72f-4524-bbf5-ad978ca9bc4e", "cameras": RIG_CAMERAS},
                "sorted": [],
                "actions": 0,
                "events": [],
            }

        def start(self, _body):
            raise RuaApiError(503, "Decrypt autonomy-module.tar.gz.enc to enable the planner.")

        def stop(self, _run_id=None):
            return self.snapshot()

        def supervise(self, _run_id=None, _supervisor=None):
            return self.snapshot()

        def frame(self, _path):
            raise RuaApiError(404, "Planner frame not found.")

        def interrupt(self):
            return None

    def load_station(_sdk, _path, _host):
        raise ImportError("Decrypt autonomy-module.tar.gz.enc to load a sorting station.")

    def manual_control(_planner, _robot_id, _route, _body):
        return nullcontext()
from rua_sdk_bridge import RuaApiError, RuaConfig, RuaSdkClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("rua_web")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _compute_app_version() -> str:
    h = hashlib.sha256()
    for folder in (STATIC_DIR, STATIC_DIR / "cam"):
        if folder.is_dir():
            for p in sorted(folder.iterdir()):
                if p.is_file():
                    h.update(str(p.relative_to(STATIC_DIR)).encode("utf-8"))
                    h.update(p.read_bytes())
    return h.hexdigest()[:12]


APP_VERSION = _compute_app_version()


class RuaWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        sdk: RuaSdkClient,
        *,
        policy=None,
        clock: Optional[UtcClockService] = None,
        report_store: Optional[PublisherReportStore] = None,
        publisher_host: Optional[PublisherHost] = None,
    ) -> None:
        self.sdk = sdk
        self.clock = clock or UtcClockService(auto_start=False)
        self.report_store = report_store or PublisherReportStore()
        if getattr(self.sdk, "publisher_reports", None) is None:
            self.sdk.publisher_reports = self.report_store
        self.planner = Planner(sdk, policy=policy)
        super().__init__(server_address, RuaRequestHandler)
        bound_host, bound_port = self.server_address[0], int(self.server_address[1])
        self.publisher_host = publisher_host or PublisherHost(
            clock=self.clock,
            report_store=self.report_store,
            studio_host=str(bound_host),
            studio_port=bound_port,
            https_enabled=False,
        )
        self.publisher_host.studio_port = bound_port

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class RuaRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep console focused on lifecycle and errors, and never log camera/media/invite routes.
        if args and isinstance(args[0], str):
            line = args[0]
            if any(seg in line for seg in ("/cameras/", "/cam/api/", "/media/camera-invites", "/media/access-token")):
                return
        log.debug("HTTP %s - %s", self.address_string(), format % args)

    @property
    def sdk(self) -> RuaSdkClient:
        return self.server.sdk  # type: ignore[attr-defined]

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        has_cc = bool(extra_headers and any(k.lower() == "cache-control" for k in extra_headers))
        if not has_cc:
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise RuaApiError(413, "Request payload too large.")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuaApiError(400, f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise RuaApiError(400, "JSON body must be an object.")
        return parsed

    def _serve_static(self, rel_path: str) -> None:
        clean = urllib.parse.unquote(rel_path).lstrip("/") or "index.html"
        target = (STATIC_DIR / clean).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send_json(403, {"error": "Forbidden"})
            return
        if not target.is_file():
            self._send_json(404, {"error": f"Asset not found: {clean}"})
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if clean.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif clean.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif clean.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        body = target.read_bytes()
        self._send_bytes(
            200,
            ctype or "application/octet-stream",
            body,
            extra_headers={"Cache-Control": "no-cache"},
        )

    def do_GET(self) -> None:  # noqa: N802
        t1_mono = time.monotonic_ns()
        t1_wall = time.time_ns()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path == "/cam" or path.startswith("/cam/"):
                srv: RuaWebServer = self.server  # type: ignore[assignment]
                ca_path = srv.publisher_host.tls.ca_cert_path if srv.publisher_host.tls else None
                handle_cam_get(
                    self,
                    path,
                    clock=srv.clock,
                    ca_cert_path=ca_path,
                    t1_wall_ns=t1_wall,
                    t1_mono_ns=t1_mono,
                )
                return
            if path == "/api/planner" or path.startswith("/api/planner/"):
                self._require_local_planner()
                if path == "/api/planner":
                    return self._send_json(200, self.server.planner.snapshot())
                return self._send_bytes(200, "image/jpeg", self.server.planner.frame(path),
                                        {"Cross-Origin-Resource-Policy": "same-origin"})
            if path in ("/", "/index.html", "/planner", "/planner/"):
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return

            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "app_version": APP_VERSION,
                        "sdk": self.sdk.auth.status_summary(),
                        "monitored_robots": [
                            self.sdk.health.get_health_snapshot(rid)
                            for rid in list(self.sdk.health._monitored_robots)
                        ],
                    },
                )
                return

            if path == "/api/publisher/status":
                srv = self.server  # type: ignore[assignment]
                sub = getattr(self.sdk, "livekit_subscriber", None)
                self._send_json(
                    200,
                    {
                        "publisher": srv.publisher_host.status(),
                        "clock": srv.clock.snapshot(),
                        "reports": srv.report_store.snapshot(),
                        "livekit_subscriber": {
                            "installed": LIVEKIT_SUBSCRIBER_AVAILABLE,
                            "available": bool(sub and getattr(sub, "available", False)),
                            "unavailable_reason": getattr(sub, "unavailable_reason", "Not started"),
                        },
                    },
                )
                return

            if path == "/api/robots":
                robots = self.sdk.list_robots()
                default_id = self.sdk.resolve_default_robot_id()
                self._send_json(200, {"robots": robots, "default_robot_id": default_id})
                return

            if path.startswith("/api/robots/"):
                self._handle_robot_get(path, query)
                return

            self._send_json(404, {"error": f"Unknown route: {path}"})
        except RuaApiError as exc:
            self._send_json(exc.status, {"error": exc.message, "detail": exc.body})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log.exception("Unhandled GET error on %s", path)
            self._send_json(500, {"error": str(exc)})

    def _require_local_planner(self) -> None:
        host = self.headers.get("Host", "")
        if (self.client_address[0] != "127.0.0.1" or host.split(":")[0] not in ("localhost", "127.0.0.1")
                or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")):
            raise RuaApiError(403, "Use the local Studio planner.")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/cam/api/clock-report":
                srv: RuaWebServer = self.server  # type: ignore[assignment]
                handle_cam_post(self, path, report_store=srv.report_store)
                return
            if path in ("/api/planner/start", "/api/planner/stop", "/api/planner/supervise"):
                self._require_local_planner()
                if (self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                        or self.headers.get_content_type() != "application/json"):
                    raise RuaApiError(403, "Use the local Studio planner.")
                body = self._read_json_body()
                planner = self.server.planner
                if path.endswith("/supervise"):
                    result = planner.supervise(body.get("id"), body.get("supervisor"))
                elif path.endswith("/start"):
                    result = planner.start(body)
                else:
                    result = planner.stop(body.get("id"))
                return self._send_json(200, result)
            if path.startswith("/api/robots/"):
                body = self._read_json_body()
                robot_id, route = self._split_robot_path(path)
                with manual_control(self.server.planner, robot_id, route, body):
                    self._handle_robot_post(path, body)
                return
            self._send_json(404, {"error": f"Unknown route: {path}"})
        except RuaApiError as exc:
            self._send_json(exc.status, {"error": exc.message, "detail": exc.body})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log.exception("Unhandled POST error on %s", path)
            self._send_json(500, {"error": str(exc)})

    def _split_robot_path(self, path: str) -> Tuple[str, list]:
        parts = [urllib.parse.unquote(p) for p in path[len("/api/robots/"):].split("/") if p != ""]
        if not parts:
            raise RuaApiError(400, "Missing robot ID.")
        return parts[0], parts[1:]

    def _handle_robot_get(self, path: str, query: Optional[Dict[str, list]] = None) -> None:
        query = query or {}
        robot_id, rest = self._split_robot_path(path)

        if rest == ["bootstrap"]:
            sub = getattr(self.sdk, "livekit_subscriber", None)
            if sub is not None and getattr(sub, "available", False):
                sub.ensure_robot(robot_id)
            boot = self.sdk.get_bootstrap(robot_id)
            boot["app_version"] = APP_VERSION
            boot["auto_recovery"] = self.sdk.health.watchdog_autofix
            boot["publisher"] = self.server.publisher_host.status()  # type: ignore[attr-defined]
            self._send_json(200, boot)
            return

        if rest == ["state"]:
            state = self.sdk.request_json(f"/v1/robots/{urllib.parse.quote(robot_id)}/state")
            self._send_json(200, state)
            return

        if rest == ["stream"]:
            self._stream_robot_sse(robot_id)
            return

        if rest == ["cameras"]:
            self._send_json(200, self.sdk.list_cameras(robot_id))
            return

        if rest == ["cameras", "sync-status"]:
            srv: RuaWebServer = self.server  # type: ignore[assignment]
            sub = getattr(self.sdk, "livekit_subscriber", None)
            if sub is not None and getattr(sub, "available", False):
                sub.ensure_robot(robot_id)
                sub_snap = sub.snapshot(robot_id, tuple(RIG_CAMERAS.values()))
            else:
                sub_snap = {
                    "available": False,
                    "unavailable_reason": getattr(sub, "unavailable_reason", "Not started"),
                    "robot_id": robot_id,
                    "cameras": {},
                    "rooms": {},
                    "source_match": None,
                    "preview_match": None,
                    "pairwise_source_skew": {},
                }
            self._send_json(
                200,
                {
                    "clock": srv.clock.snapshot(),
                    "publisher": srv.publisher_host.status(),
                    "reports": srv.report_store.snapshot(robot_id),
                    "subscriber": sub_snap,
                },
            )
            return

        if rest == ["cameras", "sync-snapshot"]:
            sub = getattr(self.sdk, "livekit_subscriber", None)
            if sub is None or not getattr(sub, "available", False):
                raise RuaApiError(503, "Backend LiveKit subscriber is unavailable.")
            allow_local = (query.get("allow_local") or ["0"])[0] in ("1", "true", "yes")
            include_images = (query.get("include_images") or ["0"])[0] in ("1", "true", "yes")
            cams_param = (query.get("cameras") or [""])[0].strip()
            names = [c.strip() for c in cams_param.split(",") if c.strip()] if cams_param else list(RIG_CAMERAS.values())
            if not (1 <= len(names) <= 8) or any(not re.fullmatch(r"[a-z0-9_]{1,40}", c) for c in names):
                raise RuaApiError(400, "Invalid cameras parameter.")
            match, prov = sub.match_cameras(robot_id, names, allow_local_fallback=allow_local)
            frames_out: Dict[str, Any] = {}
            for cname, bf in match.frames.items():
                item = dict(prov.get(cname) or {})
                if include_images:
                    jpeg = bf.to_jpeg()
                    item["jpeg_bytes"] = len(jpeg)
                    item["jpeg_base64"] = base64.b64encode(jpeg).decode("ascii")
                frames_out[cname] = item
            self._send_json(
                200,
                {
                    "ok": match.ok,
                    "mode": match.mode,
                    "source_verified": match.source_verified,
                    "span_ms": round(match.span_ns / 1e6, 2) if match.span_ns is not None else None,
                    "within_50ms": match.within_target,
                    "reason": match.reason or None,
                    "missing": list(match.missing),
                    "untimed": list(match.untimed),
                    "frames": frames_out,
                },
            )
            return

        if len(rest) == 2 and rest[0] == "cameras":
            source = (query.get("source") or ["auto"])[0]
            get_frame = getattr(self.sdk, "get_camera_frame", None)
            if callable(get_frame) and (source != "auto" or getattr(self.sdk, "livekit_subscriber", None) is not None):
                jpeg, meta = get_frame(robot_id, rest[1], source=source)
            else:
                jpeg, captured_ns = self.sdk.get_camera_jpeg(robot_id, rest[1])
                meta = {
                    "captured_at_unix_ns": captured_ns,
                    "transport": "rua_http",
                    "timestamp_source": "rua_jpeg_header" if captured_ns else "none",
                    "timestamp_kind": "publisher_reported" if captured_ns else "none",
                    "verified_exposure": False,
                }
            extra: Dict[str, str] = {
                "X-Frame-Transport": str(meta.get("transport") or "rua_http"),
                "X-Timestamp-Source": str(meta.get("timestamp_source") or "none"),
                "X-Timestamp-Kind": str(meta.get("timestamp_kind") or "none"),
                "X-Verified-Exposure": "false",
            }
            cap_ns = meta.get("captured_at_unix_ns")
            if cap_ns:
                extra["X-Captured-At-Unix-Ns"] = str(cap_ns)
                sgt = meta.get("captured_sgt") or (
                    format_sgt_ns(int(cap_ns)) if str(cap_ns).isdigit() else None
                )
                if sgt:
                    extra["X-Captured-Sgt"] = sgt
            if meta.get("frame_id") is not None:
                extra["X-Frame-Id"] = str(meta["frame_id"])
            if meta.get("clock_synced") is not None:
                extra["X-Clock-Synced"] = "true" if meta["clock_synced"] else "false"
            if meta.get("utc_verified") is not None:
                extra["X-Utc-Verified"] = "true" if meta["utc_verified"] else "false"
            if meta.get("clock_offset_ms") is not None:
                extra["X-Clock-Offset-Ms"] = str(meta["clock_offset_ms"])
            if meta.get("clock_uncertainty_ms") is not None:
                extra["X-Clock-Uncertainty-Ms"] = str(meta["clock_uncertainty_ms"])
            self._send_bytes(200, "image/jpeg", jpeg, extra_headers=extra)
            return

        if len(rest) == 3 and rest[0] == "cameras" and rest[2] == "mjpeg":
            self._stream_camera_mjpeg(robot_id, rest[1])
            return

        if rest == ["media", "access-token"]:
            self._send_json(200, self.sdk.get_media_access(robot_id))
            return

        if rest == ["sessions", "history"]:
            self._send_json(200, self.sdk.search_sessions(robot_id))
            return

        if len(rest) >= 3 and rest[0] == "model":
            arm = rest[1]
            asset_path = "/".join(rest[2:])
            raw, ctype = self.sdk.get_model_asset(robot_id, arm, asset_path)
            self._send_bytes(
                200,
                ctype,
                raw,
                extra_headers={"Cache-Control": "public, max-age=300"},
            )
            return

        if len(rest) == 2 and rest[0] == "jobs":
            self._send_json(200, self.sdk.inspect_job(robot_id, rest[1]))
            return

        if rest == ["health"]:
            self._send_json(200, self.sdk.health.get_health_snapshot(robot_id))
            return

        self._send_json(404, {"error": f"Unknown GET robot route: /{'/'.join(rest)}"})

    def _handle_robot_post(self, path: str, body: Dict[str, Any]) -> None:
        robot_id, rest = self._split_robot_path(path)

        if rest == ["session", "connect"]:
            res = self.sdk.connect_session(
                robot_id,
                client_name=body.get("client"),
                record=bool(body.get("record", True)),
            )
            self._send_json(200, res)
            return

        if rest == ["session", "disconnect"]:
            res = self.sdk.disconnect_session(robot_id)
            self._send_json(200, {"session": res})
            return

        if rest == ["session", "end"]:
            res = self.sdk.end_session_everyone(robot_id)
            self._send_json(200, {"session": res})
            return

        if rest == ["commands"]:
            arm = body.get("arm")
            command = body.get("command")
            if not isinstance(arm, str) or not isinstance(command, dict):
                raise RuaApiError(400, "Both 'arm' and 'command' object are required.")
            res = self.sdk.send_control_command(
                robot_id,
                arm=arm,
                command=command,
                expected_revision=body.get("expected_revision"),
            )
            self._send_json(200, res)
            return

        if rest == ["jobs", "compile"]:
            steps = body.get("steps")
            if not isinstance(steps, list) or not steps:
                raise RuaApiError(400, "'steps' must be a non-empty list.")
            self._send_json(200, self.sdk.compile_job(robot_id, steps))
            return

        if rest == ["jobs", "run"]:
            steps = body.get("steps")
            if not isinstance(steps, list) or not steps:
                raise RuaApiError(400, "'steps' must be a non-empty list.")
            res = self.sdk.submit_job(
                robot_id,
                steps=steps,
                purpose=str(body.get("purpose") or "Web console control"),
                expected_revisions=body.get("expected_revisions"),
                demonstration_label=body.get("demonstration_label"),
                capture_cameras=body.get("capture_cameras"),
                await_first_admission=bool(body.get("await_first_admission", True)),
            )
            self._send_json(200, res)
            return

        if len(rest) == 3 and rest[0] == "jobs" and rest[2] == "cancel":
            self._send_json(200, self.sdk.cancel_job(robot_id, rest[1]))
            return

        if rest == ["interactive", "start"]:
            arm = body.get("arm")
            if not isinstance(arm, str):
                raise RuaApiError(400, "'arm' is required.")
            res = self.sdk.start_interactive_job(
                robot_id,
                arm=arm,
                max_joint_speed=body.get("max_joint_speed"),
                expected_revision=body.get("expected_revision"),
            )
            self._send_json(200, res)
            return

        if len(rest) == 3 and rest[0] == "interactive" and rest[2] == "input":
            res = self.sdk.send_interactive_input(robot_id, rest[1], body)
            self._send_json(200, {"run_id": res})
            return

        if rest == ["pose_previews"]:
            arm = body.get("arm")
            poses = body.get("poses")
            if not isinstance(arm, str) or not isinstance(poses, list) or not poses:
                raise RuaApiError(400, "'arm' and non-empty 'poses' are required.")
            self._send_json(200, self.sdk.preview_poses(robot_id, arm=arm, poses=poses))
            return

        if rest == ["media", "camera-invites"]:
            label = str(body.get("label") or "").strip()
            if not re.fullmatch(r"[a-z0-9_]{1,40}", label) or label.startswith("sim_"):
                raise RuaApiError(400, "Use 1–40 lowercase letters, digits, or underscores (sim_ prefix reserved).")
            raw_invite = self.sdk.create_camera_invite(robot_id, label)
            srv: RuaWebServer = self.server  # type: ignore[assignment]
            try:
                invite = srv.publisher_host.rewrite_invite(robot_id, raw_invite)
            except ValueError as exc:
                raise RuaApiError(502, str(exc)) from exc
            payload = json.dumps(invite).encode("utf-8")
            self._send_bytes(
                200,
                "application/json; charset=utf-8",
                payload,
                extra_headers={
                    "Cache-Control": "no-store, private",
                    "Pragma": "no-cache",
                    "Referrer-Policy": "no-referrer",
                },
            )
            return

        if (not self.sdk.health.watchdog_autofix and (rest == ["health", "autofix"]
                or (rest == ["health", "check"] and body.get("auto_fix")))):
            raise RuaApiError(409, "Automatic recovery is off. Inspect hardware and use manual controls.")

        if rest == ["health", "check"]:
            snap = self.sdk.health.run_check(
                robot_id,
                auto_fix=bool(body.get("auto_fix", False)),
                probe_camera=bool(body.get("probe_camera", True)),
                trigger="manual",
            )
            self._send_json(200, snap)
            return

        if rest == ["health", "autofix"]:
            snap = self.sdk.health.run_check(
                robot_id,
                auto_fix=True,
                probe_camera=True,
                trigger="manual_autofix",
            )
            self._send_json(200, snap)
            return

        if rest == ["health", "config"]:
            cfg = self.sdk.health.update_config(robot_id, body)
            snap = self.sdk.health.get_health_snapshot(robot_id)
            self.sdk.get_relay(robot_id)._broadcast({"type": "health", "health": snap})
            self._send_json(200, {"config": cfg, "health": snap})
            return

        if rest == ["health", "note"]:
            msg = str(body.get("message") or "").strip()
            if not msg:
                raise RuaApiError(400, "'message' is required.")
            kind = str(body.get("kind") or "info").strip().lower()
            if kind not in ("ok", "fix", "warn", "error", "info"):
                kind = "info"
            subsystem = body.get("subsystem")
            entry = self.sdk.health.record_event(
                robot_id,
                kind,
                msg,
                subsystem=str(subsystem) if subsystem else None,
                is_fix=bool(body.get("is_fix", False)),
            )
            snap = self.sdk.health.get_health_snapshot(robot_id)
            self.sdk.get_relay(robot_id)._broadcast({"type": "health", "health": snap})
            self._send_json(200, {"entry": entry, "health": snap})
            return

        if rest == ["health", "escalate"]:
            reason = str(body.get("reason") or "").strip() or None
            trigger = str(body.get("trigger") or "manual").strip() or "manual"
            force = bool(body.get("force", True))
            res = self.sdk.health.escalate_to_agent(
                robot_id,
                reason=reason,
                trigger=trigger,
                force=force,
            )
            if res.get("error") and not res.get("escalated"):
                raise RuaApiError(503, str(res["error"]), body=res)
            self._send_json(200, res)
            return

        self._send_json(404, {"error": f"Unknown POST robot route: /{'/'.join(rest)}"})

    def _stream_robot_sse(self, robot_id: str) -> None:
        self.close_connection = True
        relay = self.sdk.get_relay(robot_id)
        self.sdk.health.ensure_monitored(robot_id)
        sub = relay.subscribe()

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        try:
            snap = relay.snapshot_status()
            held = self.sdk.get_held_session_info(robot_id)
            init_payload = {
                "type": "snapshot",
                "app_version": APP_VERSION,
                "connected": snap["connected"],
                "error": snap["error"],
                "state": snap["latest_state"],
                "job_run": snap["latest_job_run"],
                "live_run": snap["latest_live_run"],
                "held_connection": held,
                "health": self.sdk.health.get_health_snapshot(robot_id),
                "ts": time.time(),
            }
            self.wfile.write(f"data: {json.dumps(init_payload)}\n\n".encode("utf-8"))
            self.wfile.flush()

            while True:
                try:
                    event = sub.get(timeout=8.0)
                    if event is None:
                        break
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            relay.unsubscribe(sub)

    def _stream_camera_mjpeg(self, robot_id: str, camera_name: str) -> None:
        self.close_connection = True
        boundary = "ruaframe"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            while True:
                t0 = time.time()
                try:
                    jpeg, _ = self.sdk.get_camera_jpeg(robot_id, camera_name)
                    header = (
                        f"--{boundary}\r\n"
                        f"Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(jpeg)}\r\n\r\n"
                    ).encode("ascii")
                    self.wfile.write(header + jpeg + b"\r\n")
                    self.wfile.flush()
                except RuaApiError:
                    time.sleep(0.5)
                    continue
                elapsed = time.time() - t0
                if elapsed < 0.08:
                    time.sleep(0.08 - elapsed)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run RUA Studio web server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8795, help="Bind port (default: 8795)")
    parser.add_argument("--api-url", default=None, help="Override RUA API URL")
    parser.add_argument("--robot", default=None, help="Override default robot ID/alias")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument("--no-auto-recovery", dest="no_auto_recovery", action="store_true", default=True,
                          help="Observe health without automatic session, fault or power changes (default)")
    recovery.add_argument("--auto-recovery", dest="no_auto_recovery", action="store_false",
                          help="Opt into automatic recovery, including possible power restoration; incompatible with sorting")
    parser.add_argument("--sort-station", type=Path, help="Opt into the calibrated local sorting adapter (requires --no-auto-recovery)")
    parser.add_argument("--publisher-https-host", default="0.0.0.0",
                        help="Bind host for the isolated HTTPS camera publisher (default: 0.0.0.0)")
    parser.add_argument("--publisher-https-port", type=int, default=8443,
                        help="Bind port for the isolated HTTPS camera publisher (default: 8443)")
    parser.add_argument("--no-publisher-https", action="store_true",
                        help="Disable the isolated HTTPS camera publisher listener (loopback /cam/ remains enabled)")
    parser.add_argument("--publisher-url", default=os.getenv("RUA_PUBLISHER_URL"),
                        help="Optional external HTTPS URL hosting the custom timestamped camera publisher")
    parser.add_argument("--publisher-cert", type=Path, default=None,
                        help="Optional PEM certificate for the HTTPS camera publisher")
    parser.add_argument("--publisher-key", type=Path, default=None,
                        help="Optional PEM private key for the HTTPS camera publisher")
    parser.add_argument("--no-livekit-subscriber", action="store_true",
                        help="Disable the backend LiveKit subscriber for timestamped/buffered JPEGs")
    parser.add_argument("--no-ntp-sync", action="store_true",
                        help="Disable background SNTPv4 UTC clock synchronization")
    return parser.parse_args(argv)


def _start_default_watchdog(sdk: RuaSdkClient) -> None:
    try:
        rid = sdk.resolve_default_robot_id()
        if rid:
            sdk.get_relay(rid).ensure_running()
            sdk.health.ensure_monitored(rid)
            sub = getattr(sdk, "livekit_subscriber", None)
            if sub is not None and getattr(sub, "available", False):
                sub.ensure_robot(rid)
    except Exception as exc:
        log.warning("Initial robot watchdog discovery deferred: %s", exc)


def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)
    config = RuaConfig.discover(api_url=args.api_url, robot=args.robot)
    health_log = Path(__file__).resolve().parent / "health_log.json"
    sdk = RuaSdkClient(config, health_log_path=None if args.no_auto_recovery else health_log)
    sdk.health.watchdog_autofix = not args.no_auto_recovery
    try:
        policy = load_station(sdk, args.sort_station, args.host) if args.sort_station else None
    except (ValueError, OSError, ImportError, KeyError, TypeError) as exc:
        log.error("Sorting station not enabled: %s", exc)
        sdk.close()
        return 2
    clock = UtcClockService(auto_start=not args.no_ntp_sync)
    report_store = PublisherReportStore()
    sdk.publisher_reports = report_store
    sdk.livekit_subscriber = LiveKitSubscriberManager(
        sdk.get_media_access,
        clock=clock,
        report_store=report_store,
        enabled=not args.no_livekit_subscriber,
    )
    try:
        publisher_host = PublisherHost(
            clock=clock,
            report_store=report_store,
            studio_host=args.host,
            studio_port=args.port,
            external_url=args.publisher_url,
            https_enabled=not args.no_publisher_https,
            https_host=args.publisher_https_host,
            https_port=args.publisher_https_port,
            cert_path=args.publisher_cert,
            key_path=args.publisher_key,
        )
    except ValueError as exc:
        log.error("Invalid publisher configuration: %s", exc)
        clock.stop()
        sdk.close()
        return 2
    publisher_host.start()

    server = RuaWebServer(
        (args.host, args.port),
        sdk,
        policy=policy,
        clock=clock,
        report_store=report_store,
        publisher_host=publisher_host,
    )
    url = f"http://{args.host}:{args.port}/"
    sdk.health.studio_url = url
    log.info(
        "RUA Studio running at %s (API: %s, Auth: %s, LK-Sub: %s, Publisher: %s)",
        url,
        config.api_url,
        sdk.auth.auth_mode,
        "on" if sdk.livekit_subscriber.available else f"off ({sdk.livekit_subscriber.unavailable_reason})",
        publisher_host.primary_page_url,
    )

    threading.Thread(
        target=_start_default_watchdog,
        args=(sdk,),
        name="rua-initial-watchdog",
        daemon=True,
    ).start()

    def handle_sig(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    finally:
        server.planner.interrupt()
        if server.planner.worker:
            server.planner.worker.join(timeout=2)
        publisher_host.stop()
        clock.stop()
        sdk.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
