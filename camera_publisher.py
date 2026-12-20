"""Isolated HTTPS hosting, QR invite rewriting, and publisher clock-report store.

Security boundaries:
- The dedicated HTTPS server exposes ONLY the static timestamp-enabled browser
  camera publisher (`/cam/`), the vendored `livekit-client` 2.26.3 bundle,
  the public local CA cert (`/cam/ca.crt`), `/cam/api/time`, and the
  HMAC/key-scoped diagnostic `/cam/api/clock-report`.
- It NEVER exposes robot control, planner, telemetry, RUA auth, or
  `/api/robots/*` endpoints. Studio's main control server remains on 127.0.0.1.
- LiveKit publishing tokens stay strictly inside URL fragments (`#url=...&token=...`),
  are never logged, and are never persisted to disk.
"""

from __future__ import annotations

import base64
from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple
import urllib.parse

from clock_sync import UtcClockService, format_sgt_ns

log = logging.getLogger("rua_publisher")

ROOT_DIR = Path(__file__).resolve().parent
CAM_DIR = ROOT_DIR / "static" / "cam"
VENDOR_DIR = ROOT_DIR / "static" / "vendor" / "livekit-2.26.3"
DEFAULT_TLS_DIR = ROOT_DIR / ".tls"

CAM_ALLOWLIST: Dict[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "livekit-url.js": "application/javascript; charset=utf-8",
    "room-connection.js": "application/javascript; charset=utf-8",
    "phone-orientation.js": "application/javascript; charset=utf-8",
    "phone-lenses.js": "application/javascript; charset=utf-8",
    "phone-errors.js": "application/javascript; charset=utf-8",
    "phone-camera-session.js": "application/javascript; charset=utf-8",
    "clock-sync.js": "application/javascript; charset=utf-8",
    "fm-synced.worker.js": "application/javascript; charset=utf-8",
    "hebbian-logo.svg": "image/svg+xml",
    "LICENSE": "text/plain; charset=utf-8",
    "UPSTREAM.md": "text/markdown; charset=utf-8",
}

VENDOR_ALLOWLIST: Dict[str, str] = {
    "livekit-client.umd.js": "application/javascript; charset=utf-8",
    "livekit-client.fm.worker.js": "application/javascript; charset=utf-8",
    "LICENSE": "text/plain; charset=utf-8",
}

