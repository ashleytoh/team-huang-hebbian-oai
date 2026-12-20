import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request

from app import RuaWebServer
from rua_sdk_bridge import RuaApiError, RuaConfig, RuaSdkClient, parse_urdf_metadata
from scripts.connection_agent import ConnectionMonitorJob


SAMPLE_URDF = """<?xml version='1.0' encoding='utf-8'?>
<robot name="so101_test">
  <link name="base_link">
    <visual>
      <origin xyz="0 0 0" rpy="0 0 0"/>
      <geometry><mesh filename="base_so101_v2.stl"/></geometry>
      <material name="3d_printed"><color rgba="1.0 0.82 0.12 1.0"/></material>
    </visual>
  </link>
  <link name="shoulder_link"/>
  <joint name="shoulder_pan" type="revolute">
    <parent link="base_link"/>
    <child link="shoulder_link"/>
    <origin xyz="0.0388 0 0.0624" rpy="3.14159 0 -3.14159"/>
    <axis xyz="0 0 1"/>
    <limit lower="-1.91986" upper="1.91986" velocity="10" effort="10"/>
  </joint>
</robot>
"""


class RuaBridgeTests(unittest.TestCase):
    def test_parse_urdf_metadata_extracts_joints_and_meshes(self) -> None:
        meta = parse_urdf_metadata(SAMPLE_URDF)
        self.assertEqual(meta["robot_name"], "so101_test")
        self.assertEqual(meta["meshes"], ["base_so101_v2.stl"])
        pan = meta["joints"]["shoulder_pan"]
        self.assertEqual(pan["type"], "revolute")
        self.assertAlmostEqual(pan["lower_deg"], -110.0, places=1)
        self.assertAlmostEqual(pan["upper_deg"], 110.0, places=1)
        self.assertEqual(pan["origin_xyz"], [0.0388, 0.0, 0.0624])

    def test_get_model_asset_blocks_path_traversal(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        with self.assertRaises(RuaApiError) as ctx:
            sdk.get_model_asset("r1", "arm", "../secret.txt")
        self.assertEqual(ctx.exception.status, 400)

    def test_send_control_command_omits_revision_for_stop_and_includes_for_enable(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        sdk._instance_cache["r1"] = "inst-123"
        calls = []

        def fake_req(path, *, method="GET", json_body=None, robot_id=None, timeout=15.0):
            if path.endswith("/instance"):
                return {"id": "inst-123"}
            calls.append((path, method, json_body))
            return {"status": "accepted", "records": []}

        with patch.object(sdk, "request_json", side_effect=fake_req):
            sdk.send_control_command(
                "r1", arm="arm1", command={"kind": "stop"}, expected_revision=7
            )
            sdk.send_control_command(
                "r1", arm="arm1", command={"kind": "enable"}, expected_revision=7
            )

        self.assertEqual(len(calls), 2)
        stop_body = calls[0][2]
        enable_body = calls[1][2]
        self.assertNotIn("expected_revision", stop_body)
        self.assertEqual(stop_body["command"], {"kind": "stop"})
        self.assertEqual(enable_body["expected_revision"], 7)
        self.assertEqual(enable_body["command"], {"kind": "enable"})

    def test_http_server_health_and_static_index(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        server = RuaWebServer(("127.0.0.1", 0), sdk)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                self.assertEqual(r.status, 200)
                health = json.loads(r.read().decode("utf-8"))
                self.assertTrue(health["ok"])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                self.assertEqual(r.status, 200)
                html = r.read().decode("utf-8")
                self.assertIn("Main Frame", html)
                self.assertIn("spotlight-media-slot", html)
                self.assertNotIn("All Cameras", html)
                self.assertNotIn("cameras-grid", html)
                self.assertIn("Motor Values", html)
                self.assertIn("health-pill-btn", html)
                self.assertIn("tab-health", html)
                self.assertIn('id="chk-auto-follow" checked', html)
                self.assertIn('id="chk-cart-auto-follow" checked', html)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/app.js", timeout=5) as r:
                self.assertEqual(r.status, 200)
                js = r.read().decode("utf-8")
                self.assertIn("autoFollowOnRelease: true", js)
                self.assertIn("function bindRangeRelease(", js)
                self.assertIn("async function dispatchSliderRelease(", js)
                self.assertIn("function applyHealthToUI(", js)
                self.assertIn("adaptiveStream: false", js)
                self.assertIn("VideoQuality.HIGH", js)
                self.assertIn("function updateCameraResolutionUI(", js)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/styles.css", timeout=5) as r:
                self.assertEqual(r.status, 200)
                css = r.read().decode("utf-8")
                self.assertIn("object-fit: contain;", css)
                self.assertIn(".spotlight-media-slot", css)
        finally:
            server.shutdown()
            sdk.close()
            server.server_close()

    def test_send_control_command_refreshes_stale_instance_id_on_409(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        sdk._update_instance_cache("r1", "old-inst")
        seen_instances = []

        def fake_req(path, *, method="GET", json_body=None, robot_id=None, timeout=15.0):
            if path.endswith("/instance"):
                return {"id": "new-inst"}
            if path.endswith("/commands"):
                seen_instances.append(json_body["server_instance_id"])
                if json_body["server_instance_id"] == "old-inst":
                    raise RuaApiError(409, "server_instance_id mismatch")
                return {"status": "accepted"}
            return {}

        with patch.object(sdk, "request_json", side_effect=fake_req):
            res = sdk.send_control_command("r1", arm="arm1", command={"kind": "enable"}, expected_revision=2)

        self.assertEqual(res["status"], "accepted")
        self.assertEqual(seen_instances, ["old-inst", "new-inst"])
        sdk.close()

    def test_get_bootstrap_degrades_gracefully_on_partial_errors(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)

        def fake_req(path, *, method="GET", json_body=None, robot_id=None, timeout=15.0):
            if path == "/v1/robots":
                return [{"id": "r1", "readiness": "ready", "cameras": []}]
            if path.endswith("/state"):
                return {"arms": [{"arm": "arm1", "mode": "disabled", "measured_joints": [0.0] * 5}], "joint_names": ["j1", "j2", "j3", "j4", "j5"]}
            if path.endswith("/cameras") or path.endswith("/media/status"):
                raise RuaApiError(502, "upstream media down")
            if path.endswith("/instance"):
                return {"id": "inst-1"}
            return {}

        with patch.object(sdk, "request_json", side_effect=fake_req), patch.object(
            sdk, "get_model_asset", side_effect=RuaApiError(404, "missing urdf")
        ), patch.object(sdk.get_relay("r1"), "ensure_running"), patch.object(sdk.health, "ensure_monitored"):
            boot = sdk.get_bootstrap("r1")

        self.assertEqual(boot["robot_id"], "r1")
        self.assertIn("arm1", boot["arm_profiles"])
        self.assertTrue(any("cameras" in e for e in boot["bootstrap_errors"]))
        sdk.close()

    def test_health_monitor_autofixes_instance_session_and_safe_fault_but_not_recovery_interlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "health_log.json"
            cfg = RuaConfig(
                api_url="http://127.0.0.1:8792",
                default_robot="r1",
                rua_bin=None,
                native_sdk_installed=False,
            )
            sdk = RuaSdkClient(cfg, health_log_path=log_path)
            sdk._update_instance_cache("r1", "old-inst")
            with sdk._sessions_lock:
                sdk._desired_sessions["r1"] = {
                    "desired": True,
                    "client_name": "Test Client",
                    "record": True,
                    "manual_disconnect": False,
                }

            state_mode = {"mode": "faulted", "fault": "No feedback from the arm yet", "interlocks": []}
            cleared_cmds = []

            def fake_req(path, *, method="GET", json_body=None, robot_id=None, timeout=15.0):
                if path == "/v1/robots":
                    return [{
                        "id": "r1",
                        "readiness": "ready",
                        "arms": [{"name": "r1-arm1", "role": "arm1", "feedback_fresh": True, "feedback_age_ms": 20}],
                    }]
                if path.endswith("/state"):
                    return {
                        "arms": [{
                            "arm": "arm1",
                            "mode": state_mode["mode"],
                            "fault": state_mode["fault"],
                            "interlocks": state_mode["interlocks"],
                            "revision": 3,
                            "measured_joint_efforts": [5.0, -4.0],
                        }]
                    }
                if path.endswith("/instance"):
                    return {"id": "live-inst-2"}
                if path.endswith("/session"):
                    return {"id": "sess-1", "clients": []}
                if path.endswith("/cameras"):
                    return [{"name": "cam1", "available": True}]
                if path.endswith("/commands"):
                    cleared_cmds.append(json_body["command"]["kind"])
                    state_mode["mode"] = "disabled"
                    state_mode["fault"] = None
                    return {"status": "accepted"}
                return {}

            with patch.object(sdk, "request_json", side_effect=fake_req), patch.object(
                sdk, "get_camera_jpeg", return_value=(b"\xff\xd8\xff\xe0" + b"0" * 200, "123")
            ), patch.object(
                sdk,
                "connect_session",
                side_effect=lambda rid, **kw: sdk._sessions.setdefault(
                    "r1",
                    type(
                        "H",
                        (),
                        {
                            "connected": True,
                            "connection_id": "conn-reconnected",
                            "session": {},
                            "last_error": None,
                            "stop_event": threading.Event(),
                        },
                    )(),
                )
                and {"connection_id": "conn-reconnected"},
            ), patch.object(sdk.health, "ensure_monitored"):
                relay = sdk.get_relay("r1")
                relay._stream_connected = True
                relay._last_state_at = time.time()
                relay._thread = type("T", (), {"is_alive": lambda self: True})()

                snap = sdk.health.run_check("r1", auto_fix=True, probe_camera=True, trigger="manual_autofix")

            self.assertEqual(snap["overall_status"], "ok")
            self.assertEqual(cleared_cmds, ["clear_fault"])
            self.assertTrue(any("server_instance_id" in f for f in snap["fixes_applied"]))
            self.assertTrue(any("Reconnected dropped RUA session" in f for f in snap["fixes_applied"]))
            self.assertTrue(any("Cleared transient fault" in f for f in snap["fixes_applied"]))
            self.assertTrue(log_path.is_file())

            state_mode["mode"] = "faulted"
            state_mode["fault"] = "Overcurrent trip"
            state_mode["interlocks"] = [{"kind": "recovery_approval_required"}]
            cleared_cmds.clear()

            with patch.object(sdk, "request_json", side_effect=fake_req), patch.object(
                sdk, "get_camera_jpeg", return_value=(b"\xff\xd8\xff\xe0" + b"0" * 200, "123")
            ), patch.object(sdk.health, "ensure_monitored"):
                relay._last_state_at = time.time()
                snap2 = sdk.health.run_check("r1", auto_fix=True, probe_camera=False, trigger="watchdog")

            self.assertEqual(snap2["overall_status"], "error")
            self.assertEqual(cleared_cmds, [])
            self.assertTrue(any("physical check" in i for i in snap2["issues"]))
            sdk.close()

    def test_http_health_note_and_config_endpoints(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        server = RuaWebServer(("127.0.0.1", 0), sdk)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            note_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/robots/r1/health/note",
                data=json.dumps({"kind": "info", "message": "Verified cables & PSU"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(note_req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                payload = json.loads(r.read().decode("utf-8"))
                self.assertEqual(payload["entry"]["message"], "Verified cables & PSU")

            cfg_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/robots/r1/health/config",
                data=json.dumps({"auto_enable_arm": True, "interval_sec": 5.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(cfg_req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                cfg_res = json.loads(r.read().decode("utf-8"))
                self.assertTrue(cfg_res["config"]["auto_enable_arm"])
                self.assertEqual(cfg_res["config"]["interval_sec"], 5.0)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                health_res = json.loads(r.read().decode("utf-8"))
                self.assertTrue(health_res["app_version"])
        finally:
            server.shutdown()
            sdk.close()
            server.server_close()

    def test_auto_connect_session_respects_manual_disconnect_and_restores_power(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        connects = []
        cmds = []
        cam_list = [[{"name": "cam1", "available": True}], [{"name": "cam1", "available": True}, {"name": "cam2", "available": True}]]
        cam_idx = {"i": 0}
        arm_mode = {"mode": "holding"}

        def fake_req(path, *, method="GET", json_body=None, robot_id=None, timeout=15.0):
            if path == "/v1/robots":
                return [{
                    "id": "r1",
                    "readiness": "ready",
                    "arms": [{"name": "r1-arm1", "role": "arm1", "feedback_fresh": True, "feedback_age_ms": 15}],
                }]
            if path.endswith("/state"):
                return {
                    "arms": [{
                        "arm": "arm1",
                        "mode": arm_mode["mode"],
                        "fault": None,
                        "interlocks": [],
                        "revision": 1,
                        "measured_joint_efforts": [1.0],
                    }]
                }
            if path.endswith("/instance"):
                return {"id": "inst-1"}
            if path.endswith("/capabilities"):
                return {"recording": True, "recording_required": True}
            if path.endswith("/session"):
                return {"id": "s1", "clients": []}
            if path.endswith("/cameras"):
                return cam_list[cam_idx["i"]]
            if path.endswith("/commands"):
                cmds.append(json_body["command"]["kind"])
                if json_body["command"]["kind"] == "enable":
                    arm_mode["mode"] = "holding"
                return {"status": "accepted"}
            return {}

        def fake_connect(rid, **kw):
            connects.append(rid)
            holder = type(
                "H",
                (),
                {"connected": True, "connection_id": f"c-{len(connects)}", "session": {"id": "s1"}, "last_error": None, "stop_event": threading.Event()},
            )()
            sdk._sessions[rid] = holder
            sdk._desired_sessions[rid] = {"desired": True, "manual_disconnect": False, "record": True}
            return {"connection_id": holder.connection_id, "session": holder.session}

        with patch.object(sdk, "request_json", side_effect=fake_req), patch.object(
            sdk, "connect_session", side_effect=fake_connect
        ), patch.object(
            sdk, "get_camera_jpeg", return_value=(b"\xff\xd8\xff\xe0" + b"0" * 200, "1")
        ), patch.object(sdk.health, "ensure_monitored"):
            relay = sdk.get_relay("r1")
            relay._stream_connected = True
            relay._last_state_at = time.time()
            relay._thread = type("T", (), {"is_alive": lambda self: True})()

            # 1. Watchdog auto-connects on first run and observes arm holding
            snap1 = sdk.health.run_check("r1", auto_fix=True, probe_camera=False, trigger="watchdog")
            self.assertEqual(len(connects), 1)
            self.assertTrue(snap1["checks"]["session"]["connected"])
            rev1 = snap1["checks"]["cameras"]["cameras_revision"]

            # 2. Arm drops to disabled after a blip + new camera appears -> power restored + cameras_revision incremented
            arm_mode["mode"] = "disabled"
            cam_idx["i"] = 1
            relay._last_state_at = time.time()
            snap2 = sdk.health.run_check("r1", auto_fix=True, probe_camera=False, trigger="watchdog")
            self.assertIn("enable", cmds)
            self.assertEqual(snap2["checks"]["cameras"]["cameras_revision"], rev1 + 1)

            # 3. Manual disconnect is respected by watchdog (does NOT auto-reconnect)
            sdk.disconnect_session("r1")
            relay._last_state_at = time.time()
            snap3 = sdk.health.run_check("r1", auto_fix=True, probe_camera=False, trigger="watchdog")
            self.assertEqual(len(connects), 1)
            self.assertFalse(snap3["checks"]["session"]["connected"])
        sdk.close()

    def test_relay_restart_and_400_clears_stale_run_cursor(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        relay = sdk.get_relay("r1")
        relay._run_cursor = "stale-cursor"
        relay._last_event_id = "stale-evt"
        with patch.object(relay, "_start_thread_locked"):
            relay.restart()
        self.assertIsNone(relay._run_cursor)
        self.assertIsNone(relay._last_event_id)
        sdk.close()

    def test_health_watchdog_retries_then_escalates_to_agent_and_respects_cooldown(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)
        readiness = {"val": "offline"}

        def mock_request(path: str, *, method: str = "GET", json_body=None, **kwargs):
            if path == "/v1/robots":
                arms = [{"arm": "arm1", "feedback_fresh": True, "feedback_age_ms": 40}] if readiness["val"] == "ready" else []
                return [{"id": "r1", "alias": "arm-test", "readiness": readiness["val"], "arms": arms}]
            if path == "/v1/robots/r1/state":
                if readiness["val"] == "ready":
                    return {
                        "readiness": "ready",
                        "arms": [
                            {
                                "arm": "arm1",
                                "mode": "holding",
                                "feedback_fresh": True,
                                "measured_joint_efforts": [1.0],
                            }
                        ],
                    }
                return {
                    "readiness": readiness["val"],
                    "arms": [],
                }
            if path == "/v1/robots/r1/cameras":
                return []
            if path == "/v1/robots/r1/capabilities":
                return {"recording_required": False}
            if path == "/v1/robots/r1/session/connect":
                return {
                    "connection_id": "conn-r1",
                    "session": {"id": "sess-r1"},
                    "instance": {"id": "inst-1"},
                }
            if path.endswith("/session/keepalive") or path.endswith("/session/disconnect"):
                return {"status": "ok"}
            return {}

        created_calls = []

        class FakeResp:
            def __init__(self, payload: dict) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def readline(self) -> bytes:
                time.sleep(0.02)
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=10.0):
            url = req.full_url
            if "/session/connections/" in url and url.endswith("/live"):
                return FakeResp({})
            payload = json.loads((req.data or b"{}").decode("utf-8"))
            if url.endswith("/CreateConversation"):
                created_calls.append(payload)
                return FakeResp({"conversation": {"id": f"conv-agent-{len(created_calls)}"}})
            if url.endswith("/GetConversation"):
                return FakeResp({"id": payload["conversationId"], "state": {"runState": "RUN_STATE_RUNNING"}})
            raise AssertionError(f"Unexpected URL: {url}")

        fake_env = {
            "AGENT_HANDOFF_ADDRESS": "127.0.0.1:59999",
            "AGENT_HANDOFF_TOKEN": "tok-123",
            "AGENT_HANDOFF_PROJECT_ID": "proj-abc",
        }
        relay = sdk.get_relay("r1")
        with patch.object(sdk, "request_json", side_effect=mock_request), patch.object(
            sdk.health, "ensure_monitored"
        ), patch.object(
            relay,
            "snapshot_status",
            return_value={
                "connected": True,
                "thread_alive": True,
                "last_state_at": time.time(),
                "frames_received": 10,
                "server_instance_id": "inst-1",
            },
        ), patch.dict(os.environ, fake_env, clear=False), patch(
            "rua_sdk_bridge.urllib.request.urlopen", side_effect=fake_urlopen
        ):
            sdk.health.update_config(
                "r1",
                {
                    "auto_handoff_agent": True,
                    "handoff_retry_threshold": 3,
                    "handoff_cooldown_sec": 120.0,
                },
            )
            # Attempts 1 & 2: retrying, must not escalate yet
            s1 = sdk.health.tick_robot("r1")
            s2 = sdk.health.tick_robot("r1")
            self.assertEqual(s1["handoff"]["unhealthy_streak"], 1)
            self.assertEqual(s2["handoff"]["unhealthy_streak"], 2)
            self.assertEqual(len(created_calls), 0)

            # Attempt 3: retry threshold reached -> escalate once to agent
            s3 = sdk.health.tick_robot("r1")
            self.assertEqual(s3["handoff"]["unhealthy_streak"], 3)
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(created_calls[0]["projectId"], "proj-abc")
            self.assertIn("arm-test", created_calls[0]["title"])
            self.assertEqual(s3["handoff"]["last_handoff"]["conversation_id"], "conv-agent-1")

            # Attempt 4: cooldown/active thread suppresses duplicate handoff
            s4 = sdk.health.tick_robot("r1")
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(s4["handoff"]["unhealthy_streak"], 4)

            # Robot recovers -> unhealthy_streak resets to 0
            readiness["val"] = "ready"
            s5 = sdk.health.tick_robot("r1")
            self.assertEqual(s5["overall_status"], "ok")
            self.assertEqual(s5["handoff"]["unhealthy_streak"], 0)
        sdk.close()

    def test_http_health_escalate_endpoint(self) -> None:
        cfg = RuaConfig(
            api_url="http://127.0.0.1:8792",
            default_robot="r1",
            rua_bin=None,
            native_sdk_installed=False,
        )
        sdk = RuaSdkClient(cfg)

        def mock_request(path: str, *, method: str = "GET", body=None, timeout: float = 20.0):
            if path == "/v1/robots":
                return [{"id": "r1", "alias": "arm-http", "readiness": "ready"}]
            if path == "/v1/robots/r1/state":
                return {"readiness": "ready", "arms": []}
            if path == "/v1/robots/r1/cameras":
                return []
            return {}

        sdk.get_relay("r1")._running = True
        sdk.get_relay("r1")._last_state_at = time.time()

        server = RuaWebServer(("127.0.0.1", 0), sdk)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with patch.object(sdk, "request_json", side_effect=mock_request), patch.object(
                sdk.health, "ensure_monitored"
            ), patch(
                "rua_sdk_bridge.create_agent_conversation",
                return_value={
                    "conversation_id": "conv-http-99",
                    "url": "conversation://conv-http-99",
                    "title": "Manual Escalation",
                    "model": "gpt-6.3-astra",
                    "created_at": time.time(),
                },
            ):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/robots/r1/health/escalate",
                    data=json.dumps({"reason": "user requested handoff", "force": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["escalated"])
                self.assertEqual(body["handoff"]["conversation_id"], "conv-http-99")
                self.assertEqual(body["health"]["handoff"]["last_handoff"]["conversation_id"], "conv-http-99")
        finally:
            server.shutdown()
            server.server_close()
            sdk.close()

    def test_connection_agent_retries_and_hands_off(self) -> None:
        # 1. Robot unhealthy across retries -> escalates via Studio API & respects cooldown
        esc_calls = []

        def http_robot(url: str, *, method: str = "GET", payload=None, timeout: float = 12.0):
            if url.endswith("/api/health"):
                return 200, {"ok": True, "monitored_robots": [{"robot_id": "r1", "overall_status": "error"}]}
            if url.endswith("/api/robots/r1/health"):
                return 200, {
                    "robot_id": "r1",
                    "overall_status": "error",
                    "summary": "Robot controller is offline",
                    "issues": ["Robot controller is offline"],
                    "handoff": {},
                }
            if url.endswith("/api/robots/r1/health/autofix"):
                return 200, {
                    "robot_id": "r1",
                    "overall_status": "error",
                    "summary": "Robot controller is offline",
                    "issues": ["Robot controller is offline"],
                    "handoff": {},
                }
            if url.endswith("/api/robots/r1/health/escalate"):
                esc_calls.append(payload)
                return 200, {
                    "escalated": True,
                    "handoff": {"conversation_id": "conv-agent-1", "ts": time.time()},
                }
            raise AssertionError(f"Unexpected call: {method} {url}")

        job = ConnectionMonitorJob(
            studio_url="http://127.0.0.1:8795",
            robot_id="r1",
            max_retries=2,
            cooldown_sec=180.0,
            http_fn=http_robot,
            run_state_fn=lambda _cid: "RUN_STATE_IDLE",
            sleep_fn=lambda _s: None,
        )
        r1 = job.run_cycle()
        self.assertEqual(r1["status"], "retrying_robot")
        self.assertEqual(len(esc_calls), 0)

        r2 = job.run_cycle()
        self.assertEqual(r2["status"], "escalated")
        self.assertEqual(r2["scope"], "studio_api")
        self.assertEqual(len(esc_calls), 1)

        r3 = job.run_cycle()
        self.assertEqual(r3["status"], "cooldown")
        self.assertEqual(len(esc_calls), 1)

        # 2. Studio server unreachable -> retries spawn, then direct agent handoff
        direct_calls = []
        spawns = []

        def http_down(_url: str, *, method: str = "GET", payload=None, timeout: float = 12.0):
            raise ConnectionRefusedError("refused")

        job_srv = ConnectionMonitorJob(
            studio_url="http://127.0.0.1:8795",
            max_retries=2,
            cooldown_sec=180.0,
            http_fn=http_down,
            spawn_server_fn=lambda: spawns.append(1) or 9999,
            create_agent_fn=lambda **kw: direct_calls.append(kw) or {"conversation_id": "conv-srv-1", "url": "conversation://conv-srv-1", "created_at": time.time()},
            run_state_fn=lambda _cid: "RUN_STATE_IDLE",
            sleep_fn=lambda _s: None,
        )
        s1 = job_srv.run_cycle()
        self.assertEqual(s1["status"], "retrying_server")
        self.assertEqual(len(spawns), 1)
        self.assertEqual(len(direct_calls), 0)

        s2 = job_srv.run_cycle()
        self.assertEqual(s2["status"], "escalated")
        self.assertEqual(s2["scope"], "server")
        self.assertEqual(len(spawns), 2)
        self.assertEqual(len(direct_calls), 1)


if __name__ == "__main__":
    unittest.main()
