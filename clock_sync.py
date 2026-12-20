"""Trusted UTC clock synchronization via multi-server SNTPv4 (RFC 4330 / 5905).

Provides a monotonic-tracked UTC offset and conservative uncertainty bound for:
- Studio's `/cam/api/time` 4-timestamp clock-sync endpoint (used by browser
  camera publishers and the Studio sync viewer), and
- the backend LiveKit subscriber's latency and freshness diagnostics.

Never mutates the operating system clock and never claims `synced=True` without
a valid, non-stale upstream NTP consensus.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
import socket
import statistics
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger("rua_clock")

NTP_EPOCH_DELTA = 2_208_988_800  # seconds between 1900-01-01 and 1970-01-01
NTP_PACKET_STRUCT = struct.Struct("!BBBbIIIQQQQ")
DEFAULT_NTP_SERVERS: Tuple[str, ...] = (
    "time.google.com",
    "time.cloudflare.com",
    "time.apple.com",
)
# Conservative consumer quartz oscillator drift allowance (15 ppm = 0.9 ms/min).
DRIFT_PPM = 15.0
MAX_SYNC_AGE_S = 900.0  # 15 minutes before marking the UTC lock stale
SGT = timezone(timedelta(hours=8), name="SGT")


def format_sgt_ns(unix_ns: Optional[int], *, include_date: bool = False) -> Optional[str]:
    """Format a Unix-epoch nanosecond timestamp in Singapore time (UTC+8)."""
    if unix_ns is None or not isinstance(unix_ns, int) or unix_ns <= 0:
        return None
    sec, rem_ns = divmod(unix_ns, 1_000_000_000)
    ms = rem_ns // 1_000_000
    try:
        dt = datetime.fromtimestamp(sec, tz=SGT)
    except (OSError, OverflowError, ValueError):
        return None
    if include_date:
        return f"{dt:%Y-%m-%d %H:%M:%S}.{ms:03d} SGT"
    return f"{dt:%H:%M:%S}.{ms:03d} SGT"


def _ntp64_to_unix_ns(value: int) -> int:
    sec = (value >> 32) & 0xFFFFFFFF
    frac = value & 0xFFFFFFFF
    # Convert 2^-32 s fraction to nanoseconds with integer rounding.
    ns = (frac * 1_000_000_000 + (1 << 31)) >> 32
    return (sec - NTP_EPOCH_DELTA) * 1_000_000_000 + ns


def _ntp_short_to_ns(value: int) -> int:
    # NTP short format: 16-bit seconds, 16-bit fraction (2^-16 s).
    return (value * 1_000_000_000) >> 16


@dataclass(frozen=True)
class NtpSample:
    server: str
    address: str
    stratum: int
    offset_ns: int
    delay_ns: int
    root_delay_ns: int
    root_dispersion_ns: int
    uncertainty_ns: int
    sampled_mono_ns: int
    sampled_wall_ns: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "server": self.server,
            "address": self.address,
            "stratum": self.stratum,
            "offset_ms": round(self.offset_ns / 1e6, 3),
            "delay_ms": round(self.delay_ns / 1e6, 3),
            "root_delay_ms": round(self.root_delay_ns / 1e6, 3),
            "root_dispersion_ms": round(self.root_dispersion_ns / 1e6, 3),
            "uncertainty_ms": round(self.uncertainty_ns / 1e6, 3),
        }


def query_sntp(host: str, *, port: int = 123, timeout: float = 1.5) -> NtpSample:
    """Perform one authenticated-originate SNTPv4 exchange against `host`."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
    # Prefer IPv4 first because many local/roaming networks lack working IPv6 UDP.
    infos.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
    last_err: Optional[Exception] = None
    for family, socktype, proto, _canon, sockaddr in infos[:4]:
        # Random 64-bit originate cookie prevents accepting spoofed/stale replies.
        cookie = int.from_bytes(os.urandom(8), "big") or 1
        packet = NTP_PACKET_STRUCT.pack(
            0x23,  # LI=0, VN=4, Mode=3 (client)
            0, 0, 0, 0, 0, 0,
            0, 0, 0, cookie,
        )
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        try:
            t1_mono = time.monotonic_ns()
            t1_wall = time.time_ns()
            sock.sendto(packet, sockaddr)
            data, _ = sock.recvfrom(256)
            t4_mono = time.monotonic_ns()
            # Derive t4 on the same wall anchor + monotonic delta to avoid mid-probe steps.
            elapsed_ns = max(0, t4_mono - t1_mono)
            t4_wall = t1_wall + elapsed_ns
            if len(data) < NTP_PACKET_STRUCT.size:
                raise ValueError("Short NTP response")
            (
                li_vn_mode,
                stratum,
                _poll,
                _precision,
                root_delay_raw,
                root_disp_raw,
                _ref_id,
                _ref_ts,
                orig_ts,
                recv_ts,
                xmit_ts,
            ) = NTP_PACKET_STRUCT.unpack_from(data, 0)
            leap = (li_vn_mode >> 6) & 0x3
            version = (li_vn_mode >> 3) & 0x7
            mode = li_vn_mode & 0x7
            if version not in (3, 4) or mode != 4:
                raise ValueError(f"Unexpected NTP version/mode: v{version} m{mode}")
            if leap == 3 or stratum == 0 or stratum >= 16:
                raise ValueError(f"Unsynchronized NTP server (leap={leap}, stratum={stratum})")
            if orig_ts != cookie:
                raise ValueError("NTP originate timestamp mismatch")
            if recv_ts == 0 or xmit_ts == 0:
                raise ValueError("Zero NTP server timestamp")

            t2_ns = _ntp64_to_unix_ns(recv_ts)
            t3_ns = _ntp64_to_unix_ns(xmit_ts)
            server_proc_ns = max(0, t3_ns - t2_ns)
            delay_ns = max(0, elapsed_ns - server_proc_ns)
            offset_ns = ((t2_ns - t1_wall) + (t3_ns - t4_wall)) // 2
            root_delay_ns = _ntp_short_to_ns(root_delay_raw)
            root_disp_ns = _ntp_short_to_ns(root_disp_raw)
            # Standard NTP root synchronization distance.
            uncertainty_ns = (delay_ns // 2) + (root_delay_ns // 2) + root_disp_ns
            return NtpSample(
                server=host,
                address=str(sockaddr[0]),
                stratum=stratum,
                offset_ns=offset_ns,
                delay_ns=delay_ns,
                root_delay_ns=root_delay_ns,
                root_dispersion_ns=root_disp_ns,
                uncertainty_ns=uncertainty_ns,
                sampled_mono_ns=t4_mono,
                sampled_wall_ns=t4_wall,
            )
        except (OSError, ValueError, struct.error) as exc:
            last_err = exc
        finally:
            sock.close()
    raise OSError(f"NTP query to {host} failed: {last_err}")


def select_consensus(samples: Sequence[NtpSample]) -> Optional[Tuple[NtpSample, int, int, List[NtpSample]]]:
    """Select an inlier-verified UTC offset from one or more NTP samples.

    Returns `(best_sample, offset_ns, uncertainty_ns, inliers)` or `None`.
    Uses interval-overlap filtering so a single falseticker cannot skew the clock.
    """
    if not samples:
        return None
    if len(samples) == 1:
        s = samples[0]
        return s, s.offset_ns, s.uncertainty_ns, [s]

    # Add a 1 ms tolerance floor when testing interval overlap between servers.
    floor_ns = 1_000_000
    intervals = [
        (s, s.offset_ns - max(s.uncertainty_ns, floor_ns), s.offset_ns + max(s.uncertainty_ns, floor_ns))
        for s in samples
    ]
    best_group: List[NtpSample] = []
    for _s, lo, hi in intervals:
        for point in (lo, hi, (lo + hi) // 2):
            group = [item for item, a, b in intervals if a <= point <= b]
            if len(group) > len(best_group):
                best_group = group
            elif len(group) == len(best_group) and group:
                if min(g.uncertainty_ns for g in group) < min(g.uncertainty_ns for g in best_group):
                    best_group = group

    # Require strict majority when >= 3 servers respond; otherwise fall back to
    # the pair/sample with lowest uncertainty and widen uncertainty to reflect spread.
    if len(samples) >= 3 and len(best_group) <= len(samples) // 2:
        ordered = sorted(samples, key=lambda s: s.offset_ns)
        med = int(statistics.median(s.offset_ns for s in ordered))
        spread = ordered[-1].offset_ns - ordered[0].offset_ns
        best = min(samples, key=lambda s: s.uncertainty_ns)
        return best, med, best.uncertainty_ns + spread // 2, list(samples)

    inliers = sorted(best_group, key=lambda s: (s.uncertainty_ns, s.delay_ns, s.stratum))
    best = inliers[0]
    return best, best.offset_ns, best.uncertainty_ns, inliers


class UtcClockService:
    """Background SNTP-disciplined UTC reference (read-only; never changes OS time)."""

    def __init__(
        self,
        servers: Sequence[str] = DEFAULT_NTP_SERVERS,
        *,
        refresh_interval_s: float = 60.0,
        timeout_s: float = 1.5,
        probes_per_server: int = 4,
        probe_spacing_s: float = 0.04,
        query_fn: Callable[..., NtpSample] = query_sntp,
        auto_start: bool = False,
    ) -> None:
        self.servers = tuple(servers)
        self.refresh_interval_s = max(10.0, float(refresh_interval_s))
        self.timeout_s = float(timeout_s)
        self.probes_per_server = max(1, int(probes_per_server))
        self.probe_spacing_s = max(0.0, float(probe_spacing_s))
        self._query_fn = query_fn
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._synced = False
        self._offset_ns = 0
        self._base_uncertainty_ns = 0
        self._reference: Optional[str] = None
        self._stratum: Optional[int] = None
        self._last_sync_mono_ns: Optional[int] = None
        self._last_sync_wall_ns: Optional[int] = None
        self._samples: List[NtpSample] = []
        self._inlier_count = 0
        self._consensus_spread_ns: Optional[int] = None
        self._last_error: Optional[str] = None
        self._sync_count = 0

        if auto_start:
            self.start()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="rua-utc-clock",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync_now()
            except Exception as exc:  # pragma: no cover - defensive
                log.warning("UTC clock sync error: %s", exc)
            # Retry sooner if unlocked or if the current lock has high uncertainty
            # (e.g. initial probe landed on a transient Wi-Fi spike).
            with self._lock:
                if not self._synced:
                    wait_s = 10.0
                elif self._base_uncertainty_ns > 15_000_000:
                    wait_s = 5.0
                else:
                    wait_s = self.refresh_interval_s
            self._stop.wait(wait_s)

    def sync_now(self) -> Dict[str, Any]:
        """Query configured NTP servers and update the UTC offset estimate."""
        best_per_server: List[NtpSample] = []
        errors: List[str] = []
        for host in self.servers:
            if self._stop.is_set():
                break
            host_samples: List[NtpSample] = []
            for idx in range(self.probes_per_server):
                try:
                    host_samples.append(self._query_fn(host, timeout=self.timeout_s))
                except Exception as exc:
                    errors.append(f"{host}: {exc}")
                if idx + 1 < self.probes_per_server and self.probe_spacing_s > 0 and not self._stop.is_set():
                    self._stop.wait(self.probe_spacing_s)
            if host_samples:
                # Keep the lowest-delay probe per server (NTP clock filter).
                best_per_server.append(min(host_samples, key=lambda s: (s.delay_ns, s.uncertainty_ns)))

        chosen = select_consensus(best_per_server)
        with self._lock:
            if chosen is not None:
                best, offset_ns, unc_ns, inliers = chosen
                # Do not replace a fresh, tight lock with a much noisier transient
                # Wi-Fi spike (keep the lower-uncertainty estimate including drift).
                keep_previous = False
                if self._synced and self._last_sync_mono_ns is not None:
                    active, _stale, _prev_off, prev_unc, age_s = self._state_locked(best.sampled_mono_ns)
                    if (
                        active
                        and prev_unc is not None
                        and age_s is not None
                        and age_s < 300.0
                        and unc_ns > max(15_000_000, int(prev_unc * 1.5))
                    ):
                        keep_previous = True
                if not keep_previous:
                    self._synced = True
                    self._offset_ns = offset_ns
                    self._base_uncertainty_ns = unc_ns
                    self._reference = best.server
                    self._stratum = best.stratum
                    self._last_sync_mono_ns = best.sampled_mono_ns
                    self._last_sync_wall_ns = best.sampled_wall_ns
                    self._samples = best_per_server
                    self._inlier_count = len(inliers)
                    if len(inliers) >= 2:
                        offs = [s.offset_ns for s in inliers]
                        self._consensus_spread_ns = max(offs) - min(offs)
                    else:
                        self._consensus_spread_ns = 0
                self._last_error = None
                self._sync_count += 1
            else:
                self._last_error = "; ".join(errors[:3]) or "No NTP servers reachable"
        return self.snapshot()

    def _state_locked(self, mono_ns: int) -> Tuple[bool, bool, int, Optional[int], Optional[float]]:
        if not self._synced or self._last_sync_mono_ns is None:
            return False, True, 0, None, None
        age_s = max(0.0, (mono_ns - self._last_sync_mono_ns) / 1e9)
        stale = age_s > MAX_SYNC_AGE_S
        drift_ns = int(age_s * DRIFT_PPM * 1_000.0)  # 1 ppm = 1000 ns/s
        return (not stale), stale, self._offset_ns, self._base_uncertainty_ns + drift_ns, age_s

    def utc_now_ns(self) -> int:
        """Return best-estimate UTC Unix nanoseconds (falls back to OS wall clock if unsynced)."""
        mono_ns = time.monotonic_ns()
        wall_ns = time.time_ns()
        with self._lock:
            active, _stale, offset_ns, _unc_ns, _age_s = self._state_locked(mono_ns)
            return wall_ns + (offset_ns if active else 0)

    def offset_and_uncertainty_ns(self) -> Tuple[bool, int, Optional[int]]:
        mono_ns = time.monotonic_ns()
        with self._lock:
            active, _stale, offset_ns, unc_ns, _age_s = self._state_locked(mono_ns)
            return active, (offset_ns if active else 0), unc_ns

    def time_exchange_payload(self, t1_wall_ns: int, t1_mono_ns: int) -> Dict[str, Any]:
        """Build a 4-timestamp NTP/Cristian HTTP response payload."""
        with self._lock:
            active, stale, offset_ns, unc_ns, age_s = self._state_locked(t1_mono_ns)
            ref = self._reference if active else "studio-host-unsynced"
            stratum = self._stratum if active else None
            inliers = self._inlier_count if active else 0
            applied_offset = offset_ns if active else 0
        t1_utc_ns = t1_wall_ns + applied_offset
        t2_mono_ns = time.monotonic_ns()
        t2_utc_ns = t1_utc_ns + max(0, t2_mono_ns - t1_mono_ns)
        return {
            "t1_us": t1_utc_ns // 1_000,
            "t2_us": t2_utc_ns // 1_000,
            "t1_ns": str(t1_utc_ns),
            "t2_ns": str(t2_utc_ns),
            "synced": active,
            "stale": stale,
            "reference": ref,
            "stratum": stratum,
            "inliers": inliers,
            "server_offset_ms": round(applied_offset / 1e6, 3) if active else None,
            "server_uncertainty_ms": round(unc_ns / 1e6, 3) if unc_ns is not None else None,
            "sync_age_s": round(age_s, 1) if age_s is not None else None,
            "sgt": format_sgt_ns(t2_utc_ns),
        }

    def snapshot(self) -> Dict[str, Any]:
        mono_ns = time.monotonic_ns()
        wall_ns = time.time_ns()
        with self._lock:
            active, stale, offset_ns, unc_ns, age_s = self._state_locked(mono_ns)
            utc_ns = wall_ns + (offset_ns if active else 0)
            return {
                "synced": active,
                "stale": stale,
                "reference": self._reference,
                "stratum": self._stratum,
                "offset_ms": round(offset_ns / 1e6, 3) if self._synced else None,
                "uncertainty_ms": round(unc_ns / 1e6, 3) if unc_ns is not None else None,
                "consensus_spread_ms": (
                    round(self._consensus_spread_ns / 1e6, 3)
                    if self._consensus_spread_ns is not None
                    else None
                ),
                "inliers": self._inlier_count,
                "servers_configured": list(self.servers),
                "samples": [s.to_dict() for s in self._samples],
                "sync_age_s": round(age_s, 1) if age_s is not None else None,
                "sync_count": self._sync_count,
                "last_error": self._last_error,
                "utc_now_ns": str(utc_ns),
                "sgt_now": format_sgt_ns(utc_ns, include_date=True),
            }