PUBLISHER_CSP = (
    "default-src 'self'; "
    "connect-src 'self' https: wss: http://localhost:* ws://localhost:* "
    "http://127.0.0.1:* ws://127.0.0.1:*; "
    "img-src 'self' data:; "
    "media-src 'self' blob: mediastream:; "
    "worker-src 'self'; "
    "style-src 'self'; "
    "script-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

PUBLISHER_SECURITY_HEADERS: Dict[str, str] = {
    "Content-Security-Policy": PUBLISHER_CSP,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=()",
    "Cross-Origin-Resource-Policy": "same-origin",
}

ALLOWED_BASES = {
    "browser_capture_time",
    "browser_post_encode",
    "browser_canvas_encode",
    "none",
}
ALLOWED_TRANSFORMS = {
    "RTCRtpScriptTransform",
    "createEncodedStreams",
    "unsupported",
    "unknown",
}
ALLOWED_ORIENTATIONS = {"automatic", "0", "90", "180", "270"}
ALLOWED_STATES = {"idle", "starting", "streaming", "reconnecting", "stalled", "stopped", "error"}
ALLOWED_CLOCK_MODES = {"utc_sntp", "studio_host", "unsynced", "syncing"}
REPORT_FRESH_S = 20.0
MAX_REPORT_BYTES = 4096


def detect_lan_ips() -> List[str]:
    """Return non-loopback, non-link-local IPv4 addresses on this host."""
    found: List[str] = []

    def _add(raw: str) -> None:
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return
        if addr.version != 4 or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            return
        s = str(addr)
        if s not in found:
            found.append(s)

    # Primary outbound interface (no packets transmitted for UDP connect).
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            _add(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass

    # Secondary interfaces via ifconfig (macOS/BSD) or hostname resolution.
    ifconfig = shutil.which("ifconfig")
    if ifconfig:
        try:
            out = subprocess.check_output([ifconfig], text=True, timeout=2, stderr=subprocess.DEVNULL)
            for match in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", out):
                _add(match.group(1))
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    return found


@dataclass(frozen=True)
class TlsBundle:
    cert_path: Path
    key_path: Path
    ca_cert_path: Optional[Path]
    mode: str  # "local_ca" | "custom"
    fingerprint_sha256: str
    ca_fingerprint_sha256: Optional[str]
    sans: Tuple[str, ...]


def _cert_fingerprint(cert_path: Path) -> str:
    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="ascii"))
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _cert_valid_for_days(openssl_bin: str, cert_path: Path, days: int) -> bool:
    try:
        res = subprocess.run(
            [openssl_bin, "x509", "-checkend", str(days * 86400), "-noout", "-in", str(cert_path)],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_tls_certificates(
    tls_dir: Path = DEFAULT_TLS_DIR,
    *,
    extra_ips: Sequence[str] = (),
    extra_hosts: Sequence[str] = (),
    cert_path: Optional[Path] = None,
    key_path: Optional[Path] = None,
) -> TlsBundle:
    """Load user-supplied TLS certs or generate a local CA + 90-day SAN leaf cert."""
    if cert_path or key_path:
        if not (cert_path and key_path and cert_path.is_file() and key_path.is_file()):
            raise ValueError("Both --publisher-cert and --publisher-key must point to existing files.")
        return TlsBundle(
            cert_path=cert_path.resolve(),
            key_path=key_path.resolve(),
            ca_cert_path=None,
            mode="custom",
            fingerprint_sha256=_cert_fingerprint(cert_path),
            ca_fingerprint_sha256=None,
            sans=(),
        )

    openssl_bin = shutil.which("openssl") or "/usr/bin/openssl"
    if not Path(openssl_bin).is_file():
        raise RuntimeError("openssl is required to generate HTTPS certificates for the camera publisher.")

    tls_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(tls_dir, 0o700)

    ips: List[str] = ["127.0.0.1"]
    for raw in extra_ips:
        try:
            addr = str(ipaddress.ip_address(raw))
        except ValueError:
            continue
        if addr not in ips:
            ips.append(addr)

    hosts: List[str] = ["localhost"]
    for raw in extra_hosts:
        clean = raw.strip().lower()
        if clean and re.fullmatch(r"[a-z0-9.-]{1,253}", clean) and clean not in hosts:
            hosts.append(clean)

    sans = tuple([f"DNS:{h}" for h in hosts] + [f"IP:{ip}" for ip in ips])
    ca_key = tls_dir / "rua-cam-ca.key"
    ca_crt = tls_dir / "rua-cam-ca.crt"
    srv_key = tls_dir / "rua-cam-server.key"
    srv_crt = tls_dir / "rua-cam-server.crt"
    san_meta = tls_dir / "rua-cam-sans.json"

    need_ca = not (ca_key.is_file() and ca_crt.is_file() and _cert_valid_for_days(openssl_bin, ca_crt, 14))
    existing_sans: Optional[List[str]] = None
    if san_meta.is_file():
        try:
            existing_sans = json.loads(san_meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing_sans = None
    need_srv = (
        need_ca
        or not (srv_key.is_file() and srv_crt.is_file())
        or not _cert_valid_for_days(openssl_bin, srv_crt, 7)
        or existing_sans != list(sans)
    )

    with tempfile.TemporaryDirectory(prefix="rua-tls-") as tmp:
        tmp_path = Path(tmp)
        if need_ca:
            ca_cfg = tmp_path / "ca.cnf"
            ca_cfg.write_text(
                "[req]\n"
                "distinguished_name = dn\n"
                "x509_extensions = v3_ca\n"
                "prompt = no\n"
                "[dn]\n"
                "CN = RUA Studio Local Camera CA\n"
                "O = RUA Studio Local\n"
                "[v3_ca]\n"
                "subjectKeyIdentifier = hash\n"
                "authorityKeyIdentifier = keyid:always,issuer\n"
                "basicConstraints = critical, CA:TRUE, pathlen:0\n"
                "keyUsage = critical, keyCertSign, cRLSign\n",
                encoding="ascii",
            )
            subprocess.run(
                [
                    openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-sha256", "-days", "365",
                    "-keyout", str(ca_key), "-out", str(ca_crt),
                    "-config", str(ca_cfg),
                ],
                check=True, capture_output=True, timeout=15,
            )
            os.chmod(ca_key, 0o600)
            os.chmod(ca_crt, 0o644)

        if need_srv:
            srv_cfg = tmp_path / "srv.cnf"
            csr = tmp_path / "srv.csr"
            serial = tmp_path / "ca.srl"
            san_lines = "\n".join(
                [f"DNS.{i + 1} = {h}" for i, h in enumerate(hosts)]
                + [f"IP.{i + 1} = {ip}" for i, ip in enumerate(ips)]
            )
            cn = ips[1] if len(ips) > 1 else "localhost"
            srv_cfg.write_text(
                "[req]\n"
                "distinguished_name = dn\n"
                "req_extensions = v3_req\n"
                "prompt = no\n"
                "[dn]\n"
                f"CN = {cn}\n"
                "O = RUA Studio Camera Publisher\n"
                "[v3_req]\n"
                "basicConstraints = critical, CA:FALSE\n"
                "keyUsage = critical, digitalSignature, keyEncipherment\n"
                "extendedKeyUsage = serverAuth\n"
                "subjectAltName = @alt_names\n"
                "[alt_names]\n"
                f"{san_lines}\n",
                encoding="ascii",
            )
            subprocess.run(
                [
                    openssl_bin, "req", "-new", "-newkey", "rsa:2048", "-nodes",
                    "-sha256", "-keyout", str(srv_key), "-out", str(csr),
                    "-config", str(srv_cfg),
                ],
                check=True, capture_output=True, timeout=15,
            )
            # 90 days stays well inside Apple iOS's 398-day TLS leaf lifetime limit.
            subprocess.run(
                [
                    openssl_bin, "x509", "-req", "-in", str(csr),
                    "-CA", str(ca_crt), "-CAkey", str(ca_key),
                    "-CAserial", str(serial), "-CAcreateserial",
                    "-out", str(srv_crt), "-days", "90", "-sha256",
                    "-extfile", str(srv_cfg), "-extensions", "v3_req",
                ],
                check=True, capture_output=True, timeout=15,
            )
            os.chmod(srv_key, 0o600)
            os.chmod(srv_crt, 0o644)
            san_meta.write_text(json.dumps(list(sans)), encoding="utf-8")

    return TlsBundle(
        cert_path=srv_crt,
        key_path=srv_key,
        ca_cert_path=ca_crt,
        mode="local_ca",
        fingerprint_sha256=_cert_fingerprint(srv_crt),
        ca_fingerprint_sha256=_cert_fingerprint(ca_crt),
        sans=sans,
    )


def render_qr_svg_data_url(payload: str) -> Optional[str]:
    """Render a compact SVG QR code data URL (EC level L, 2-module border)."""
    try:
        import segno
    except ImportError:
        return None
    qr = segno.make_qr(payload, error="L")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=4, border=2, dark="#000000", light="#ffffff", xmldecl=False)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def decode_jwt_claims_unverified(token: str) -> Dict[str, Any]:
    """Decode JWT payload strictly for non-security UI metadata (exp, room, sub)."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return {}
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _finite_float(val: Any, lo: float, hi: float) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f < lo or f > hi:
        return None
    return round(f, 3)


def _bounded_int(val: Any, lo: int, hi: int) -> Optional[int]:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    if val < lo or val > hi:
        return None
    return val


class PublisherReportStore:
    """In-memory store for key-scoped, non-secret publisher clock & metadata reports."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # sha256(report_key) -> (robot_id, camera_name, expires_at_unix)
        self._keys: Dict[str, Tuple[str, str, float]] = {}
        # (robot_id, camera_name) -> sanitized report dict
        self._reports: Dict[Tuple[str, str], Dict[str, Any]] = {}

    @staticmethod
    def _digest(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def issue_key(self, robot_id: str, camera_name: str, *, expires_at: Optional[float] = None) -> str:
        now = time.time()
        exp = float(expires_at) if expires_at and expires_at > now else now + 3600.0
        exp = min(exp, now + 86400.0)
        key = secrets.token_urlsafe(16)
        digest = self._digest(key)
        with self._lock:
            self._prune_locked(now)
            self._keys[digest] = (robot_id, camera_name, exp)
        return key

    def _prune_locked(self, now: float) -> None:
        expired = [d for d, (_r, _c, exp) in self._keys.items() if exp <= now]
        for d in expired:
            del self._keys[d]
        stale = [k for k, v in self._reports.items() if now - v["updated_at"] > 3600.0]
        for k in stale:
            del self._reports[k]

    def record(self, report_key: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(report_key, str) or not (8 <= len(report_key) <= 128):
            return None
        now = time.time()
        digest = self._digest(report_key)
        with self._lock:
            self._prune_locked(now)
            binding = self._keys.get(digest)
            if not binding:
                return None
            robot_id, camera_name, exp = binding
            if now >= exp:
                return None

            basis = payload.get("timestamp_basis")
            if basis not in ALLOWED_BASES:
                basis = "none"
            transform = payload.get("transform_api")
            if transform not in ALLOWED_TRANSFORMS:
                transform = "unknown"
            orientation = payload.get("orientation")
            if orientation not in ALLOWED_ORIENTATIONS:
                orientation = "automatic"
            state = payload.get("state")
            if state not in ALLOWED_STATES:
                state = "idle"
            clock_mode = payload.get("clock_mode")
            if clock_mode not in ALLOWED_CLOCK_MODES:
                clock_mode = "unsynced"
            codec = payload.get("codec")
            if not isinstance(codec, str) or not re.fullmatch(r"[A-Za-z0-9/._-]{1,32}", codec):
                codec = None
            last_ts_us = _bounded_int(payload.get("last_user_timestamp_us"), 0, 10**17)
            entry = {
                "robot_id": robot_id,
                "camera_name": camera_name,
                "updated_at": now,
                "updated_sgt": format_sgt_ns(int(now * 1e9)),
                "state": state,
                "metadata_enabled": bool(payload.get("metadata_enabled", False)),
                "clock_synced": bool(payload.get("clock_synced", False)),
                "utc_verified": bool(payload.get("utc_verified", False)),
                "clock_mode": clock_mode,
                "clock_offset_ms": _finite_float(payload.get("clock_offset_ms"), -86_400_000, 86_400_000),
                "clock_uncertainty_ms": _finite_float(payload.get("clock_uncertainty_ms"), 0, 60_000),
                "min_rtt_ms": _finite_float(payload.get("min_rtt_ms"), 0, 60_000),
                "jitter_ms": _finite_float(payload.get("jitter_ms"), 0, 60_000),
                "server_uncertainty_ms": _finite_float(payload.get("server_uncertainty_ms"), 0, 60_000),
                "timestamp_basis": basis,
                "transform_api": transform,
                "orientation": orientation,
                "frames_stamped": _bounded_int(payload.get("frames_stamped"), 0, 2**52),
                "last_frame_id": _bounded_int(payload.get("last_frame_id"), 0, 2**32 - 1),
                "last_user_timestamp_us": last_ts_us,
                "last_user_timestamp_sgt": format_sgt_ns(last_ts_us * 1000) if last_ts_us else None,
                "fps": _finite_float(payload.get("fps"), 0, 240),
                "width": _bounded_int(payload.get("width"), 0, 8192),
                "height": _bounded_int(payload.get("height"), 0, 8192),
                "encode_ms": _finite_float(payload.get("encode_ms"), 0, 10_000),
                "codec": codec,
                "reconnect_count": _bounded_int(payload.get("reconnect_count"), 0, 10_000) or 0,
                "has_capture_time": bool(payload.get("has_capture_time", False)),
            }
            self._reports[(robot_id, camera_name)] = entry
            return dict(entry, fresh=True, age_s=0.0)

    def get(self, robot_id: str, camera_name: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            entry = self._reports.get((robot_id, camera_name))
            if not entry:
                return None
            age = max(0.0, now - entry["updated_at"])
            return dict(entry, fresh=age <= REPORT_FRESH_S, age_s=round(age, 1))

    def snapshot(self, robot_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        now = time.time()
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for (rid, cname), entry in self._reports.items():
                if robot_id is not None and rid != robot_id:
                    continue
                age = max(0.0, now - entry["updated_at"])
                key = cname if robot_id is not None else f"{rid}:{cname}"
                out[key] = dict(entry, fresh=age <= REPORT_FRESH_S, age_s=round(age, 1))
        return out


def build_invite_url(
    page_url: str,
    server_url: str,
    token: str,
    *,
    report_key: Optional[str] = None,
) -> str:
    """Build a `livekit-cameras`-compatible invite URL with credentials in the fragment."""
    parsed = urllib.parse.urlsplit(page_url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError("Invalid camera publisher page URL.")
    pairs = [("url", server_url), ("token", token)]
    if report_key:
        pairs.append(("rk", report_key))
    fragment = urllib.parse.urlencode(pairs)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, fragment))


def rewrite_camera_invite(
    raw_invite: Dict[str, Any],
    *,
    robot_id: str,
    page_url: str,
    local_page_url: str,
    report_store: Optional[PublisherReportStore] = None,
    publisher_info: Optional[Dict[str, Any]] = None,
    include_report_key_in_primary: bool = True,
) -> Dict[str, Any]:
    """Wrap a RUA `POST /media/camera-invites` response to target our timestamped publisher.

    Preserves RUA's camera name, LiveKit room, authentication, and 1-hour
    publish-only JWT without logging or altering the token.
    """
    upstream_url = str(raw_invite.get("url") or "")
    server_url = str(raw_invite.get("server_url") or "")
    token = str(raw_invite.get("token") or "")
    if (not server_url or not token) and upstream_url:
        frag = urllib.parse.urlsplit(upstream_url).fragment
        params = dict(urllib.parse.parse_qsl(frag, keep_blank_values=False))
        server_url = server_url or params.get("url", "")
        token = token or params.get("token", "")
    if not server_url or not token:
        raise ValueError("RUA camera invite did not include LiveKit server_url and token.")

    camera_name = str(raw_invite.get("camera_name") or "")
    claims = decode_jwt_claims_unverified(token)
    if not camera_name and isinstance(claims.get("sub"), str):
        camera_name = claims["sub"]
    exp = claims.get("exp") if isinstance(claims.get("exp"), (int, float)) else None
    video_grants = claims.get("video") if isinstance(claims.get("video"), dict) else {}
    room = video_grants.get("room") if isinstance(video_grants.get("room"), str) else None

    report_key = (
        report_store.issue_key(robot_id, camera_name, expires_at=exp)
        if report_store is not None and camera_name
        else None
    )
    primary_url = build_invite_url(
        page_url,
        server_url,
        token,
        report_key=report_key if include_report_key_in_primary else None,
    )
    local_url = build_invite_url(
        local_page_url,
        server_url,
        token,
        report_key=report_key,
    )
    qr_svg = render_qr_svg_data_url(primary_url)

    return {
        "camera_name": camera_name,
        "url": primary_url,
        "qr_code_image": qr_svg,
        "local_url": local_url,
        "upstream_url": upstream_url or None,
        "server_url": server_url,
        "token": token,
        "room": room,
        "expires_at": int(exp) if exp is not None else None,
        "expires_sgt": format_sgt_ns(int(exp * 1e9), include_date=True) if exp is not None else None,
        "publisher": dict(
            publisher_info or {},
            page_url=page_url,
            local_page_url=local_page_url,
            timestamps_enabled=True,
            frame_id_enabled=True,
            resolution="1280x720",
            frame_rate=15,
            qr_available=qr_svg is not None,
        ),
    }


class _RateLimiter:
    """Simple per-IP sliding-window rate limiter for the isolated LAN listener."""

    def __init__(self, max_requests: int, window_s: float) -> None:
        self.max_requests = max_requests
        self.window_s = window_s
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            q = self._hits[key]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            if len(self._hits) > 1024:
                empty = [k for k, v in self._hits.items() if not v]
                for k in empty:
                    del self._hits[k]
            return True


def _read_allowlisted(base: Path, name: str, allowlist: Dict[str, str]) -> Optional[Tuple[bytes, str]]:
    ctype = allowlist.get(name)
    if not ctype:
        return None
    target = base / name
    if target.is_symlink() or not target.is_file():
        return None
    try:
        target.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    return target.read_bytes(), ctype


def _send_publisher_response(
    handler: BaseHTTPRequestHandler,
    status: int,
    content_type: str,
    body: bytes,
    *,
    cache_control: str = "no-store",
    extra_headers: Optional[Dict[str, str]] = None,
    head_only: bool = False,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", cache_control)
    for k, v in PUBLISHER_SECURITY_HEADERS.items():
        handler.send_header(k, v)
    if extra_headers:
        for k, v in extra_headers.items():
            handler.send_header(k, v)
    handler.end_headers()
    if not head_only:
        handler.wfile.write(body)


def handle_cam_get(
    handler: BaseHTTPRequestHandler,
    path: str,
    *,
    clock: UtcClockService,
    ca_cert_path: Optional[Path] = None,
    time_limiter: Optional[_RateLimiter] = None,
    head_only: bool = False,
    t1_wall_ns: Optional[int] = None,
    t1_mono_ns: Optional[int] = None,
) -> bool:
    """Serve an allowlisted `/cam/*` or vendored LiveKit request. Returns True if handled."""
    if path == "/cam":
        _send_publisher_response(
            handler, 302, "text/plain; charset=utf-8", b"",
            extra_headers={"Location": "/cam/"}, head_only=head_only,
        )
        return True

    if path == "/cam/api/time":
        ip = handler.client_address[0]
        if time_limiter and not time_limiter.allow(ip):
            _send_publisher_response(
                handler, 429, "application/json; charset=utf-8",
                b'{"error":"rate_limited"}', head_only=head_only,
            )
            return True
        w_ns = t1_wall_ns if t1_wall_ns is not None else time.time_ns()
        m_ns = t1_mono_ns if t1_mono_ns is not None else time.monotonic_ns()
        payload = json.dumps(clock.time_exchange_payload(w_ns, m_ns), separators=(",", ":")).encode("utf-8")
        _send_publisher_response(
            handler, 200, "application/json; charset=utf-8", payload,
            cache_control="no-store", head_only=head_only,
        )
        return True

    if path == "/cam/health":
        _send_publisher_response(
            handler, 200, "application/json; charset=utf-8",
            b'{"ok":true,"service":"rua-camera-publisher"}',
            head_only=head_only,
        )
        return True

    if path == "/cam/ca.crt":
        if ca_cert_path and ca_cert_path.is_file() and not ca_cert_path.is_symlink():
            _send_publisher_response(
                handler, 200, "application/x-x509-ca-cert",
                ca_cert_path.read_bytes(),
                extra_headers={"Content-Disposition": 'attachment; filename="rua-cam-ca.crt"'},
                head_only=head_only,
            )
            return True
        _send_publisher_response(
            handler, 404, "application/json; charset=utf-8",
            b'{"error":"not_found"}', head_only=head_only,
        )
        return True

    if path == "/cam/" or path.startswith("/cam/"):
        rel = path[len("/cam/"):] or "index.html"
        if "/" in rel or "\\" in rel or ".." in rel:
            _send_publisher_response(
                handler, 404, "application/json; charset=utf-8",
                b'{"error":"not_found"}', head_only=head_only,
            )
            return True
        loaded = _read_allowlisted(CAM_DIR, rel, CAM_ALLOWLIST)
        if not loaded:
            _send_publisher_response(
                handler, 404, "application/json; charset=utf-8",
                b'{"error":"not_found"}', head_only=head_only,
            )
            return True
        body, ctype = loaded
        _send_publisher_response(
            handler, 200, ctype, body, cache_control="no-cache", head_only=head_only,
        )
        return True

    prefix = "/static/vendor/livekit-2.26.3/"
    if path.startswith(prefix):
        rel = path[len(prefix):]
        loaded = _read_allowlisted(VENDOR_DIR, rel, VENDOR_ALLOWLIST)
        if not loaded:
            _send_publisher_response(
                handler, 404, "application/json; charset=utf-8",
                b'{"error":"not_found"}', head_only=head_only,
            )
            return True
        body, ctype = loaded
        _send_publisher_response(
            handler, 200, ctype, body, cache_control="public, max-age=3600", head_only=head_only,
        )
        return True

    return False


def handle_cam_post(
    handler: BaseHTTPRequestHandler,
    path: str,
    *,
    report_store: PublisherReportStore,
    report_limiter: Optional[_RateLimiter] = None,
) -> bool:
    """Handle `POST /cam/api/clock-report`. Returns True if handled."""
    if path != "/cam/api/clock-report":
        return False
    ip = handler.client_address[0]
    if report_limiter and not report_limiter.allow(ip):
        _send_publisher_response(handler, 429, "application/json; charset=utf-8", b'{"error":"rate_limited"}')
        return True
    if handler.headers.get_content_type() != "application/json":
        _send_publisher_response(handler, 415, "application/json; charset=utf-8", b'{"error":"json_required"}')
        return True
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        length = -1
    if length <= 0 or length > MAX_REPORT_BYTES:
        _send_publisher_response(handler, 413, "application/json; charset=utf-8", b'{"error":"invalid_length"}')
        return True
    try:
        raw = handler.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _send_publisher_response(handler, 400, "application/json; charset=utf-8", b'{"error":"invalid_json"}')
        return True
    if not isinstance(data, dict):
        _send_publisher_response(handler, 400, "application/json; charset=utf-8", b'{"error":"object_required"}')
        return True
    key = handler.headers.get("X-Report-Key") or data.get("rk") or ""
    saved = report_store.record(str(key), data)
    if saved is None:
        _send_publisher_response(handler, 401, "application/json; charset=utf-8", b'{"error":"unauthorized"}')
        return True
    _send_publisher_response(handler, 200, "application/json; charset=utf-8", b'{"ok":true}')
    return True


class _PublisherHttpsHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never log URLs/query strings from camera devices to keep traffic private and quiet.
        return

    def _dispatch_get(self, *, head_only: bool) -> None:
        t1_mono = time.monotonic_ns()
        t1_wall = time.time_ns()
        path = urllib.parse.urlsplit(self.path).path
        srv: PublisherHttpsServer = self.server  # type: ignore[assignment]
        try:
            if path == "/":
                _send_publisher_response(
                    self, 302, "text/plain; charset=utf-8", b"",
                    extra_headers={"Location": "/cam/"}, head_only=head_only,
                )
                return
            if path == "/favicon.ico":
                _send_publisher_response(self, 204, "image/x-icon", b"", head_only=head_only)
                return
            if handle_cam_get(
                self,
                path,
                clock=srv.clock,
                ca_cert_path=srv.tls.ca_cert_path if srv.tls else None,
                time_limiter=srv.time_limiter,
                head_only=head_only,
                t1_wall_ns=t1_wall,
                t1_mono_ns=t1_mono,
            ):
                return
            _send_publisher_response(
                self, 404, "application/json; charset=utf-8",
                b'{"error":"not_found"}', head_only=head_only,
            )
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch_get(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch_get(head_only=True)

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        srv: PublisherHttpsServer = self.server  # type: ignore[assignment]
        try:
            if handle_cam_post(
                self, path, report_store=srv.report_store, report_limiter=srv.report_limiter
            ):
                return
            _send_publisher_response(self, 404, "application/json; charset=utf-8", b'{"error":"not_found"}')
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
            self.close_connection = True


class PublisherHttpsServer(ThreadingHTTPServer):
    """Strictly isolated TLS server serving only the browser camera publisher."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        *,
        tls: TlsBundle,
        clock: UtcClockService,
        report_store: PublisherReportStore,
    ) -> None:
        self.tls = tls
        self.clock = clock
        self.report_store = report_store
        self.time_limiter = _RateLimiter(max_requests=120, window_s=2.0)
        self.report_limiter = _RateLimiter(max_requests=30, window_s=10.0)
        self._ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self._ssl_ctx.load_cert_chain(certfile=str(tls.cert_path), keyfile=str(tls.key_path))
        super().__init__(server_address, _PublisherHttpsHandler)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        # Wrap TLS inside the worker thread so a stalled/untrusted client handshake
        # cannot block accept() for other phones or Studio probes.
        tls_sock = None
        try:
            request.settimeout(10.0)
            tls_sock = self._ssl_ctx.wrap_socket(request, server_side=True)
            tls_sock.settimeout(30.0)
            self.finish_request(tls_sock, client_address)
        except (ssl.SSLError, BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass
        except Exception:
            self.handle_error(tls_sock or request, client_address)
        finally:
            self.shutdown_request(tls_sock or request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ssl.SSLError, BrokenPipeError, ConnectionResetError, socket.timeout, OSError)):
            return
        super().handle_error(request, client_address)


class PublisherHost:
    """Manages the publisher URLs, optional isolated HTTPS listener, and status."""

    def __init__(
        self,
        *,
        clock: UtcClockService,
        report_store: PublisherReportStore,
        studio_host: str = "127.0.0.1",
        studio_port: int = 8795,
        external_url: Optional[str] = None,
        https_enabled: bool = True,
        https_host: str = "0.0.0.0",
        https_port: int = 8443,
        tls_dir: Path = DEFAULT_TLS_DIR,
        cert_path: Optional[Path] = None,
        key_path: Optional[Path] = None,
    ) -> None:
        self.clock = clock
        self.report_store = report_store
        self.studio_host = studio_host
        self.studio_port = studio_port
        self.external_url = external_url.strip() if external_url and external_url.strip() else None
        if self.external_url:
            parsed = urllib.parse.urlsplit(self.external_url)
            if parsed.scheme != "https" and not (
                parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
            ):
                raise ValueError("--publisher-url must use https:// (or http://localhost for local testing).")
        self.https_enabled = https_enabled
        self.https_host = https_host
        self.https_port = https_port
        self.tls_dir = tls_dir
        self.cert_path = cert_path
        self.key_path = key_path

        self.server: Optional[PublisherHttpsServer] = None
        self.thread: Optional[threading.Thread] = None
        self.tls: Optional[TlsBundle] = None
        self.lan_ips: List[str] = []
        self.bound_port: Optional[int] = None
        self.error: Optional[str] = None

    @property
    def local_page_url(self) -> str:
        host = "127.0.0.1" if self.studio_host in ("0.0.0.0", "::", "") else self.studio_host
        return f"http://{host}:{self.studio_port}/cam/"

    @property
    def https_page_url(self) -> Optional[str]:
        if not self.server or self.bound_port is None:
            return None
        if self.https_host not in ("0.0.0.0", "::", ""):
            host = self.https_host
        elif self.lan_ips:
            host = self.lan_ips[0]
        else:
            host = "127.0.0.1"
        return f"https://{host}:{self.bound_port}/cam/"

    @property
    def https_loopback_url(self) -> Optional[str]:
        if not self.server or self.bound_port is None:
            return None
        return f"https://127.0.0.1:{self.bound_port}/cam/"

    @property
    def primary_page_url(self) -> str:
        if self.external_url:
            return self.external_url
        if self.https_page_url:
            return self.https_page_url
        return self.local_page_url

    @property
    def ca_url(self) -> Optional[str]:
        if not self.tls or not self.tls.ca_cert_path or not self.https_page_url:
            return None
        return urllib.parse.urljoin(self.https_page_url, "ca.crt")

    def start(self) -> None:
        if not self.https_enabled:
            return
        try:
            self.lan_ips = detect_lan_ips()
            extra_hosts = []
            try:
                hn = socket.gethostname()
                if hn:
                    extra_hosts.append(hn)
            except OSError:
                pass
            self.tls = ensure_tls_certificates(
                self.tls_dir,
                extra_ips=self.lan_ips,
                extra_hosts=extra_hosts,
                cert_path=self.cert_path,
                key_path=self.key_path,
            )
            # If the requested port is busy (e.g. a second Studio instance on 8796),
            # try a small range of nearby ports before giving up.
            candidates = [self.https_port] if self.https_port == 0 else [self.https_port + i for i in range(10)]
            last_err: Optional[Exception] = None
            for port in candidates:
                try:
                    self.server = PublisherHttpsServer(
                        (self.https_host, port),
                        tls=self.tls,
                        clock=self.clock,
                        report_store=self.report_store,
                    )
                    break
                except OSError as exc:
                    last_err = exc
            if self.server is None:
                raise OSError(f"Could not bind HTTPS publisher port: {last_err}")
            self.bound_port = int(self.server.server_address[1])
            self.thread = threading.Thread(
                target=self.server.serve_forever,
                name="rua-cam-https",
                daemon=True,
            )
            self.thread.start()
            self.error = None
            log.info(
                "Isolated HTTPS camera publisher running at %s (TLS: %s, SHA-256: %s)",
                self.https_page_url,
                self.tls.mode,
                self.tls.fingerprint_sha256[:23] + "…",
            )
        except Exception as exc:
            self.error = str(exc)
            log.warning("HTTPS camera publisher unavailable (local loopback /cam/ still works): %s", exc)

    def stop(self) -> None:
        srv = self.server
        self.server = None
        if srv is not None:
            try:
                srv.shutdown()
            finally:
                srv.server_close()
        if self.thread and self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout=2.0)

    def status(self) -> Dict[str, Any]:
        mode = "external_https" if self.external_url else ("local_https" if self.server else "loopback_http")
        return {
            "mode": mode,
            "https_running": self.server is not None,
            "https_host": self.https_host if self.server else None,
            "https_port": self.bound_port,
            "page_url": self.primary_page_url,
            "https_page_url": self.https_page_url,
            "https_loopback_url": self.https_loopback_url,
            "local_page_url": self.local_page_url,
            "external_url": self.external_url,
            "lan_ips": list(self.lan_ips),
            "tls_mode": "external" if self.external_url else (self.tls.mode if self.tls else None),
            "cert_fingerprint_sha256": self.tls.fingerprint_sha256 if self.tls else None,
            "ca_fingerprint_sha256": self.tls.ca_fingerprint_sha256 if self.tls else None,
            "ca_url": self.ca_url,
            "local_ca_url": "/cam/ca.crt" if (self.tls and self.tls.ca_cert_path) else None,
            "sans": list(self.tls.sans) if self.tls else [],
            "isolated": True,
            "error": self.error,
        }

    def rewrite_invite(self, robot_id: str, raw_invite: Dict[str, Any]) -> Dict[str, Any]:
        return rewrite_camera_invite(
            raw_invite,
            robot_id=robot_id,
            page_url=self.primary_page_url,
            local_page_url=self.local_page_url,
            report_store=self.report_store,
            publisher_info=self.status(),
            # Only attach the Studio-scoped report key when served by this Studio host.
            include_report_key_in_primary=self.external_url is None,
        )
