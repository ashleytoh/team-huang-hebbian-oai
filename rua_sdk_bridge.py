"""RUA SDK HTTP + SSE bridge for Python 3.9+ and optional native hebbian-rua.

Implements the official Hebbian RUA HTTP, SSE, session-keepalive, compiler,
pose-preview, job-execution, and LiveKit/JPEG media contracts while keeping
bearer credentials inside the local backend process.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
import json
import logging
import math
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

log = logging.getLogger("rua_bridge")

CLIENT_VERSION = "0.3.0"
USER_AGENT = f"hebbian-rua/{CLIENT_VERSION}"
DEFAULT_LOCAL_API_URL = "http://127.0.0.1:8792"
TOKEN_REFRESH_MARGIN_SECONDS = 60


class RuaApiError(RuntimeError):
    """Structured error from the RUA server or local SDK bridge."""

    def __init__(self, status: int, message: str, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.body = body


@dataclass
class RuaConfig:
    """Resolved RUA API URL, default robot selector, and CLI path."""

    api_url: str
    default_robot: Optional[str]
    rua_bin: Optional[str]
    native_sdk_installed: bool

    @classmethod
    def discover(
        cls,
        *,
        api_url: Optional[str] = None,
        robot: Optional[str] = None,
    ) -> "RuaConfig":
        config_file = Path.home() / ".config" / "rua" / "robot.json"
        saved: Dict[str, Any] = {}
        if config_file.is_file():
            try:
                saved = json.loads(config_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                saved = {}

        resolved_url = (
            api_url
            or os.environ.get("RUA_API_URL")
            or saved.get("api_url")
            or DEFAULT_LOCAL_API_URL
        ).rstrip("/")
        resolved_robot = (
            robot
            or os.environ.get("RUA_ROBOT")
            or saved.get("robot")
            or None
        )

        rua_bin = shutil.which("rua")
        if not rua_bin:
            candidate = Path.home() / ".local" / "bin" / "rua"
            if candidate.is_file():
                rua_bin = str(candidate)

        native_sdk = importlib.util.find_spec("hebbian_rua") is not None
        return cls(
            api_url=resolved_url,
            default_robot=resolved_robot,
            rua_bin=rua_bin,
            native_sdk_installed=native_sdk,
        )


def _is_loopback(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


class RuaAuthProvider:
    """Caches and refreshes short-lived RUA Cloud bearer tokens without logging them."""

    def __init__(self, config: RuaConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._cached_token: Optional[str] = None
        self._expires_at: float = 0.0
        self._last_error: Optional[str] = None

    @property
    def auth_mode(self) -> str:
        if os.environ.get("RUA_API_TOKEN", "").strip():
            return "env_token"
        if _is_loopback(self._config.api_url):
            return "loopback"
        if self._config.rua_bin:
            return "rua_cli_session"
        return "unauthenticated"

    def get_token(self, *, force_refresh: bool = False) -> Optional[str]:
        env_token = os.environ.get("RUA_API_TOKEN", "").strip()
        if env_token:
            return env_token
        if _is_loopback(self._config.api_url):
            return None

        with self._lock:
            now = time.time()
            if (
                not force_refresh
                and self._cached_token
                and now < (self._expires_at - TOKEN_REFRESH_MARGIN_SECONDS)
            ):
                return self._cached_token

            if not self._config.rua_bin:
                raise RuaApiError(
                    401,
                    "No RUA_API_TOKEN set and 'rua' CLI was not found to obtain a token.",
                )

            try:
                output = subprocess.check_output(
                    [
                        self._config.rua_bin,
                        "auth",
                        "token",
                        "--api-url",
                        self._config.api_url,
                    ],
                    stderr=subprocess.PIPE,
                    timeout=10,
                )
                payload = json.loads(output.decode("utf-8"))
                token = str(payload["access_token"])
                self._cached_token = token
                self._expires_at = float(payload.get("expires_at", now + 300))
                self._last_error = None
                return token
            except subprocess.CalledProcessError as exc:
                detail = exc.stderr.decode("utf-8", errors="replace").strip()
                self._last_error = detail or "Failed to get token from rua CLI"
                raise RuaApiError(
                    401,
                    f"RUA authentication failed. Run 'rua auth login' or set RUA_API_TOKEN. ({self._last_error})",
                ) from exc
            except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
                self._last_error = str(exc)
                raise RuaApiError(401, f"Failed to parse RUA auth token: {exc}") from exc

    def status_summary(self) -> Dict[str, Any]:
        now = time.time()
        expires_at = self._expires_at if self._cached_token else None
        expires_in = round(expires_at - now, 1) if expires_at is not None else None
        return {
            "mode": self.auth_mode,
            "api_url": self._config.api_url,
            "cli_path": self._config.rua_bin,
            "native_sdk_installed": self._config.native_sdk_installed,
            "token_cached": self._cached_token is not None,
            "token_expires_at": expires_at,
            "token_expires_in_sec": expires_in,
            "last_error": self._last_error,
        }


def parse_urdf_metadata(urdf_xml: str) -> Dict[str, Any]:
    """Extract joint limits and mesh asset references from a robot URDF string."""
    root = ET.fromstring(urdf_xml)
    joints: Dict[str, Dict[str, Any]] = {}
    for joint in root.findall("joint"):
        name = joint.attrib.get("name")
        if not name:
            continue
        jtype = joint.attrib.get("type", "fixed")
        origin_el = joint.find("origin")
        axis_el = joint.find("axis")
        parent_el = joint.find("parent")
        child_el = joint.find("child")
        limit_el = joint.find("limit")

        info: Dict[str, Any] = {
            "name": name,
            "type": jtype,
            "parent": parent_el.attrib.get("link") if parent_el is not None else None,
            "child": child_el.attrib.get("link") if child_el is not None else None,
            "origin_xyz": _parse_vec3(origin_el.attrib.get("xyz") if origin_el is not None else None),
            "origin_rpy": _parse_vec3(origin_el.attrib.get("rpy") if origin_el is not None else None),
            "axis": _parse_vec3(axis_el.attrib.get("xyz") if axis_el is not None else None, default=[0.0, 0.0, 1.0]),
        }
        if limit_el is not None:
            lo = float(limit_el.attrib.get("lower", -math.pi))
            hi = float(limit_el.attrib.get("upper", math.pi))
            info["lower_rad"] = lo
            info["upper_rad"] = hi
            info["lower_deg"] = round(math.degrees(lo), 2)
            info["upper_deg"] = round(math.degrees(hi), 2)
            if "velocity" in limit_el.attrib:
                info["velocity_limit"] = float(limit_el.attrib["velocity"])
            if "effort" in limit_el.attrib:
                info["effort_limit"] = float(limit_el.attrib["effort"])
        joints[name] = info

    links: Dict[str, List[Dict[str, Any]]] = {}
    meshes = set()
    for link in root.findall("link"):
        lname = link.attrib.get("name")
        if not lname:
            continue
        visuals: List[Dict[str, Any]] = []
        for vis in link.findall("visual"):
            origin_el = vis.find("origin")
            geom = vis.find("geometry")
            mat = vis.find("material")
            mesh_el = geom.find("mesh") if geom is not None else None
            box_el = geom.find("box") if geom is not None else None
            color_el = mat.find("color") if mat is not None else None
            entry: Dict[str, Any] = {
                "origin_xyz": _parse_vec3(origin_el.attrib.get("xyz") if origin_el is not None else None),
                "origin_rpy": _parse_vec3(origin_el.attrib.get("rpy") if origin_el is not None else None),
                "material": mat.attrib.get("name") if mat is not None else None,
                "rgba": (
                    [float(x) for x in color_el.attrib["rgba"].split()]
                    if color_el is not None and "rgba" in color_el.attrib
                    else None
                ),
            }
            if mesh_el is not None and "filename" in mesh_el.attrib:
                fn = mesh_el.attrib["filename"]
                entry["mesh"] = fn
                meshes.add(fn)
            elif box_el is not None and "size" in box_el.attrib:
                entry["box_size"] = _parse_vec3(box_el.attrib["size"])
            visuals.append(entry)
        links[lname] = visuals

    return {
        "robot_name": root.attrib.get("name"),
        "joints": joints,
        "links": links,
        "meshes": sorted(meshes),
    }


def _parse_vec3(raw: Optional[str], *, default: Optional[List[float]] = None) -> List[float]:
    if not raw:
        return list(default) if default is not None else [0.0, 0.0, 0.0]
    parts = [float(p) for p in raw.strip().split()]
    while len(parts) < 3:
        parts.append(0.0)
    return parts[:3]


@dataclass
class _HeldSession:
    robot_id: str
    connection_id: str
    session: Dict[str, Any]
    connected: bool = True
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None
    last_error: Optional[str] = None


class _RobotEventRelay:
    """Maintains one upstream SSE connection per robot and fans out to browser clients."""

    def __init__(self, sdk: "RuaSdkClient", robot_id: str) -> None:
        self._sdk = sdk
        self._robot_id = robot_id
        self._lock = threading.Lock()
        self._subscribers: List[queue.Queue[Optional[Dict[str, Any]]]] = []
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._generation = 0
        self._latest_state: Optional[Dict[str, Any]] = None
        self._latest_job_run: Optional[Dict[str, Any]] = None
        self._latest_live_run: Optional[Dict[str, Any]] = None
        self._last_event_id: Optional[str] = None
        self._run_cursor: Optional[str] = None
        self._server_instance_id: Optional[str] = None
        self._stream_connected = False
        self._stream_error: Optional[str] = None
        self._frames_received = 0
        self._last_state_at: Optional[float] = None
        self._last_event_at: Optional[float] = None
        self._reconnects = 0

    def subscribe(self) -> queue.Queue[Optional[Dict[str, Any]]]:
        q: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue(maxsize=128)
        with self._lock:
            self._subscribers.append(q)
            if self._thread is None or not self._thread.is_alive():
                self._start_thread_locked()
        return q

    def unsubscribe(self, q: queue.Queue[Optional[Dict[str, Any]]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def ensure_running(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._start_thread_locked()

    def restart(self) -> None:
        with self._lock:
            self._generation += 1
            self._reconnects += 1
            self._stop.clear()
            self._stream_connected = False
            self._run_cursor = None
            self._last_event_id = None
            self._start_thread_locked()

    def _start_thread_locked(self) -> None:
        self._stop.clear()
        gen = self._generation
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(gen,),
            name=f"rua-sse-{self._robot_id[:8]}-{gen}",
            daemon=True,
        )
        self._thread.start()

    def set_server_instance_id(self, instance_id: str) -> None:
        with self._lock:
            self._server_instance_id = instance_id

    def snapshot_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "connected": self._stream_connected,
                "thread_alive": bool(self._thread and self._thread.is_alive()),
                "error": self._stream_error,
                "server_instance_id": self._server_instance_id,
                "last_event_id": self._last_event_id,
                "frames_received": self._frames_received,
                "last_state_at": self._last_state_at,
                "last_event_at": self._last_event_at,
                "reconnects": self._reconnects,
                "latest_state": self._latest_state,
                "latest_job_run": self._latest_job_run,
                "latest_live_run": self._latest_live_run,
            }

    def _broadcast(self, event: Dict[str, Any]) -> None:
        with self._lock:
            dead: List[queue.Queue[Optional[Dict[str, Any]]]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(event)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(event)
                    except queue.Empty:
                        dead.append(q)
            for q in dead:
                if q in self._subscribers:
                    self._subscribers.remove(q)

    def _handle_sse_message(self, kind: str, event_id: Optional[str], data: str) -> None:
        if event_id:
            self._last_event_id = event_id
        with self._lock:
            self._last_event_at = time.time()
        if not data:
            return
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            return

        if kind == "snapshot" and isinstance(payload, dict):
            if payload.get("server_instance_id"):
                inst = str(payload["server_instance_id"])
                with self._lock:
                    self._server_instance_id = inst
                self._sdk._update_instance_cache(self._robot_id, inst)
            for item in payload.get("items", []):
                if isinstance(item, dict):
                    self._dispatch_server_message(item)
        elif isinstance(payload, dict):
            self._dispatch_server_message(payload)

    def _dispatch_server_message(self, msg: Dict[str, Any]) -> None:
        mkind = msg.get("kind")
        now = time.time()
        if mkind == "state" and "state" in msg:
            with self._lock:
                self._latest_state = msg["state"]
                self._last_state_at = now
                self._last_event_at = now
                self._frames_received += 1
            self._broadcast({"type": "state", "state": msg["state"], "ts": now})
        elif mkind == "job_run_state":
            with self._lock:
                self._latest_job_run = msg.get("job_run")
                self._last_event_at = now
            self._broadcast({"type": "job_run_state", "job_run": msg.get("job_run"), "ts": now})
        elif mkind == "run":
            with self._lock:
                self._latest_live_run = msg.get("run")
                self._last_event_at = now
            self._broadcast({"type": "run", "run": msg.get("run"), "ts": now})
        elif mkind == "frame":
            # Forward lightweight frame logs/timestamps only if needed; 10 Hz state drives charts cleanly.
            with self._lock:
                self._last_event_at = now

    def _is_active_generation(self, generation: int) -> bool:
        with self._lock:
            return not self._stop.is_set() and self._generation == generation

    def _run_loop(self, generation: int) -> None:
        while self._is_active_generation(generation):
            try:
                extra_headers: Dict[str, str] = {"Accept": "text/event-stream"}
                if self._last_event_id:
                    extra_headers["Last-Event-ID"] = self._last_event_id
                if self._run_cursor:
                    extra_headers["X-RUA-Run-Cursor"] = self._run_cursor

                req = self._sdk._build_request(
                    f"/v1/robots/{urllib.parse.quote(self._robot_id)}/events",
                    method="GET",
                    extra_headers=extra_headers,
                )
                with urllib.request.urlopen(req, timeout=35) as resp:
                    if not self._is_active_generation(generation):
                        return
                    cursor = resp.headers.get("X-RUA-Run-Cursor")
                    if cursor:
                        self._run_cursor = cursor
                    with self._lock:
                        self._stream_connected = True
                        self._stream_error = None
                        self._last_event_at = time.time()
                    self._broadcast({"type": "stream_status", "connected": True})

                    event_kind = ""
                    event_id: Optional[str] = None
                    data_lines: List[str] = []

                    while self._is_active_generation(generation):
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if line == "":
                            if data_lines:
                                self._handle_sse_message(
                                    event_kind, event_id, "\n".join(data_lines)
                                )
                            event_kind = ""
                            data_lines = []
                            continue
                        if line.startswith(":"):
                            with self._lock:
                                self._last_event_at = time.time()
                            continue
                        if ":" in line:
                            field_name, value = line.split(":", 1)
                            if value.startswith(" "):
                                value = value[1:]
                        else:
                            field_name, value = line, ""

                        if field_name == "event":
                            event_kind = value
                        elif field_name == "id" and "\0" not in value:
                            event_id = value
                        elif field_name == "data":
                            data_lines.append(value)
            except urllib.error.HTTPError as exc:
                if not self._is_active_generation(generation):
                    return
                err_body = exc.read().decode("utf-8", errors="replace")
                reset_cursor = exc.code in (400, 410) or "cursor" in err_body.lower()
                if reset_cursor:
                    with self._lock:
                        self._run_cursor = None
                        self._last_event_id = None
                if exc.code == 401:
                    try:
                        self._sdk.auth.get_token(force_refresh=True)
                    except RuaApiError:
                        pass
                with self._lock:
                    self._stream_connected = False
                    self._stream_error = f"HTTP {exc.code}: {err_body[:160]}"
                self._broadcast({"type": "stream_status", "connected": False, "error": self._stream_error})
                time.sleep(0.25 if reset_cursor else 1.5)
            except Exception as exc:
                if not self._is_active_generation(generation):
                    return
                with self._lock:
                    self._stream_connected = False
                    self._stream_error = str(exc)
                self._broadcast({"type": "stream_status", "connected": False, "error": self._stream_error})
                time.sleep(1.5)


class RuaSdkClient:
    """Thread-safe RUA SDK client covering session keepalive, commands, jobs, previews, and media."""

    def __init__(self, config: RuaConfig, *, health_log_path: Optional[Path] = None) -> None:
        self.config = config
        self.auth = RuaAuthProvider(config)
        self._sessions_lock = threading.Lock()
        self._sessions: Dict[str, _HeldSession] = {}
        self._desired_sessions: Dict[str, Dict[str, Any]] = {}
        self._desired_power: Dict[str, Dict[str, bool]] = {}
        self._relays_lock = threading.Lock()
        self._relays: Dict[str, _RobotEventRelay] = {}
        self._asset_cache_lock = threading.Lock()
        self._asset_cache: Dict[Tuple[str, str, str], Tuple[bytes, str]] = {}
        self._instance_lock = threading.Lock()
        self._instance_cache: Dict[str, str] = {}
        self.livekit_subscriber: Optional[Any] = None
        self.publisher_reports: Optional[Any] = None
        self.health = RobotHealthMonitor(self, log_path=health_log_path)

    def _robot_prefix(self, robot_id: str) -> str:
        return f"/v1/robots/{urllib.parse.quote(robot_id)}"

    def _build_request(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: Any = None,
        extra_headers: Optional[Dict[str, str]] = None,
        robot_id: Optional[str] = None,
        force_refresh: bool = False,
    ) -> urllib.request.Request:
        url = f"{self.config.api_url}/{path.lstrip('/')}"
        headers: Dict[str, str] = {
            "X-Rua-Client-Version": CLIENT_VERSION,
            "User-Agent": USER_AGENT,
        }
        token = self.auth.get_token(force_refresh=force_refresh)
        if token:
            headers["Authorization"] = f"Bearer {token}"

        if robot_id:
            conn_id = self.get_connection_id(robot_id)
            if conn_id:
                headers["X-Rua-Connection"] = conn_id

        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if extra_headers:
            headers.update(extra_headers)

        return urllib.request.Request(url, data=data, headers=headers, method=method)

    def request_raw(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: Any = None,
        extra_headers: Optional[Dict[str, str]] = None,
        robot_id: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Tuple[bytes, Dict[str, str]]:
        for attempt in range(2):
            req = self._build_request(
                path,
                method=method,
                json_body=json_body,
                extra_headers=extra_headers,
                robot_id=robot_id,
                force_refresh=(attempt > 0),
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read(), {k.lower(): v for k, v in resp.headers.items()}
            except urllib.error.HTTPError as exc:
                raw_err = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401 and attempt == 0 and not _is_loopback(self.config.api_url):
                    continue
                parsed: Any = raw_err
                message = raw_err
                try:
                    parsed = json.loads(raw_err)
                    if isinstance(parsed, dict):
                        message = (
                            parsed.get("detail")
                            or parsed.get("message")
                            or (parsed.get("error", {}).get("detail") if isinstance(parsed.get("error"), dict) else None)
                            or raw_err
                        )
                except json.JSONDecodeError:
                    pass
                raise RuaApiError(exc.code, str(message), parsed) from exc
            except urllib.error.URLError as exc:
                raise RuaApiError(502, f"Network error reaching RUA API: {exc.reason}") from exc
        raise RuaApiError(401, "RUA authentication failed after token refresh.")

    def request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: Any = None,
        robot_id: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Any:
        raw, _ = self.request_raw(
            path,
            method=method,
            json_body=json_body,
            robot_id=robot_id,
            timeout=timeout,
        )
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def get_relay(self, robot_id: str) -> _RobotEventRelay:
        with self._relays_lock:
            relay = self._relays.get(robot_id)
            if relay is None:
                relay = _RobotEventRelay(self, robot_id)
                self._relays[robot_id] = relay
            return relay

    def get_connection_id(self, robot_id: str) -> Optional[str]:
        with self._sessions_lock:
            held = self._sessions.get(robot_id)
            return held.connection_id if held and held.connected else None

    def get_held_session_info(self, robot_id: str) -> Optional[Dict[str, Any]]:
        with self._sessions_lock:
            held = self._sessions.get(robot_id)
            if not held:
                return None
            return {
                "connected": held.connected,
                "connection_id": held.connection_id,
                "session": held.session,
                "last_error": held.last_error,
            }

    def list_robots(self) -> List[Dict[str, Any]]:
        return self.request_json("/v1/robots")

    def resolve_default_robot_id(self) -> Optional[str]:
        robots = self.list_robots()
        if not robots:
            return None
        selector = self.config.default_robot
        if selector:
            for r in robots:
                if (
                    r.get("id") == selector
                    or r.get("location_name") == selector
                    or r.get("alias") == selector
                ):
                    return r["id"]
        return robots[0]["id"]

    def get_desired_session_info(self, robot_id: str) -> Dict[str, Any]:
        with self._sessions_lock:
            return dict(self._desired_sessions.get(robot_id) or {})

    def set_desired_power(self, robot_id: str, arm: str, powered: bool) -> None:
        with self._sessions_lock:
            self._desired_power.setdefault(robot_id, {})[arm] = bool(powered)

    def get_desired_power(self, robot_id: str, arm: str) -> Optional[bool]:
        with self._sessions_lock:
            return (self._desired_power.get(robot_id) or {}).get(arm)

    def _update_instance_cache(self, robot_id: str, instance_id: str) -> None:
        if not instance_id:
            return
        with self._instance_lock:
            self._instance_cache[robot_id] = instance_id

    def refresh_server_instance_id(self, robot_id: str) -> str:
        data = self.request_json(f"{self._robot_prefix(robot_id)}/instance")
        inst = str(data["id"])
        self._update_instance_cache(robot_id, inst)
        with self._relays_lock:
            relay = self._relays.get(robot_id)
        if relay is not None:
            relay.set_server_instance_id(inst)
        return inst

    def get_server_instance_id(self, robot_id: str) -> str:
        relay_status = self.get_relay(robot_id).snapshot_status()
        if relay_status.get("server_instance_id"):
            inst = str(relay_status["server_instance_id"])
            self._update_instance_cache(robot_id, inst)
            return inst
        with self._instance_lock:
            cached = self._instance_cache.get(robot_id)
        if cached:
            return cached
        return self.refresh_server_instance_id(robot_id)

    def _probe_arm_compilation_target(self, robot_id: str, arm_name: str, joint_count: int) -> Optional[Dict[str, Any]]:
        """Compile a zero-move non-mutating job to read exact calibrated joint limits from the server."""
        try:
            res = self.request_json(
                f"{self._robot_prefix(robot_id)}/jobs/compile",
                method="POST",
                json_body={
                    "steps": [
                        {
                            "arms": {
                                arm_name: {
                                    "kind": "move",
                                    "goal": {"kind": "joints", "joints": [0.0] * joint_count},
                                }
                            }
                        }
                    ]
                },
            )
            if isinstance(res, dict) and res.get("kind") == "compiled":
                target = res.get("artifact", {}).get("targets", {}).get(arm_name)
                if isinstance(target, dict):
                    return target
        except Exception as exc:
            log.debug("Compilation target probe failed for %s/%s: %s", robot_id, arm_name, exc)
        return None

    def get_bootstrap(self, robot_id: str) -> Dict[str, Any]:
        """Gather full robot description, state, calibrated limits, URDF, cameras, and session status."""
        prefix = self._robot_prefix(robot_id)
        relay = self.get_relay(robot_id)
        relay.ensure_running()
        self.health.ensure_monitored(robot_id)

        bootstrap_errors: List[str] = []

        def _safe_get(label: str, path: str, default: Any) -> Any:
            try:
                return self.request_json(path)
            except RuaApiError as exc:
                bootstrap_errors.append(f"{label}: {exc.message}")
                return default

        robots = self.list_robots()
        robot_summary = next((r for r in robots if r.get("id") == robot_id), None)

        relay_snap = relay.snapshot_status()
        state = _safe_get("state", f"{prefix}/state", relay_snap.get("latest_state") or {"arms": [], "joint_names": []})
        description = _safe_get("robot", f"{prefix}/robot", {})
        capabilities = _safe_get("capabilities", f"{prefix}/capabilities", {})
        cameras = _safe_get("cameras", f"{prefix}/cameras", (robot_summary or {}).get("cameras") or [])
        session = _safe_get("session", f"{prefix}/session", None)
        recording = _safe_get("recording", f"{prefix}/recording/status", {})
        instance = _safe_get("instance", f"{prefix}/instance", {})
        if isinstance(instance, dict) and instance.get("id"):
            inst = str(instance["id"])
            self._update_instance_cache(robot_id, inst)
            relay.set_server_instance_id(inst)

        media_status = None
        try:
            media_status = self.request_json(f"{prefix}/media/status")
        except RuaApiError as exc:
            if exc.status not in (404, 501):
                bootstrap_errors.append(f"media/status: {exc.message}")

        joint_names = state.get("joint_names") or []
        arm_profiles: Dict[str, Any] = {}
        for arm in state.get("arms", []):
            arm_name = arm.get("arm")
            if not arm_name:
                continue
            jcount = len(arm.get("measured_joints") or joint_names) or 5
            compiled_target = self._probe_arm_compilation_target(robot_id, arm_name, jcount)

            urdf_meta = None
            try:
                urdf_bytes, _ = self.get_model_asset(robot_id, arm_name, "robot.urdf")
                urdf_meta = parse_urdf_metadata(urdf_bytes.decode("utf-8"))
            except Exception as exc:
                log.debug("URDF metadata unavailable for %s: %s", arm_name, exc)

            calibrated_limits_rad = (
                compiled_target.get("joint_limits") if compiled_target else None
            )
            joints_spec: List[Dict[str, Any]] = []
            for idx, jname in enumerate(joint_names):
                lo_rad, hi_rad = -math.pi, math.pi
                source = "default"
                if calibrated_limits_rad and idx < len(calibrated_limits_rad):
                    lo_rad, hi_rad = calibrated_limits_rad[idx]
                    source = "calibrated_compiler"
                elif urdf_meta and jname in urdf_meta.get("joints", {}):
                    jinfo = urdf_meta["joints"][jname]
                    if "lower_rad" in jinfo and "upper_rad" in jinfo:
                        lo_rad, hi_rad = jinfo["lower_rad"], jinfo["upper_rad"]
                        source = "urdf"
                joints_spec.append(
                    {
                        "name": jname,
                        "index": idx,
                        "lower_rad": lo_rad,
                        "upper_rad": hi_rad,
                        "lower_deg": round(math.degrees(lo_rad), 2),
                        "upper_deg": round(math.degrees(hi_rad), 2),
                        "source": source,
                    }
                )

            arm_profiles[arm_name] = {
                "arm": arm_name,
                "control_mode": compiled_target.get("control_mode") if compiled_target else arm.get("controller"),
                "max_joint_speed_rad": (
                    compiled_target.get("max_joint_speed")
                    if compiled_target
                    else state.get("max_joint_speed", 2.5)
                ),
                "trajectory_limits": (
                    compiled_target.get("trajectory_limits")
                    if compiled_target
                    else {"acceleration_limit": 5.0, "jerk_limit": 80.0}
                ),
                "has_gripper": (
                    compiled_target.get("has_gripper")
                    if compiled_target is not None
                    else arm.get("gripper_opening") is not None
                ),
                "joints": joints_spec,
                "urdf": urdf_meta,
            }

        # Discover any cameras also listed under shared_cameras in media/access-token
        media_cameras: List[str] = []
        try:
            media_access = self.get_media_access(robot_id)
            for sc in media_access.get("shared_cameras") or []:
                if isinstance(sc, dict) and sc.get("name"):
                    media_cameras.append(sc["name"])
        except RuaApiError as exc:
            bootstrap_errors.append(f"media/access-token: {exc.message}")

        return {
            "robot_id": robot_id,
            "robot_summary": robot_summary,
            "robots": robots,
            "instance": instance,
            "state": state,
            "description": description,
            "capabilities": capabilities,
            "cameras": cameras,
            "shared_camera_names": media_cameras,
            "session": session,
            "held_connection": self.get_held_session_info(robot_id),
            "recording": recording,
            "media_status": media_status,
            "arm_profiles": arm_profiles,
            "sdk": self.auth.status_summary(),
            "stream": relay.snapshot_status(),
            "bootstrap_errors": bootstrap_errors,
            "health": self.health.get_health_snapshot(robot_id),
        }

    def connect_session(
        self,
        robot_id: str,
        *,
        client_name: Optional[str] = None,
        record: bool = True,
    ) -> Dict[str, Any]:
        resolved_client = (
            client_name or f"RUA Studio Web on {socket.gethostname()}"
        )[:100].strip()
        with self._sessions_lock:
            self._desired_sessions[robot_id] = {
                "desired": True,
                "client_name": resolved_client,
                "record": bool(record),
                "manual_disconnect": False,
                "last_disconnect_reason": None,
            }
            existing = self._sessions.get(robot_id)
            if existing and existing.connected:
                return {
                    "connection_id": existing.connection_id,
                    "session": existing.session,
                    "started": False,
                    "already_connected": True,
                }

        resp = self.request_json(
            f"{self._robot_prefix(robot_id)}/session/connect",
            method="POST",
            json_body={"client": resolved_client, "record": bool(record)},
        )
        conn_id = str(resp["connection_id"])
        held = _HeldSession(
            robot_id=robot_id,
            connection_id=conn_id,
            session=resp["session"],
            connected=True,
        )
        thread = threading.Thread(
            target=self._keepalive_loop,
            args=(held,),
            name=f"rua-conn-{conn_id[:8]}",
            daemon=True,
        )
        held.thread = thread
        with self._sessions_lock:
            self._sessions[robot_id] = held
        thread.start()
        return resp

    def _retire_held_session(
        self,
        held: _HeldSession,
        *,
        error: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        held.connected = False
        held.last_error = error
        held.stop_event.set()
        with self._sessions_lock:
            if self._sessions.get(held.robot_id) is held:
                self._sessions.pop(held.robot_id, None)
            desired = self._desired_sessions.get(held.robot_id)
            if desired is not None and reason:
                desired["last_disconnect_reason"] = reason

    def _keepalive_loop(self, held: _HeldSession) -> None:
        """Hold GET /session/connections/{id}/live open so the server keeps the client connected."""
        path = (
            f"{self._robot_prefix(held.robot_id)}/session/connections/"
            f"{urllib.parse.quote(held.connection_id)}/live"
        )
        while not held.stop_event.is_set():
            opened_at = time.time()
            try:
                req = self._build_request(
                    path,
                    method="GET",
                    extra_headers={"Accept": "text/event-stream"},
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    event_kind = ""
                    data_lines: List[str] = []
                    while not held.stop_event.is_set():
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if line == "":
                            if event_kind == "session" and data_lines:
                                try:
                                    session_obj = json.loads("\n".join(data_lines))
                                    held.session = session_obj
                                    held.last_error = None
                                    self.get_relay(held.robot_id)._broadcast(
                                        {"type": "session", "session": held.session}
                                    )
                                    phase = session_obj.get("phase") or {}
                                    if phase.get("state") == "ended":
                                        reason = str(phase.get("reason") or "ended")
                                        self._retire_held_session(
                                            held,
                                            error=f"Session ended ({reason})",
                                            reason=reason,
                                        )
                                        hcfg = self.health.get_config(held.robot_id)
                                        desired = self.get_desired_session_info(held.robot_id)
                                        auto_reconn = (
                                            not desired.get("manual_disconnect")
                                            and bool(hcfg.get("auto_reconnect_session", True) or hcfg.get("auto_connect_session", True))
                                        )
                                        self.get_relay(held.robot_id)._broadcast(
                                            {
                                                "type": "connection_removed",
                                                "connection_id": held.connection_id,
                                                "reason": reason,
                                                "auto_reconnecting": auto_reconn,
                                                "session": session_obj,
                                            }
                                        )
                                        if auto_reconn:
                                            self.health.trigger_immediate_check(held.robot_id)
                                        return
                                except json.JSONDecodeError:
                                    pass
                            event_kind = ""
                            data_lines = []
                            continue
                        if line.startswith(":"):
                            held.last_error = None
                            continue
                        if line.startswith("event:"):
                            event_kind = line[6:].strip()
                        elif line.startswith("data:"):
                            val = line[5:]
                            if val.startswith(" "):
                                val = val[1:]
                            data_lines.append(val)
            except urllib.error.HTTPError as exc:
                if exc.code == 410:
                    self._retire_held_session(
                        held,
                        error="Removed from session by server",
                        reason="server_410",
                    )
                    hcfg = self.health.get_config(held.robot_id)
                    desired = self.get_desired_session_info(held.robot_id)
                    auto_reconn = (
                        not desired.get("manual_disconnect")
                        and bool(hcfg.get("auto_reconnect_session", True) or hcfg.get("auto_connect_session", True))
                    )
                    self.get_relay(held.robot_id)._broadcast(
                        {
                            "type": "connection_removed",
                            "connection_id": held.connection_id,
                            "reason": "server_410",
                            "auto_reconnecting": auto_reconn,
                        }
                    )
                    if auto_reconn:
                        self.health.trigger_immediate_check(held.robot_id)
                    return
                if exc.code == 401:
                    try:
                        self.auth.get_token(force_refresh=True)
                    except RuaApiError:
                        pass
                held.last_error = f"Keepalive HTTP {exc.code}"
                if time.time() - opened_at < 1.0:
                    held.stop_event.wait(1.0)
            except (TimeoutError, socket.timeout):
                # Idle SSE read timeout; loop immediately to refresh the stream cleanly.
                if time.time() - opened_at < 1.0:
                    held.stop_event.wait(1.0)
            except Exception as exc:
                held.last_error = str(exc)
                if time.time() - opened_at < 1.0:
                    held.stop_event.wait(1.0)

    def disconnect_session(self, robot_id: str) -> Optional[Dict[str, Any]]:
        with self._sessions_lock:
            self._desired_sessions[robot_id] = {
                "desired": False,
                "client_name": None,
                "record": False,
                "manual_disconnect": True,
                "last_disconnect_reason": "manual_disconnect",
            }
            held = self._sessions.pop(robot_id, None)
        if not held:
            return self.request_json(f"{self._robot_prefix(robot_id)}/session")

        held.stop_event.set()
        held.connected = False
        try:
            return self.request_json(
                f"{self._robot_prefix(robot_id)}/session/disconnect",
                method="POST",
                json_body={"connection_id": held.connection_id},
            )
        except RuaApiError as exc:
            if exc.status in (404, 410):
                return self.request_json(f"{self._robot_prefix(robot_id)}/session")
            raise

    def end_session_everyone(self, robot_id: str) -> Optional[Dict[str, Any]]:
        session = self.request_json(f"{self._robot_prefix(robot_id)}/session")
        with self._sessions_lock:
            self._desired_sessions[robot_id] = {
                "desired": False,
                "client_name": None,
                "record": False,
                "manual_disconnect": True,
                "last_disconnect_reason": "manual_end",
            }
            held = self._sessions.pop(robot_id, None)
        if held:
            held.stop_event.set()
            held.connected = False
        if not session or not session.get("id"):
            return session
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/session/end",
            method="POST",
            json_body={"session_id": session["id"]},
        )

    def _maybe_refresh_instance_on_error(self, robot_id: str, exc: RuaApiError) -> bool:
        msg = (exc.message or "").lower()
        if "server_instance_id" in msg or "instance" in msg or exc.status == 409:
            try:
                self.refresh_server_instance_id(robot_id)
                return True
            except RuaApiError:
                return False
        return False

    def send_control_command(
        self,
        robot_id: str,
        *,
        arm: str,
        command: Dict[str, Any],
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        kind = command.get("kind")
        if kind in ("disable", "stop"):
            self.set_desired_power(robot_id, arm, False)
        operation_id = str(uuid.uuid4())
        for attempt in range(2):
            instance_id = self.get_server_instance_id(robot_id)
            payload: Dict[str, Any] = {
                "operation_id": operation_id,
                "server_instance_id": instance_id,
                "arm": arm,
                "command": command,
            }
            # Stop is always accepted regardless of revision; other control actions can fence by revision.
            if kind != "stop" and expected_revision is not None:
                payload["expected_revision"] = int(expected_revision)

            try:
                res = self.request_json(
                    f"{self._robot_prefix(robot_id)}/commands",
                    method="POST",
                    json_body=payload,
                    robot_id=robot_id,
                    timeout=30.0,
                )
                if kind == "enable" and isinstance(res, dict) and res.get("status") != "refused":
                    self.set_desired_power(robot_id, arm, True)
                return res
            except RuaApiError as exc:
                if attempt == 0 and self._maybe_refresh_instance_on_error(robot_id, exc):
                    continue
                raise
        raise RuaApiError(500, "Failed to send control command.")

    def compile_job(self, robot_id: str, steps: List[Dict[str, Any]]) -> Dict[str, Any]:
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/jobs/compile",
            method="POST",
            json_body={"steps": steps},
            robot_id=robot_id,
        )

    def submit_job(
        self,
        robot_id: str,
        *,
        steps: List[Dict[str, Any]],
        purpose: str,
        expected_revisions: Optional[Dict[str, int]] = None,
        demonstration_label: Optional[str] = None,
        capture_cameras: Optional[List[str]] = None,
        await_first_admission: bool = True,
    ) -> Dict[str, Any]:
        instance_id = self.get_server_instance_id(robot_id)
        request_id = str(uuid.uuid4())
        payload: Dict[str, Any] = {
            "request_id": request_id,
            "server_instance_id": instance_id,
            "purpose": (purpose or "Web console control").strip() or "Web console control",
            "program": {"kind": "source", "job": {"steps": steps}},
            "expected_revisions": expected_revisions or {},
            "operator": {"holder": "manual", "label": "RUA Studio Web"},
            "await_first_admission": await_first_admission,
        }
        if demonstration_label:
            payload["demonstration_label"] = demonstration_label[:100]
        if capture_cameras:
            payload["capture_cameras"] = capture_cameras

        run_id = self.request_json(
            f"{self._robot_prefix(robot_id)}/job-runs",
            method="POST",
            json_body=payload,
            robot_id=robot_id,
            timeout=30.0,
        )
        run_status = None
        try:
            run_status = self.inspect_job(robot_id, str(run_id))
        except RuaApiError:
            pass
        return {"run_id": run_id, "job_run": run_status}

    def inspect_job(self, robot_id: str, run_id: str) -> Dict[str, Any]:
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/job-runs/{urllib.parse.quote(run_id)}",
            robot_id=robot_id,
        )

    def cancel_job(self, robot_id: str, run_id: str) -> Dict[str, Any]:
        self.request_json(
            f"{self._robot_prefix(robot_id)}/job-runs/{urllib.parse.quote(run_id)}/cancel",
            method="POST",
            robot_id=robot_id,
        )
        return self.inspect_job(robot_id, run_id)

    def start_interactive_job(
        self,
        robot_id: str,
        *,
        arm: str,
        max_joint_speed: Optional[float] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        instance_id = self.get_server_instance_id(robot_id)
        request_id = str(uuid.uuid4())
        program: Dict[str, Any] = {
            "kind": "interactive",
            "arm": arm,
            "max_joint_speed": max_joint_speed,
        }
        revs = {arm: int(expected_revision)} if expected_revision is not None else {}
        run_id = self.request_json(
            f"{self._robot_prefix(robot_id)}/job-runs",
            method="POST",
            json_body={
                "request_id": request_id,
                "server_instance_id": instance_id,
                "purpose": "Interactive live manual control",
                "program": program,
                "expected_revisions": revs,
                "operator": {"holder": "manual", "label": "RUA Studio Web"},
                "await_first_admission": True,
            },
            robot_id=robot_id,
        )
        return {"run_id": run_id}

    def send_interactive_input(
        self,
        robot_id: str,
        run_id: str,
        body: Dict[str, Any],
    ) -> Any:
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/job-runs/{urllib.parse.quote(run_id)}/input",
            method="POST",
            json_body=body,
            robot_id=robot_id,
        )

    def preview_poses(
        self,
        robot_id: str,
        *,
        arm: str,
        poses: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        candidates = []
        for idx, pose in enumerate(poses):
            candidates.append(
                {
                    "id": pose.get("id") or str(uuid.uuid4()),
                    "label": pose.get("label") or f"preview_{idx}",
                    "pose": pose["pose"] if "pose" in pose else pose,
                }
            )
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/pose_previews",
            method="POST",
            json_body={"arm": arm, "poses": candidates},
            robot_id=robot_id,
        )

    def list_cameras(self, robot_id: str) -> List[Dict[str, Any]]:
        return self.request_json(f"{self._robot_prefix(robot_id)}/cameras")

    def _get_rua_camera_frame(self, robot_id: str, name: str) -> Tuple[bytes, Dict[str, Any]]:
        body, headers = self.request_raw(
            f"{self._robot_prefix(robot_id)}/cameras/{urllib.parse.quote(name)}",
            timeout=10.0,
        )
        raw_cap = headers.get("x-captured-at-unix-ns")
        cap = raw_cap if (raw_cap and raw_cap.isascii() and raw_cap.isdigit() and int(raw_cap) > 0) else None
        report = self.publisher_reports.get(robot_id, name) if self.publisher_reports is not None else None
        fresh_report = report if (report and report.get("fresh")) else None
        if cap:
            basis = fresh_report.get("timestamp_basis") if fresh_report else None
            kind = basis if basis in ("browser_capture_time", "browser_post_encode", "browser_canvas_encode") else "publisher_reported"
            source = "rua_jpeg_header"
        else:
            kind = "none"
            source = "none"
        meta: Dict[str, Any] = {
            "camera": name,
            "transport": "rua_http",
            "captured_at_unix_ns": cap,
            "frame_id": None,
            "timestamp_source": source,
            "timestamp_kind": kind,
            "verified_exposure": False,
            "clock_synced": fresh_report["clock_synced"] if fresh_report else None,
            "utc_verified": fresh_report["utc_verified"] if fresh_report else None,
            "clock_offset_ms": fresh_report["clock_offset_ms"] if fresh_report else None,
            "clock_uncertainty_ms": fresh_report["clock_uncertainty_ms"] if fresh_report else None,
            "orientation": fresh_report["orientation"] if fresh_report else None,
        }
        return body, meta

    def get_camera_frame(
        self,
        robot_id: str,
        name: str,
        *,
        source: str = "auto",
    ) -> Tuple[bytes, Dict[str, Any]]:
        """Fetch a JPEG frame and honest timestamp provenance (`auto`, `livekit`, or `rua`)."""
        if source not in ("auto", "livekit", "rua"):
            raise RuaApiError(400, f"Invalid camera source '{source}'. Use auto, livekit, or rua.")
        sub = self.livekit_subscriber
        if source == "livekit":
            if sub is None or not getattr(sub, "available", False):
                raise RuaApiError(503, "Backend LiveKit subscriber is unavailable.")
            got = sub.get_latest_frame(robot_id, name)
            if got is None:
                raise RuaApiError(404, f"No fresh LiveKit frame for camera '{name}'.")
            return got
        if source == "rua" or sub is None or not getattr(sub, "available", False):
            return self._get_rua_camera_frame(robot_id, name)

        lk_frame = sub.get_latest_frame(robot_id, name)
        if lk_frame is not None and lk_frame[1].get("captured_at_unix_ns"):
            cap_age = lk_frame[1].get("capture_age_ms")
            rx_age = lk_frame[1].get("received_age_ms")
            if (cap_age is None or -50.0 <= cap_age <= 1500.0) and (rx_age is None or rx_age <= 1000.0):
                return lk_frame
        try:
            rua_frame = self._get_rua_camera_frame(robot_id, name)
            rua_cap = rua_frame[1].get("captured_at_unix_ns")
            lk_cap = lk_frame[1].get("captured_at_unix_ns") if lk_frame is not None else None
            if rua_cap and lk_cap:
                return rua_frame if int(rua_cap) > int(lk_cap) else lk_frame  # type: ignore[return-value]
            if rua_cap or lk_frame is None:
                return rua_frame
            return lk_frame
        except RuaApiError:
            if lk_frame is not None:
                return lk_frame
            raise

    def get_camera_jpeg(self, robot_id: str, name: str) -> Tuple[bytes, Optional[str]]:
        body, meta = self.get_camera_frame(robot_id, name, source="auto")
        return body, meta.get("captured_at_unix_ns")

    def get_synced_camera_survey(
        self,
        robot_id: str,
        cameras_by_role: Dict[str, str],
        *,
        after_ns: int = 0,
        target_span_ns: int = 50_000_000,
        max_span_ns: int = 250_000_000,
        max_age_ns: int = 2_000_000_000,
    ) -> Optional[Dict[str, Any]]:
        """Return a source-timestamp-matched JPEG triplet from the backend LiveKit subscriber.

        Returns None when the subscriber is unavailable, a stream is missing/stalled,
        or any stream lacks a genuine publisher-supplied timestamp (callers then
        fall back to RUA's per-camera JPEG path without fabricating timestamps).
        """
        sub = self.livekit_subscriber
        if sub is None or not getattr(sub, "available", False):
            return None
        names = list(cameras_by_role.values())
        match, prov_by_name = sub.match_cameras(
            robot_id,
            names,
            after_ns=after_ns,
            target_span_ns=target_span_ns,
            max_span_ns=max_span_ns,
            max_age_ns=max_age_ns,
            allow_local_fallback=False,
        )
        if match.missing or match.untimed or len(match.frames) != len(names):
            return None
        frames: Dict[str, Tuple[bytes, Dict[str, Any]]] = {}
        for role, cam_name in cameras_by_role.items():
            bf = match.frames[cam_name]
            frames[role] = (bf.to_jpeg(), prov_by_name[cam_name])
        return {
            "frames": frames,
            "ok": match.ok,
            "mode": match.mode,
            "span_ns": match.span_ns,
            "within_target": match.within_target,
            "reason": match.reason,
        }

    def get_media_access(self, robot_id: str) -> Dict[str, Any]:
        return self.request_json(f"{self._robot_prefix(robot_id)}/media/access-token")

    def create_camera_invite(self, robot_id: str, label: str) -> Dict[str, Any]:
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/media/camera-invites",
            method="POST",
            json_body={"label": label},
        )

    def search_sessions(self, robot_id: str) -> Dict[str, Any]:
        return self.request_json(
            f"{self._robot_prefix(robot_id)}/session/search",
            method="POST",
            json_body={},
        )

    def get_model_asset(self, robot_id: str, arm: str, asset_path: str) -> Tuple[bytes, str]:
        normalized = asset_path.lstrip("/")
        if ".." in normalized.split("/") or not normalized:
            raise RuaApiError(400, "Invalid model asset path.")
        key = (robot_id, arm, normalized)
        with self._asset_cache_lock:
            cached = self._asset_cache.get(key)
            if cached is not None:
                return cached

        encoded_segments = "/".join(urllib.parse.quote(seg) for seg in normalized.split("/"))
        raw, headers = self.request_raw(
            f"{self._robot_prefix(robot_id)}/model/{urllib.parse.quote(arm)}/{encoded_segments}",
            timeout=15.0,
        )
        content_type = headers.get(
            "content-type",
            "application/xml" if normalized.endswith(".urdf") else "application/octet-stream",
        )
        with self._asset_cache_lock:
            self._asset_cache[key] = (raw, content_type)
        return raw, content_type

    def close(self) -> None:
        self.health.stop()
        sub = self.livekit_subscriber
        if sub is not None:
            try:
                sub.close()
            except Exception:
                pass
        with self._sessions_lock:
            held_list = list(self._sessions.values())
            self._sessions.clear()
        for held in held_list:
            held.stop_event.set()
            held.connected = False
        with self._relays_lock:
            for relay in self._relays.values():
                relay._stop.set()


def _is_safe_transient_fault(arm: Dict[str, Any]) -> bool:
    """Return True only when an arm fault has no active trip or physical recovery requirement."""
    if arm.get("active_trip") or arm.get("recovery_issue"):
        return False
    interlocks = arm.get("interlocks") or []
    for il in interlocks:
        if isinstance(il, dict) and il.get("kind") == "recovery_approval_required":
            return False
    return True


def _agent_handoff_env(
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, str, str]]:
    src = os.environ if env is None else env
    addr = str(src.get("AGENT_HANDOFF_ADDRESS") or "").strip()
    csrf = str(src.get("AGENT_HANDOFF_TOKEN") or "").strip()
    proj = str(src.get("AGENT_HANDOFF_PROJECT_ID") or "").strip()
    if not addr or not csrf:
        return None
    return addr, csrf, proj


def _agent_handoff_post(
    addr: str,
    csrf: str,
    method: str,
    payload: Dict[str, Any],
    *,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    url = f"http://{addr}/v1/conversations/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-agent-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"ConversationService/{method} failed: {exc}") from exc


def get_agent_conversation_run_state(
    conversation_id: str,
    *,
    timeout: float = 4.0,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    cfg = _agent_handoff_env(env)
    if not cfg or not conversation_id:
        return None
    addr, csrf, _ = cfg
    try:
        data = _agent_handoff_post(addr, csrf, "GetConversation", {"conversationId": conversation_id}, timeout=timeout)
    except RuntimeError:
        return None
    state = data.get("state") or {}
    if isinstance(state, dict) and state.get("runState"):
        return str(state.get("runState"))
    conv = data.get("conversation") or {}
    if isinstance(conv, dict) and conv.get("runState"):
        return str(conv.get("runState"))
    return None


def create_agent_conversation(
    *,
    title: str,
    prompt: str,
    tags: Optional[List[str]] = None,
    model: str = "gpt-6.3-astra",
    timeout: float = 10.0,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    cfg = _agent_handoff_env(env)
    if not cfg:
        raise RuntimeError("AGENT_HANDOFF_ADDRESS / AGENT_HANDOFF_TOKEN not configured in environment.")
    addr, csrf, proj = cfg
    payload: Dict[str, Any] = {
        "title": title,
        "model": model or "gpt-6.3-astra",
        "tags": list(tags or ["rua-health-handoff"]),
        "prompt": [{"text": prompt}],
    }
    if proj:
        payload["projectId"] = proj
    res = _agent_handoff_post(addr, csrf, "CreateConversation", payload, timeout=timeout)
    conv_obj = res.get("conversation") if isinstance(res.get("conversation"), dict) else res
    conv_id = str((conv_obj or {}).get("id") or "").strip()
    if not conv_id:
        raise RuntimeError(f"CreateConversation did not return a conversation id: {res}")
    return {
        "conversation_id": conv_id,
        "url": f"conversation://{conv_id}",
        "title": title,
        "model": payload["model"],
        "created_at": time.time(),
    }


class RobotHealthMonitor:
    """Continuous robot/connection health checker with safe automatic self-healing."""

    DEFAULT_CONFIG: Dict[str, Any] = {
        "interval_sec": 2.5,
        "auto_connect_session": True,
        "auto_reconnect_session": True,
        "auto_restart_streams": True,
        "auto_clear_transient_faults": True,
        "auto_restore_power": True,
        "auto_enable_arm": False,
        "auto_handoff_agent": True,
        "handoff_retry_threshold": 3,
        "handoff_cooldown_sec": 180.0,
        "handoff_model": "gpt-6.3-astra",
    }

    def __init__(
        self,
        sdk: RuaSdkClient,
        *,
        log_path: Optional[Path] = None,
    ) -> None:
        self._sdk = sdk
        self._log_path = log_path
        self._lock = threading.Lock()
        self._check_locks: Dict[str, threading.Lock] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._monitored_robots: List[str] = []
        self._configs: Dict[str, Dict[str, Any]] = {}
        self._snapshots: Dict[str, Dict[str, Any]] = {}
        self._events: Dict[str, List[Dict[str, Any]]] = {}
        self._autofix_counts: Dict[str, int] = {}
        self.watchdog_autofix = True
        self.studio_url: str = "http://127.0.0.1:8795/"
        self._last_camera_probe_at: Dict[str, float] = {}
        self._last_camera_results: Dict[str, Dict[str, Any]] = {}
        self._camera_signatures: Dict[str, Tuple[Tuple[str, bool], ...]] = {}
        self._camera_revisions: Dict[str, int] = {}
        self._last_notified_issue_keys: Dict[str, set] = {}
        self._unhealthy_streaks: Dict[str, int] = {}
        self._handoffs: Dict[str, Dict[str, Any]] = {}
        self._last_handoff_at: Dict[str, float] = {}
        self._escalating_robots: set = set()
        self._load_persisted_logs()

    def _load_persisted_logs(self) -> None:
        if not self._log_path or not self._log_path.is_file():
            return
        try:
            data = json.loads(self._log_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                events = data.get("events") or {}
                counts = data.get("autofix_counts") or {}
                configs = data.get("configs") or {}
                handoffs = data.get("handoffs") or {}
                if isinstance(events, dict):
                    for rid, items in events.items():
                        if isinstance(items, list):
                            self._events[str(rid)] = items[:120]
                if isinstance(counts, dict):
                    for rid, c in counts.items():
                        self._autofix_counts[str(rid)] = int(c)
                if isinstance(configs, dict):
                    for rid, cfg in configs.items():
                        if isinstance(cfg, dict):
                            merged = dict(self.DEFAULT_CONFIG)
                            merged.update(cfg)
                            self._configs[str(rid)] = merged
                if isinstance(handoffs, dict):
                    for rid, h in handoffs.items():
                        if isinstance(h, dict):
                            rid_s = str(rid)
                            self._handoffs[rid_s] = dict(h)
                            ts = h.get("ts")
                            if isinstance(ts, (int, float)):
                                self._last_handoff_at[rid_s] = float(ts)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            log.debug("Could not load persisted health logs: %s", exc)

    def _persist_logs_locked(self) -> None:
        if not self._log_path:
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": time.time(),
                "autofix_counts": self._autofix_counts,
                "configs": self._configs,
                "handoffs": self._handoffs,
                "events": {rid: items[:120] for rid, items in self._events.items()},
            }
            tmp_path = self._log_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(self._log_path)
        except OSError as exc:
            log.debug("Could not persist health logs: %s", exc)

    def _get_check_lock(self, robot_id: str) -> threading.Lock:
        with self._lock:
            lk = self._check_locks.get(robot_id)
            if lk is None:
                lk = threading.Lock()
                self._check_locks[robot_id] = lk
            return lk

    def get_config(self, robot_id: str) -> Dict[str, Any]:
        with self._lock:
            cfg = self._configs.get(robot_id)
            if cfg is None:
                cfg = dict(self.DEFAULT_CONFIG)
                self._configs[robot_id] = cfg
            return dict(cfg)

    def update_config(self, robot_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            cfg = self._configs.setdefault(robot_id, dict(self.DEFAULT_CONFIG))
            if "interval_sec" in patch:
                try:
                    val = float(patch["interval_sec"])
                    cfg["interval_sec"] = max(1.0, min(60.0, val))
                except (TypeError, ValueError):
                    pass
            for key in (
                "auto_connect_session",
                "auto_reconnect_session",
                "auto_restart_streams",
                "auto_clear_transient_faults",
                "auto_restore_power",
                "auto_enable_arm",
                "auto_handoff_agent",
            ):
                if key in patch:
                    cfg[key] = bool(patch[key])
            if "handoff_retry_threshold" in patch:
                try:
                    cfg["handoff_retry_threshold"] = max(1, min(20, int(patch["handoff_retry_threshold"])))
                except (TypeError, ValueError):
                    pass
            if "handoff_cooldown_sec" in patch:
                try:
                    cfg["handoff_cooldown_sec"] = max(15.0, min(3600.0, float(patch["handoff_cooldown_sec"])))
                except (TypeError, ValueError):
                    pass
            if "handoff_model" in patch:
                val = str(patch["handoff_model"] or "").strip()
                if val:
                    cfg["handoff_model"] = val
            self._persist_logs_locked()
            updated = dict(cfg)
        self.record_event(robot_id, "info", f"Updated auto-heal policy: {updated}")
        if updated.get("auto_connect_session"):
            self.trigger_immediate_check(robot_id)
        return updated

    def trigger_immediate_check(self, robot_id: str) -> None:
        self.ensure_monitored(robot_id)
        self._wake.set()

    def ensure_monitored(self, robot_id: str) -> None:
        if not robot_id:
            return
        with self._lock:
            if robot_id not in self._monitored_robots:
                self._monitored_robots.append(robot_id)
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._wake.clear()
                self._thread = threading.Thread(
                    target=self._monitor_loop,
                    name="rua-health-watchdog",
                    daemon=True,
                )
                self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def record_event(
        self,
        robot_id: str,
        kind: str,
        message: str,
        *,
        subsystem: Optional[str] = None,
        is_fix: bool = False,
    ) -> Dict[str, Any]:
        entry = {
            "id": str(uuid.uuid4())[:8],
            "ts": time.time(),
            "kind": kind,  # ok | fix | warn | error | info
            "subsystem": subsystem,
            "message": message,
        }
        with self._lock:
            items = self._events.setdefault(robot_id, [])
            items.insert(0, entry)
            if len(items) > 120:
                del items[120:]
            if is_fix:
                self._autofix_counts[robot_id] = self._autofix_counts.get(robot_id, 0) + 1
            self._persist_logs_locked()
        return entry

    def get_health_snapshot(self, robot_id: str) -> Dict[str, Any]:
        with self._lock:
            snap = self._snapshots.get(robot_id)
            events = list(self._events.get(robot_id, []))
            cfg = dict(self._configs.get(robot_id, self.DEFAULT_CONFIG))
            fix_count = self._autofix_counts.get(robot_id, 0)
            streak = int(self._unhealthy_streaks.get(robot_id, 0))
            last_handoff = dict(self._handoffs[robot_id]) if robot_id in self._handoffs else None
        handoff_info = {
            "unhealthy_streak": streak,
            "retry_threshold": int(cfg.get("handoff_retry_threshold", 3)),
            "cooldown_sec": float(cfg.get("handoff_cooldown_sec", 180.0)),
            "auto_handoff_agent": bool(cfg.get("auto_handoff_agent", True)),
            "agent_available": bool(_agent_handoff_env()),
            "last_handoff": last_handoff,
        }
        if snap is None:
            return {
                "robot_id": robot_id,
                "overall_status": "unknown",
                "summary": "Initializing health checks…",
                "checked_at": None,
                "duration_ms": None,
                "autofix_count": fix_count,
                "config": cfg,
                "checks": {},
                "issues": [],
                "fixes_applied": [],
                "events": events[:40],
                "handoff": handoff_info,
                "watchdog_running": bool(self._thread and self._thread.is_alive()),
            }
        out = dict(snap)
        out["config"] = cfg
        out["autofix_count"] = fix_count
        out["events"] = events[:40]
        out["handoff"] = handoff_info
        out["watchdog_running"] = bool(self._thread and self._thread.is_alive())
        return out

    def _build_handoff_prompt(
        self,
        robot_id: str,
        snap: Dict[str, Any],
        *,
        reason: str,
        trigger: str,
        streak: int,
        threshold: int,
    ) -> Tuple[str, str]:
        alias = robot_id
        for r in snap.get("robots") or []:
            if isinstance(r, dict) and r.get("id") == robot_id and r.get("alias"):
                alias = str(r.get("alias"))
                break
        title = f"RUA Robot Health Handoff: {alias} ({snap.get('overall_status', 'error')})"
        checks = snap.get("checks") or {}
        check_lines = []
        for k in ("api_auth", "controller", "arm", "session", "telemetry_stream", "cameras"):
            item = checks.get(k)
            if isinstance(item, dict):
                check_lines.append(f"- {k} [{item.get('status', 'unknown')}]: {item.get('detail', '--')}")
        issues = snap.get("issues") or []
        issue_lines = [f"- {m}" for m in issues] if issues else ["- None listed"]
        event_lines = []
        for ev in (snap.get("events") or [])[:12]:
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ev.get("ts") or time.time()))
            event_lines.append(f"- [{ts_str}] ({ev.get('kind')}) {ev.get('message')}")
        repo_root = str(Path(__file__).resolve().parent)
        studio = self.studio_url.rstrip("/")
        prompt = (
            f"Automated RUA Robot Health Watchdog Escalation ({trigger})\n\n"
            f"The continuous health polling watchdog tried {streak} consecutive health checks / auto-fix retries "
            f"(threshold={threshold}) on robot `{alias}` (`{robot_id}`), and the connection/subsystem error persisted.\n\n"
            f"Escalation Reason: {reason}\n"
            f"Overall Status: {snap.get('overall_status')}\n"
            f"Summary: {snap.get('summary')}\n"
            f"Workspace: {repo_root}\n"
            f"RUA Studio URL: {studio}\n\n"
            f"Current Subsystem Checks:\n" + "\n".join(check_lines) + "\n\n"
            f"Current Issues:\n" + "\n".join(issue_lines) + "\n\n"
            f"Recent Health Log Events:\n" + ("\n".join(event_lines) if event_lines else "- None") + "\n\n"
            "Instructions:\n"
            f"1. Inspect live status with `curl -s {studio}/api/robots/{robot_id}/health` and/or `bash scripts/check_robot.sh` in `{repo_root}`.\n"
            "2. Diagnose whether this is an upstream RUA host/cloud interruption, expired auth, stalled relay/server, or arm/controller fault.\n"
            "3. Fix safe software, auth, session, or stream issues if possible and verify health returns to `ok`.\n"
            f"4. Log your findings and resolution back into RUA Studio via `POST {studio}/api/robots/{robot_id}/health/note` "
            'with JSON `{"kind": "info", "message": "..."}`.\n'
            "5. SAFETY: Do NOT move the robot joints arbitrarily, do NOT approve `recovery_approval_required`, and do NOT bypass physical interlocks without explicit user approval."
        )
        return title, prompt

    def escalate_to_agent(
        self,
        robot_id: str,
        *,
        reason: Optional[str] = None,
        trigger: str = "manual",
        force: bool = True,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.ensure_monitored(robot_id)
        snap = snapshot or self.get_health_snapshot(robot_id)
        if snap.get("checked_at") is None:
            snap = self.run_check(robot_id, auto_fix=False, probe_camera=False, trigger="escalation")
        cfg = self.get_config(robot_id)
        now = time.time()

        with self._lock:
            if not force and robot_id in self._escalating_robots:
                return {"escalated": False, "skipped_reason": "in_progress", "health": self.get_health_snapshot(robot_id)}
            last_ts = float(self._last_handoff_at.get(robot_id, 0.0))
            cooldown = float(cfg.get("handoff_cooldown_sec", 180.0))
            if not force and (now - last_ts) < cooldown:
                return {
                    "escalated": False,
                    "skipped_reason": "cooldown",
                    "retry_in_sec": round(cooldown - (now - last_ts), 1),
                }
            prev = self._handoffs.get(robot_id) or {}
            prev_cid = str(prev.get("conversation_id") or "")
            streak = int(self._unhealthy_streaks.get(robot_id, 0))
            self._escalating_robots.add(robot_id)

        try:
            if not force and prev_cid:
                run_state = get_agent_conversation_run_state(prev_cid)
                if run_state and "RUNNING" in run_state.upper():
                    return {
                        "escalated": False,
                        "skipped_reason": "active_thread",
                        "conversation_id": prev_cid,
                    }

            threshold = int(cfg.get("handoff_retry_threshold", 3))
            issues = snap.get("issues") or []
            effective_reason = str(reason or (issues[0] if issues else snap.get("summary") or "Persistent unhealthy state"))
            title, prompt = self._build_handoff_prompt(
                robot_id,
                snap,
                reason=effective_reason,
                trigger=trigger,
                streak=streak,
                threshold=threshold,
            )
            model = str(cfg.get("handoff_model") or "gpt-6.3-astra")
            try:
                created = create_agent_conversation(title=title, prompt=prompt, model=model)
            except RuntimeError as exc:
                err_msg = str(exc)
                handoff_record = {
                    "conversation_id": None,
                    "url": None,
                    "title": title,
                    "trigger": trigger,
                    "reason": effective_reason,
                    "ts": now,
                    "status": "failed",
                    "error": err_msg,
                }
                with self._lock:
                    self._handoffs[robot_id] = handoff_record
                    self._last_handoff_at[robot_id] = now
                    self._persist_logs_locked()
                self.record_event(robot_id, "error", f"Agent handoff failed: {err_msg}", subsystem="handoff")
                out_snap = self.get_health_snapshot(robot_id)
                self._sdk.get_relay(robot_id)._broadcast({"type": "health", "health": out_snap})
                return {"escalated": False, "error": err_msg, "handoff": handoff_record, "health": out_snap}

            conv_id = created["conversation_id"]
            handoff_record = {
                "conversation_id": conv_id,
                "url": created["url"],
                "title": title,
                "model": created["model"],
                "trigger": trigger,
                "reason": effective_reason,
                "ts": created["created_at"],
                "status": "dispatched",
                "error": None,
            }
            with self._lock:
                self._handoffs[robot_id] = handoff_record
                self._last_handoff_at[robot_id] = created["created_at"]
                self._persist_logs_locked()
            self.record_event(
                robot_id,
                "warn",
                f"Handed over to agent ({conv_id[:8]}) after {streak} checks: {effective_reason}",
                subsystem="handoff",
            )
            out_snap = self.get_health_snapshot(robot_id)
            self._sdk.get_relay(robot_id)._broadcast({"type": "health", "health": out_snap})
            return {"escalated": True, "handoff": handoff_record, "health": out_snap}
        finally:
            with self._lock:
                self._escalating_robots.discard(robot_id)

    def _maybe_auto_escalate(self, robot_id: str, snap: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self.watchdog_autofix:
            return None
        cfg = self.get_config(robot_id)
        if not cfg.get("auto_handoff_agent", True):
            return None
        if snap.get("overall_status") != "error":
            return None
        streak = int((snap.get("handoff") or {}).get("unhealthy_streak", 0))
        threshold = int(cfg.get("handoff_retry_threshold", 3))
        if streak < threshold:
            return None
        issues = snap.get("issues") or []
        reason = issues[0] if issues else snap.get("summary") or "Persistent unhealthy state"
        res = self.escalate_to_agent(
            robot_id,
            reason=str(reason),
            trigger="watchdog_retry_exhausted",
            force=False,
            snapshot=snap,
        )
        return res if res.get("escalated") or res.get("error") else None

    def tick_robot(self, robot_id: str) -> Dict[str, Any]:
        snap = self.run_check(robot_id, auto_fix=self.watchdog_autofix, probe_camera=False, trigger="watchdog")
        esc = self._maybe_auto_escalate(robot_id, snap)
        if esc and esc.get("health"):
            snap = esc["health"]
        return snap

    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            with self._lock:
                robots = list(self._monitored_robots)
            wait_sec = 2.5
            for rid in robots:
                if self._stop.is_set():
                    break
                cfg = self.get_config(rid)
                wait_sec = min(wait_sec, float(cfg.get("interval_sec", 2.5)))
                try:
                    snap = self.tick_robot(rid)
                    sess = (snap.get("checks") or {}).get("session") or {}
                    ctrl = (snap.get("checks") or {}).get("controller") or {}
                    want_session = bool(cfg.get("auto_connect_session", True) or cfg.get("auto_reconnect_session", True))
                    manual_off = bool(self._sdk.get_desired_session_info(rid).get("manual_disconnect"))
                    if self.watchdog_autofix and want_session and not manual_off and (not sess.get("connected") or ctrl.get("readiness") == "offline"):
                        # Fast recovery cadence during transient controller blips so reconnect happens immediately
                        wait_sec = min(wait_sec, 0.75)
                except Exception as exc:
                    log.debug("Health monitor tick error for %s: %s", rid, exc)
            self._wake.wait(max(0.5, wait_sec))

    def run_check(
        self,
        robot_id: str,
        *,
        auto_fix: bool = True,
        probe_camera: bool = False,
        trigger: str = "manual",
    ) -> Dict[str, Any]:
        self.ensure_monitored(robot_id)
        check_lock = self._get_check_lock(robot_id)
        with check_lock:
            return self._run_check_locked(
                robot_id,
                auto_fix=auto_fix,
                probe_camera=probe_camera,
                trigger=trigger,
            )

    def _run_check_locked(
        self,
        robot_id: str,
        *,
        auto_fix: bool,
        probe_camera: bool,
        trigger: str,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        now = time.time()
        cfg = self.get_config(robot_id)
        checks: Dict[str, Dict[str, Any]] = {}
        issues: List[str] = []
        fixes_applied: List[str] = []
        issue_keys: set = set()

        def _add_issue(key: str, text: str) -> None:
            issues.append(text)
            issue_keys.add(key)

        def _record_fix(subsystem: str, text: str) -> None:
            fixes_applied.append(text)
            self.record_event(robot_id, "fix", text, subsystem=subsystem, is_fix=True)

        # 1. RUA Cloud API & Auth check
        robots: List[Dict[str, Any]] = []
        robot_summary: Optional[Dict[str, Any]] = None
        api_error: Optional[str] = None
        api_t0 = time.monotonic()
        try:
            robots = self._sdk.list_robots()
            robot_summary = next((r for r in robots if r.get("id") == robot_id), None)
        except RuaApiError as exc:
            api_error = exc.message
        api_latency_ms = round((time.monotonic() - api_t0) * 1000, 1)

        auth_info = self._sdk.auth.status_summary()
        expires_in = auth_info.get("token_expires_in_sec")
        if auth_info.get("mode") == "rua_cli_session" and (
            not auth_info.get("token_cached")
            or auth_info.get("last_error")
            or (expires_in is not None and expires_in < TOKEN_REFRESH_MARGIN_SECONDS)
        ):
            if auto_fix:
                try:
                    self._sdk.auth.get_token(force_refresh=True)
                    auth_info = self._sdk.auth.status_summary()
                    _record_fix("api_auth", "Refreshed RUA Cloud OAuth bearer token")
                    if api_error:
                        api_error = None
                        robots = self._sdk.list_robots()
                        robot_summary = next((r for r in robots if r.get("id") == robot_id), None)
                except RuaApiError as exc:
                    auth_info = self._sdk.auth.status_summary()
                    _add_issue("auth_error", f"Auth token refresh failed: {exc.message}")

        if api_error:
            checks["api_auth"] = {
                "status": "error",
                "label": "RUA API & Auth",
                "detail": f"API unreachable: {api_error}",
                "latency_ms": api_latency_ms,
                "auth_mode": auth_info.get("mode"),
            }
            _add_issue("api_unreachable", f"RUA API error: {api_error}")
        else:
            checks["api_auth"] = {
                "status": "ok",
                "label": "RUA API & Auth",
                "detail": f"{auth_info.get('mode')} · {api_latency_ms} ms",
                "latency_ms": api_latency_ms,
                "auth_mode": auth_info.get("mode"),
                "token_expires_in_sec": auth_info.get("token_expires_in_sec"),
            }

        # 2. Robot Readiness, Controller & Instance ID sync
        readiness = (robot_summary or {}).get("readiness") or ("unknown" if not api_error else "unreachable")
        state: Optional[Dict[str, Any]] = None
        prefix = self._sdk._robot_prefix(robot_id)

        if not api_error:
            try:
                state = self._sdk.request_json(f"{prefix}/state")
            except RuaApiError as exc:
                _add_issue("state_error", f"State fetch failed: {exc.message}")

            try:
                inst_obj = self._sdk.request_json(f"{prefix}/instance")
                live_inst = str((inst_obj or {}).get("id") or "")
                with self._sdk._instance_lock:
                    cached_inst = self._sdk._instance_cache.get(robot_id)
                relay_inst = self._sdk.get_relay(robot_id).snapshot_status().get("server_instance_id")
                if live_inst and ((cached_inst and cached_inst != live_inst) or (relay_inst and relay_inst != live_inst)):
                    if auto_fix:
                        self._sdk._update_instance_cache(robot_id, live_inst)
                        self._sdk.get_relay(robot_id).set_server_instance_id(live_inst)
                        _record_fix("controller", f"Synced updated server_instance_id ({live_inst[:8]})")
                    else:
                        _add_issue("instance_stale", "Cached server_instance_id differs from live controller")
                elif live_inst:
                    self._sdk._update_instance_cache(robot_id, live_inst)
            except RuaApiError as exc:
                if readiness != "offline":
                    _add_issue("instance_error", f"Instance check failed: {exc.message}")

        sum_arms = (robot_summary or {}).get("arms") or []
        fb_fresh = all(bool(a.get("feedback_fresh")) for a in sum_arms) if sum_arms else False
        fb_ages = [a.get("feedback_age_ms") for a in sum_arms if a.get("feedback_age_ms") is not None]
        fb_age_text = f"{max(fb_ages)} ms" if fb_ages else "n/a"

        if api_error:
            ctrl_status = "error"
            ctrl_detail = "Waiting for RUA API"
        elif readiness == "offline":
            ctrl_status = "error"
            ctrl_detail = "Controller offline — waiting for robot reconnect"
            _add_issue("controller_offline", "Robot controller is offline")
        elif not fb_fresh:
            ctrl_status = "warn"
            ctrl_detail = f"Readiness {readiness} · feedback stale ({fb_age_text})"
            _add_issue("feedback_stale", "Arm feedback not fresh")
        else:
            ctrl_status = "ok"
            ctrl_detail = f"{readiness} · feedback {fb_age_text}"

        checks["controller"] = {
            "status": ctrl_status,
            "label": "Controller & Feedback",
            "detail": ctrl_detail,
            "readiness": readiness,
            "feedback_fresh": fb_fresh,
            "feedback_age_ms": max(fb_ages) if fb_ages else None,
        }

        # 3. Session & Keepalive Connection (check & auto-reconnect BEFORE arm fault clearing!)
        held = self._sdk.get_held_session_info(robot_id)
        desired = self._sdk.get_desired_session_info(robot_id)
        server_session = None
        if not api_error:
            try:
                server_session = self._sdk.request_json(f"{prefix}/session")
            except RuaApiError:
                server_session = None

        if held and not held.get("connected"):
            if auto_fix and cfg.get("auto_reconnect_session", True):
                with self._sdk._sessions_lock:
                    dead = self._sdk._sessions.pop(robot_id, None)
                if dead:
                    dead.stop_event.set()
                _record_fix("session", "Cleaned up stale disconnected session handle")
                held = None

        conn_id = self._sdk.get_connection_id(robot_id)
        manual_disconnect = bool(desired.get("manual_disconnect"))
        want_connected = bool(desired.get("desired")) or (self.watchdog_autofix and bool(cfg.get("auto_connect_session", True)))
        should_connect = (
            not conn_id
            and not manual_disconnect
            and want_connected
            and readiness != "offline"
            and not api_error
        )
        can_autofix_session = bool(cfg.get("auto_reconnect_session", True) or cfg.get("auto_connect_session", True))
        if should_connect and auto_fix and can_autofix_session:
            try:
                record_flag = desired.get("record")
                if record_flag is None:
                    try:
                        cap = self._sdk.request_json(f"{prefix}/capabilities")
                        record_flag = bool((cap or {}).get("recording_required", True) or (cap or {}).get("recording", True))
                    except RuaApiError:
                        record_flag = True
                was_dropped = bool(desired.get("desired"))
                reconn = self._sdk.connect_session(
                    robot_id,
                    client_name=desired.get("client_name"),
                    record=bool(record_flag),
                )
                conn_id = reconn.get("connection_id")
                held = self._sdk.get_held_session_info(robot_id)
                if reconn.get("session"):
                    self._sdk.get_relay(robot_id)._broadcast(
                        {"type": "session", "session": reconn["session"], "auto_connected": True}
                    )
                verb = "Reconnected dropped" if was_dropped else "Auto-connected"
                _record_fix("session", f"{verb} RUA session ({str(conn_id)[:8]})")
            except RuaApiError as exc:
                _add_issue("session_reconnect_failed", f"Session connect failed: {exc.message}")

        if conn_id and held:
            sess_err = held.get("last_error")
            if sess_err:
                sess_status = "warn"
                sess_detail = f"Keepalive warning: {sess_err}"
                _add_issue("keepalive_warn", sess_detail)
            else:
                sess_status = "ok"
                sess_detail = f"Keepalive active ({conn_id[:8]})"
        elif manual_disconnect:
            clients = (server_session or {}).get("clients") or []
            active_clients = [c for c in clients if not c.get("disconnected_unix_nano")]
            sess_status = "ok"
            sess_detail = (
                f"Disconnected by user ({len(active_clients)} external)"
                if active_clients
                else "Disconnected by user"
            )
        elif want_connected:
            sess_status = "error" if readiness != "offline" else "warn"
            reason = desired.get("last_disconnect_reason") or "connecting"
            sess_detail = f"Reconnecting ({reason})…"
            _add_issue("session_dropped", f"RUA session reconnecting ({reason})")
        else:
            clients = (server_session or {}).get("clients") or []
            active_clients = [c for c in clients if not c.get("disconnected_unix_nano")]
            sess_status = "ok"
            sess_detail = (
                f"Standby ({len(active_clients)} external client)"
                if active_clients
                else "Standby (no local session)"
            )

        checks["session"] = {
            "status": sess_status,
            "label": "Session Keepalive",
            "detail": sess_detail,
            "connected": bool(conn_id),
            "connection_id": conn_id,
            "manual_disconnect": manual_disconnect,
        }

        # 4. Arm Safety, Faults, Interlocks & Motor Load
        arm_status = "ok"
        arm_details: List[str] = []
        arms_list = (state or {}).get("arms") or []
        if not arms_list:
            arm_status = "warn" if not api_error else "error"
            arm_details.append("No arm telemetry")
        else:
            for arm in arms_list:
                aname = str(arm.get("arm") or "arm")
                mode = str(arm.get("mode") or "unknown")
                fault = arm.get("fault")
                trip = arm.get("active_trip")
                rec_issue = arm.get("recovery_issue")
                interlocks = arm.get("interlocks") or []
                efforts = [abs(float(x)) for x in (arm.get("measured_joint_efforts") or [])]
                peak_effort = round(max(efforts), 1) if efforts else 0.0

                if mode in ("holding", "moving") and self._sdk.get_desired_power(robot_id, aname) is None:
                    self._sdk.set_desired_power(robot_id, aname, True)

                want_power_restore = bool(
                    cfg.get("auto_enable_arm", False)
                    or (cfg.get("auto_restore_power", True) and self._sdk.get_desired_power(robot_id, aname) is True)
                )

                needs_recovery_approval = any(
                    isinstance(il, dict) and il.get("kind") == "recovery_approval_required"
                    for il in interlocks
                )

                if needs_recovery_approval or trip or rec_issue:
                    arm_status = "error"
                    msg = (rec_issue or {}).get("detail") if isinstance(rec_issue, dict) else None
                    detail_txt = trip or msg or "recovery approval required"
                    arm_details.append(f"{aname}: {mode} ({detail_txt})")
                    _add_issue(f"arm_recovery_{aname}", f"{aname} requires physical check: {detail_txt}")
                elif mode == "faulted" or fault:
                    can_auto_clear = (
                        auto_fix
                        and cfg.get("auto_clear_transient_faults", True)
                        and _is_safe_transient_fault(arm)
                        and fb_fresh
                        and readiness != "offline"
                    )
                    cleared = False
                    if can_auto_clear:
                        opened_temp = False
                        try:
                            if not self._sdk.get_connection_id(robot_id) and trigger == "manual_autofix":
                                cap = self._sdk.request_json(f"{prefix}/capabilities")
                                self._sdk.connect_session(
                                    robot_id,
                                    record=bool((cap or {}).get("recording_required", True)),
                                )
                                opened_temp = True
                            if self._sdk.get_connection_id(robot_id):
                                res = self._sdk.send_control_command(
                                    robot_id,
                                    arm=aname,
                                    command={"kind": "clear_fault"},
                                    expected_revision=arm.get("revision"),
                                )
                                if isinstance(res, dict) and res.get("status") != "refused":
                                    cleared = True
                                    _record_fix("arm", f"Cleared transient fault on {aname}: {fault or mode}")
                                    mode = "disabled"
                                    fault = None
                                    if want_power_restore:
                                        st2 = self._sdk.request_json(f"{prefix}/state")
                                        arm2 = next((a for a in (st2.get("arms") or []) if a.get("arm") == aname), None)
                                        en_res = self._sdk.send_control_command(
                                            robot_id,
                                            arm=aname,
                                            command={"kind": "enable"},
                                            expected_revision=(arm2 or {}).get("revision"),
                                        )
                                        if isinstance(en_res, dict) and en_res.get("status") != "refused":
                                            _record_fix("arm", f"Restored holding power on {aname} after fault clear")
                                            mode = "holding"
                        except RuaApiError as exc:
                            _add_issue(f"clear_fault_err_{aname}", f"Auto clear_fault failed on {aname}: {exc.message}")
                        finally:
                            if opened_temp:
                                try:
                                    self._sdk.disconnect_session(robot_id)
                                except RuaApiError:
                                    pass

                    if not cleared:
                        arm_status = "error"
                        arm_details.append(f"{aname}: faulted ({fault or 'unknown'})")
                        _add_issue(f"arm_fault_{aname}", f"{aname} faulted: {fault or 'unknown'}")
                    else:
                        arm_details.append(f"{aname}: {mode} (fault cleared)")
                elif mode in ("disabled", "reconnected") and auto_fix and want_power_restore and self._sdk.get_connection_id(robot_id) and readiness != "offline":
                    try:
                        en_res = self._sdk.send_control_command(
                            robot_id,
                            arm=aname,
                            command={"kind": "enable"},
                            expected_revision=arm.get("revision"),
                        )
                        if isinstance(en_res, dict) and en_res.get("status") != "refused":
                            _record_fix("arm", f"Restored holding power on {aname} from {mode}")
                            mode = "holding"
                    except RuaApiError as exc:
                        _add_issue(f"auto_enable_err_{aname}", f"Auto-enable failed on {aname}: {exc.message}")
                    arm_details.append(f"{aname}: {mode} · load {peak_effort}%")
                else:
                    if peak_effort >= 90.0:
                        arm_status = "error"
                        _add_issue(f"arm_overload_{aname}", f"{aname} motor load critical ({peak_effort}%)")
                    elif peak_effort >= 75.0 and arm_status == "ok":
                        arm_status = "warn"
                        _add_issue(f"arm_high_load_{aname}", f"{aname} motor load high ({peak_effort}%)")
                    elif mode == "disconnected":
                        arm_status = "error"
                        _add_issue(f"arm_disconnected_{aname}", f"{aname} disconnected")
                    arm_details.append(f"{aname}: {mode} · peak load {peak_effort}%")

        checks["arm"] = {
            "status": arm_status,
            "label": "Arm & Servos",
            "detail": " | ".join(arm_details),
        }

        # 5. Telemetry SSE Stream Relay
        relay = self._sdk.get_relay(robot_id)
        relay_snap = relay.snapshot_status()
        last_state_at = relay_snap.get("last_state_at")
        state_age = max(0.0, round(time.time() - last_state_at, 1)) if last_state_at else None
        stream_stale = (
            not relay_snap.get("thread_alive")
            or (
                readiness != "offline"
                and not api_error
                and (
                    not relay_snap.get("connected")
                    or (state_age is not None and state_age > 12.0)
                )
            )
        )
        if stream_stale and auto_fix and cfg.get("auto_restart_streams", True):
            relay.restart()
            _record_fix("telemetry_stream", "Restarted stalled/disconnected SSE telemetry stream")
            relay_snap = relay.snapshot_status()

        if relay_snap.get("connected"):
            stream_status = "ok"
            age_txt = f"{state_age}s ago" if state_age is not None else "connected"
            stream_detail = f"Live ({relay_snap.get('frames_received', 0)} frames · {age_txt})"
        elif readiness == "offline":
            stream_status = "warn"
            stream_detail = "Idle (robot offline)"
        else:
            stream_status = "warn" if relay_snap.get("thread_alive") else "error"
            stream_detail = relay_snap.get("error") or "Reconnecting…"
            _add_issue("sse_disconnected", f"Telemetry SSE: {stream_detail}")

        checks["telemetry_stream"] = {
            "status": stream_status,
            "label": "Telemetry Stream",
            "detail": stream_detail,
            "connected": bool(relay_snap.get("connected")),
            "frames_received": relay_snap.get("frames_received", 0),
            "state_age_sec": state_age,
        }

        # 6. Cameras & Media Pipeline
        cam_status = "ok"
        cam_detail = "No cameras configured"
        cams: List[Dict[str, Any]] = []
        if not api_error:
            try:
                cams = self._sdk.list_cameras(robot_id) or []
            except RuaApiError as exc:
                cams = []
                cam_status = "warn"
                cam_detail = f"Camera list error: {exc.message}"
                _add_issue("camera_list_err", cam_detail)

            sig = tuple(sorted((str(c.get("name") or ""), bool(c.get("available"))) for c in cams if c.get("name")))
            prev_sig = self._camera_signatures.get(robot_id)
            if sig != prev_sig:
                self._camera_signatures[robot_id] = sig
                self._camera_revisions[robot_id] = self._camera_revisions.get(robot_id, 0) + 1

            if cams:
                unavail = [c.get("name") for c in cams if not c.get("available")]
                last_probe = self._last_camera_probe_at.get(robot_id, 0.0)
                if probe_camera or (now - last_probe >= 12.0):
                    self._last_camera_probe_at[robot_id] = now
                    probe_map: Dict[str, Any] = {}
                    for c in cams:
                        cname = c.get("name")
                        if not cname:
                            continue
                        try:
                            jpg, _ = self._sdk.get_camera_jpeg(robot_id, cname)
                            ok_jpg = len(jpg) > 100 and jpg[:2] == b"\xff\xd8"
                            probe_map[cname] = {"ok": ok_jpg, "bytes": len(jpg), "error": None if ok_jpg else "Invalid JPEG"}
                        except RuaApiError as exc:
                            probe_map[cname] = {"ok": False, "bytes": 0, "error": exc.message}
                    self._last_camera_results[robot_id] = probe_map

                probe_res = self._last_camera_results.get(robot_id, {})
                failed_probes = {k: v for k, v in probe_res.items() if not v.get("ok")}
                if unavail or failed_probes:
                    cam_status = "warn"
                    parts = []
                    if unavail:
                        parts.append(f"unavailable: {', '.join(str(x) for x in unavail)}")
                    if failed_probes:
                        parts.append(
                            ", ".join(f"{k}: {v.get('error')}" for k, v in failed_probes.items())
                        )
                    cam_detail = "; ".join(parts)
                    _add_issue("camera_degraded", f"Camera warning ({cam_detail})")
                else:
                    bytes_info = ", ".join(
                        f"{k} ({round(v.get('bytes', 0) / 1024, 1)} KB)"
                        for k, v in probe_res.items()
                    )
                    cam_detail = (
                        f"{len(cams)} ready" + (f" · {bytes_info}" if bytes_info else "")
                    )
        else:
            cam_status = "error"
            cam_detail = "API unreachable"

        checks["cameras"] = {
            "status": cam_status,
            "label": "Cameras & Media",
            "detail": cam_detail,
            "cameras": cams,
            "cameras_revision": self._camera_revisions.get(robot_id, 0),
        }

        # Overall status & event deduplication
        statuses = [c["status"] for c in checks.values()]
        if "error" in statuses:
            overall = "error"
        elif "warn" in statuses:
            overall = "warn"
        else:
            overall = "ok"

        prev_keys = self._last_notified_issue_keys.get(robot_id, set())
        new_keys = issue_keys - prev_keys
        resolved_keys = prev_keys - issue_keys
        self._last_notified_issue_keys[robot_id] = set(issue_keys)

        if new_keys:
            for msg in issues:
                self.record_event(robot_id, "error" if overall == "error" else "warn", msg)
        elif resolved_keys and not issues and not fixes_applied:
            self.record_event(robot_id, "ok", "All connections and robot subsystems healthy.")
        elif trigger in ("manual", "manual_autofix") and not issues and not fixes_applied:
            self.record_event(robot_id, "ok", "Health check passed: all connections and robot subsystems healthy.")

        if fixes_applied:
            summary = f"Auto-fixed {len(fixes_applied)} issue(s): {fixes_applied[0]}"
        elif issues:
            summary = issues[0]
        else:
            summary = "All robot subsystems & connections healthy"

        duration_ms = round((time.monotonic() - t0) * 1000, 1)
        compact_robots = [
            {
                "id": r.get("id"),
                "alias": r.get("alias"),
                "location_name": r.get("location_name"),
                "readiness": r.get("readiness"),
            }
            for r in robots
        ]
        snapshot_core = {
            "robot_id": robot_id,
            "overall_status": overall,
            "summary": summary,
            "checked_at": now,
            "duration_ms": duration_ms,
            "checks": checks,
            "issues": issues,
            "fixes_applied": fixes_applied,
            "robots": compact_robots,
        }
        with self._lock:
            self._snapshots[robot_id] = snapshot_core
            if overall == "error":
                self._unhealthy_streaks[robot_id] = int(self._unhealthy_streaks.get(robot_id, 0)) + 1
            else:
                self._unhealthy_streaks[robot_id] = 0

        full_snap = self.get_health_snapshot(robot_id)
        if trigger != "bootstrap":
            self._sdk.get_relay(robot_id)._broadcast({"type": "health", "health": full_snap})
        return full_snap
