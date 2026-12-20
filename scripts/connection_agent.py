#!/usr/bin/env python3
"""Constant-polling robot & RUA Studio health monitor with bounded retry and agent handoff.

Monitors:
1. Local RUA Studio server (`GET /api/health`), optionally restarting `app.py` if down.
2. Robot/session/arm/stream health (`GET /api/robots/<id>/health`), triggering active
   auto-fix retries (`POST /api/robots/<id>/health/autofix`) whenever issues appear.
3. If health still fails after `max_retries`, hands the issue over to an external agent
   handoff endpoint while honoring cooldowns and
   preventing duplicate threads alongside `RobotHealthMonitor`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from rua_sdk_bridge import (  # noqa: E402
    create_agent_conversation,
    get_agent_conversation_run_state,
)

log = logging.getLogger("connection_agent")


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 12.0,
) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {"error": raw}
        except json.JSONDecodeError:
            body = {"error": raw or str(exc)}
        return exc.code, body


def _read_log_tail(path: Path, max_lines: int = 25) -> str:
    if not path.is_file():
        return "(no log file)"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:]) if lines else "(empty log)"
    except OSError as exc:
        return f"(unable to read log: {exc})"


class ConnectionMonitorJob:
    """Stateful polling cycle runner for Studio + robot health + agent handoff."""

    def __init__(
        self,
        *,
        studio_url: str = "http://127.0.0.1:8795",
        robot_id: Optional[str] = None,
        interval_sec: float = 5.0,
        max_retries: int = 3,
        cooldown_sec: float = 180.0,
        handoff_model: str = "gpt-6.3-astra",
        ensure_server: bool = True,
        probe_camera: bool = False,
        http_fn: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None,
        create_agent_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        run_state_fn: Optional[Callable[..., Optional[str]]] = None,
        spawn_server_fn: Optional[Callable[[], Optional[int]]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.studio_url = studio_url.rstrip("/")
        self.robot_id = robot_id
        self.interval_sec = max(1.0, float(interval_sec))
        self.max_retries = max(1, int(max_retries))
        self.cooldown_sec = max(15.0, float(cooldown_sec))
        self.handoff_model = handoff_model or "gpt-6.3-astra"
        self.ensure_server = bool(ensure_server)
        self.probe_camera = bool(probe_camera)

        self._http = http_fn or _http_json
        self._create_agent = create_agent_fn or create_agent_conversation
        self._get_run_state = run_state_fn or get_agent_conversation_run_state
        self._spawn_server = spawn_server_fn or self._default_spawn_server
        self._sleep = sleep_fn or time.sleep

        self.server_down_streak = 0
        self.robot_error_streak = 0
        self._last_handoff_at = 0.0
        self._last_handoff_id: Optional[str] = None
        self._last_healthy_logged = False

    def _default_spawn_server(self) -> Optional[int]:
        parsed = urllib.parse.urlparse(self.studio_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8795
        if host not in ("127.0.0.1", "localhost", "::1"):
            log.warning("Refusing to spawn app.py for non-local host %s", host)
            return None
        log_path = REPO_ROOT / "studio.log"
        cmd = [
            sys.executable,
            str(REPO_ROOT / "app.py"),
            "--no-browser",
            "--host",
            host,
            "--port",
            str(port),
        ]
        if self.robot_id:
            cmd.extend(["--robot", self.robot_id])
        log.warning("Starting local RUA Studio server: %s", " ".join(cmd))
        with log_path.open("ab") as fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_ROOT),
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        return proc.pid

    def _can_handoff(self, now: float, studio_handoff: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Return None if escalation is allowed, else the skip reason."""
        if (now - self._last_handoff_at) < self.cooldown_sec:
            return "local_cooldown"
        if isinstance(studio_handoff, dict):
            last_h = studio_handoff.get("last_handoff") or {}
            last_ts = last_h.get("ts")
            if isinstance(last_ts, (int, float)) and (now - float(last_ts)) < self.cooldown_sec:
                return "studio_cooldown"
            cid = str(last_h.get("conversation_id") or "")
            if cid:
                state = self._get_run_state(cid)
                if state and "RUNNING" in state.upper():
                    return f"studio_thread_active:{cid}"
        if self._last_handoff_id:
            state = self._get_run_state(self._last_handoff_id)
            if state and "RUNNING" in state.upper():
                return f"local_thread_active:{self._last_handoff_id}"
        return None

    def _direct_agent_handoff(self, *, title: str, prompt: str, now: float) -> Dict[str, Any]:
        created = self._create_agent(
            title=title,
            prompt=prompt,
            tags=["rua-health-handoff", "connection-agent"],
            model=self.handoff_model,
        )
        self._last_handoff_at = created.get("created_at", now)
        self._last_handoff_id = created.get("conversation_id")
        return created

    def _handle_server_down(self, exc: Exception, now: float) -> Dict[str, Any]:
        self.server_down_streak += 1
        self._last_healthy_logged = False
        restarted_pid: Optional[int] = None
        if self.ensure_server:
            restarted_pid = self._spawn_server()
            if restarted_pid is not None:
                self._sleep(2.5)
                try:
                    status, body = self._http(f"{self.studio_url}/api/health", timeout=6.0)
                    if status == 200 and body.get("ok"):
                        self.server_down_streak = 0
                        return {"status": "recovered_server", "pid": restarted_pid}
                except Exception:
                    pass

        if self.server_down_streak < self.max_retries:
            log.warning(
                "Studio unreachable (%s); down streak %d/%d",
                exc,
                self.server_down_streak,
                self.max_retries,
            )
            return {
                "status": "retrying_server",
                "streak": self.server_down_streak,
                "pid": restarted_pid,
            }

        skip = self._can_handoff(now)
        if skip:
            log.info("Studio still down (%d); skipping agent handoff (%s)", self.server_down_streak, skip)
            return {"status": "cooldown", "skip_reason": skip}

        tail = _read_log_tail(REPO_ROOT / "studio.log")
        title = f"RUA Studio Down Handoff ({self.studio_url})"
        prompt = (
            "Continuous Connection Monitor Escalation: Local RUA Studio Unreachable\n\n"
            f"Target URL: {self.studio_url}\n"
            f"Workspace: {REPO_ROOT}\n"
            f"Failed Checks/Restart Attempts: {self.server_down_streak}/{self.max_retries}\n"
            f"Last Error: {exc}\n\n"
            f"Recent studio.log tail:\n```\n{tail}\n```\n\n"
            "Instructions:\n"
            "1. Inspect why `app.py` failed to respond or exited (`studio.log`, port conflicts, missing credentials).\n"
            "2. Repair the software/config issue and verify `python3 -m unittest tests.test_bridge -v` and "
            f"`GET {self.studio_url}/api/health` return ok.\n"
            "3. Safety: Do not move robot joints unprompted."
        )
        try:
            created = self._direct_agent_handoff(title=title, prompt=prompt, now=now)
            log.error("Escalated RUA Studio outage to agent %s", created["conversation_id"])
            return {"status": "escalated", "scope": "server", "handoff": created}
        except Exception as h_exc:
            log.error("Agent server handoff failed: %s", h_exc)
            return {"status": "handoff_failed", "error": str(h_exc)}

    def run_cycle(self) -> Dict[str, Any]:
        """Execute one poll + retry + optional agent escalation cycle."""
        now = time.time()
        try:
            status, health_root = self._http(f"{self.studio_url}/api/health", timeout=10.0)
            if status != 200 or not isinstance(health_root, dict):
                raise RuntimeError(f"GET /api/health returned HTTP {status}: {health_root}")
        except Exception as exc:
            return self._handle_server_down(exc, now)

        self.server_down_streak = 0
        rid = self.robot_id
        if not rid:
            monitored = health_root.get("monitored_robots") or []
            if monitored and isinstance(monitored[0], dict):
                rid = monitored[0].get("robot_id")
        if not rid:
            return {"status": "waiting_robot"}

        encoded_rid = urllib.parse.quote(rid, safe="")
        try:
            st_code, snap = self._http(
                f"{self.studio_url}/api/robots/{encoded_rid}/health",
                timeout=12.0,
            )
            if st_code != 200:
                raise RuntimeError(f"GET /health HTTP {st_code}: {snap}")
        except Exception as exc:
            log.warning("Robot health query failed: %s", exc)
            self.robot_error_streak += 1
            return {"status": "query_error", "error": str(exc)}

        overall = snap.get("overall_status")
        if overall == "ok" and not self.probe_camera:
            if self.robot_error_streak > 0 or not self._last_healthy_logged:
                log.info("Robot %s healthy (%s)", rid, snap.get("summary"))
                self._last_healthy_logged = True
            self.robot_error_streak = 0
            return {"status": "ok", "robot_id": rid, "snap": snap}

        if overall == "ok" and self.probe_camera:
            st_c, snap = self._http(
                f"{self.studio_url}/api/robots/{encoded_rid}/health/check",
                method="POST",
                payload={"auto_fix": False, "probe_camera": True},
                timeout=18.0,
            )
            if st_c == 200 and snap.get("overall_status") == "ok":
                self.robot_error_streak = 0
                return {"status": "ok", "robot_id": rid, "snap": snap}

        if snap.get("overall_status") != "error":
            self.robot_error_streak = 0
            return {"status": str(snap.get("overall_status") or "warn"), "robot_id": rid, "snap": snap}

        # Active retry using Studio's safe auto-fix endpoint
        self._last_healthy_logged = False
        try:
            fix_code, fixed_snap = self._http(
                f"{self.studio_url}/api/robots/{encoded_rid}/health/autofix",
                method="POST",
                payload={},
                timeout=20.0,
            )
            if fix_code == 200 and isinstance(fixed_snap, dict):
                snap = fixed_snap
        except Exception as exc:
            log.warning("Auto-fix retry request error for %s: %s", rid, exc)

        if snap.get("overall_status") != "error":
            self.robot_error_streak = 0
            log.info("Robot %s recovered after auto-fix retry: %s", rid, snap.get("summary"))
            return {"status": "recovered_robot", "robot_id": rid, "snap": snap}

        self.robot_error_streak += 1
        if self.robot_error_streak < self.max_retries:
            log.warning(
                "Robot %s still in error after auto-fix (%d/%d): %s",
                rid,
                self.robot_error_streak,
                self.max_retries,
                snap.get("summary"),
            )
            return {
                "status": "retrying_robot",
                "robot_id": rid,
                "streak": self.robot_error_streak,
                "snap": snap,
            }

        studio_handoff = snap.get("handoff") or {}
        skip = self._can_handoff(now, studio_handoff)
        if skip:
            return {"status": "cooldown", "robot_id": rid, "skip_reason": skip, "snap": snap}

        issues = snap.get("issues") or []
        reason = str(issues[0] if issues else snap.get("summary") or "Persistent connection/robot error")
        try:
            esc_code, esc_body = self._http(
                f"{self.studio_url}/api/robots/{encoded_rid}/health/escalate",
                method="POST",
                payload={
                    "reason": reason,
                    "trigger": "connection_agent_retry_exhausted",
                    "force": False,
                },
                timeout=18.0,
            )
            if esc_code == 200 and isinstance(esc_body, dict) and esc_body.get("escalated"):
                handoff = esc_body.get("handoff") or {}
                self._last_handoff_at = float(handoff.get("ts") or now)
                self._last_handoff_id = handoff.get("conversation_id")
                log.warning("Handed off %s to agent %s via Studio", rid, self._last_handoff_id)
                return {"status": "escalated", "scope": "studio_api", "handoff": handoff}
            if esc_code == 200 and isinstance(esc_body, dict) and esc_body.get("skipped_reason"):
                return {"status": "cooldown", "skip_reason": esc_body["skipped_reason"]}
        except Exception as exc:
            log.warning("Studio /health/escalate failed (%s); falling back to direct agent handoff", exc)

        # Fallback: direct CreateConversation from connection_agent.py
        checks = snap.get("checks") or {}
        check_lines = "\n".join(
            f"- {k} [{(v or {}).get('status')}]: {(v or {}).get('detail')}"
            for k, v in checks.items()
            if isinstance(v, dict)
        )
        title = f"RUA Connection Agent Handoff: {rid} ({snap.get('overall_status')})"
        prompt = (
            "Connection Monitor Agent Escalation (Direct Fallback)\n\n"
            f"Robot ID: {rid}\n"
            f"Studio URL: {self.studio_url}\n"
            f"Workspace: {REPO_ROOT}\n"
            f"Failed Retries: {self.robot_error_streak}/{self.max_retries}\n"
            f"Reason: {reason}\n\n"
            f"Subsystem Checks:\n{check_lines}\n\n"
            f"Issues: {issues}\n\n"
            "Instructions:\n"
            f"1. Diagnose with `bash scripts/check_robot.sh` or `curl -s {self.studio_url}/api/robots/{rid}/health`.\n"
            "2. Fix safe issues, verify health, and post a note to "
            f"`POST {self.studio_url}/api/robots/{rid}/health/note`.\n"
            "3. Safety: Never move joints or override physical safety interlocks unprompted."
        )
        try:
            created = self._direct_agent_handoff(title=title, prompt=prompt, now=now)
            log.warning("Direct agent handoff created: %s", created["conversation_id"])
            return {"status": "escalated", "scope": "direct_fallback", "handoff": created}
        except Exception as exc:
            log.error("Direct agent fallback handoff failed: %s", exc)
            return {"status": "handoff_failed", "error": str(exc)}


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Constant polling agent for RUA robot connection health + agent handoff."
    )
    parser.add_argument("--studio-url", default="http://127.0.0.1:8795", help="Local RUA Studio base URL")
    parser.add_argument("--robot-id", default=None, help="Target robot ID (defaults to Studio monitored robot)")
    parser.add_argument("--interval", type=float, default=5.0, help="Polling interval in seconds (default: 5.0)")
    parser.add_argument("--max-retries", type=int, default=3, help="Failed retry attempts before agent escalation")
    parser.add_argument("--cooldown", type=float, default=180.0, help="Cooldown seconds between agent handoffs")
    parser.add_argument("--model", default="gpt-6.3-astra", help="Model for handoff conversations (default: gpt-6.3-astra)")
    parser.add_argument("--probe-camera", action="store_true", help="Include active JPEG camera probe on checks")
    parser.add_argument("--no-ensure-server", action="store_true", help="Do not restart local app.py if unreachable")
    parser.add_argument("--once", action="store_true", help="Run a single poll/retry cycle and exit")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    job = ConnectionMonitorJob(
        studio_url=args.studio_url,
        robot_id=args.robot_id,
        interval_sec=args.interval,
        max_retries=args.max_retries,
        cooldown_sec=args.cooldown,
        handoff_model=args.model,
        ensure_server=not args.no_ensure_server,
        probe_camera=args.probe_camera,
    )

    if args.once:
        res = job.run_cycle()
        print(json.dumps({"cycle": res}, indent=2, default=str))
        return 0 if res.get("status") in ("ok", "recovered_server", "recovered_robot", "waiting_robot") else 1

    running = True

    def _stop(_sig: int, _frame: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    log.info(
        "Started constant connection monitor (studio=%s, interval=%.1fs, max_retries=%d, cooldown=%.0fs)",
        job.studio_url,
        job.interval_sec,
        job.max_retries,
        job.cooldown_sec,
    )
    while running:
        try:
            res = job.run_cycle()
            log.debug("Cycle result: %s", res.get("status"))
        except Exception as exc:
            log.exception("Unhandled monitor cycle error: %s", exc)
        # Sleep in short slices so SIGINT/SIGTERM exits promptly
        deadline = time.monotonic() + job.interval_sec
        while running and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
    log.info("Connection monitor stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
