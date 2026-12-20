# Deep Technical Analysis: RUA SDK Architecture & Web Studio Integration

## 1. Runtime & SDK Environment Analysis

Inspection of the local workstation and RUA installation revealed:
- **Installed RUA CLI (`rua 0.3.0`)**: Installed at `~/.local/bin/rua`, signed into Hebbian RUA Cloud (`https://api.hebbianrobotics.com/`) with active robot selection in `~/.config/rua/robot.json` (`3a5b6731-c72f-4524-bbf5-ad978ca9bc4e`, location `host2-robot23`).
- **Python Runtime Constraint**: System Python is `3.9.6` (`/usr/bin/python3`) with no `uv` or `node` installed locally, while the PyPI `hebbian-rua` wheel requires CPython `>= 3.12` (because it bundles a PyO3 native extension around the Rust SDK).
- **Zero-Dependency SDK Bridge Solution**: Rather than requiring external toolchain installs before running, `rua_sdk_bridge.py` implements the exact RUA SDK wire protocol directly in standard-library Python 3.9+ using short-lived OAuth tokens minted via `rua auth token --api-url ...` (or `RUA_API_TOKEN` / loopback HTTP), automatically refreshing 60 seconds prior to `expires_at` and never exposing tokens to the browser.

## 2. Critical RUA Wire Protocol Findings

Inspecting both the live RUA Cloud responses and the upstream `Hebbian-Robotics/rua` contracts uncovered several non-obvious protocol invariants that shaped the web app:

1. **Cloudflare Header Enforcement (`User-Agent` & `X-Rua-Client-Version`)**:
   - Python's default `User-Agent: Python-urllib/...` receives HTTP `403 (error code: 1010)` from Cloudflare in front of `api.hebbianrobotics.com`.
   - Sending `User-Agent: hebbian-rua/0.3.0` and `X-Rua-Client-Version: 0.3.0` resolves this cleanly across all REST and SSE endpoints.

2. **Arm Identifier Mapping (`arms[].name` vs `arms[].role`)**:
   - `GET /v1/robots` reports `arms[0].name = "host2-robot23-arm1"` alongside `arms[0].role = "host2-robot1-arm1"`.
   - Inside `/state`, `/jobs/compile`, `/commands`, and `/job-runs`, the controller expects the controller arm name (`state.arms[].arm`, i.e., `host2-robot1-arm1`). Always keying commands and jobs off `state.arms[].arm` prevents arm-lookup mismatches.

3. **Strict Split Between `/commands` and `/job-runs`**:
   - Per `contracts/src/server/server_api.rs`, `POST /commands` only accepts `ControlCommand` (`enable`, `disable`, `stop`, `clear_fault`, `approve_recovery`) wrapped with `operation_id` and `server_instance_id`.
   - All motor motion (`MoveGoal::Joints`, `MoveGoal::Pose`, `JobGripper`, `JobRehome`, `JobProgram::Interactive`) **must** go through `POST /job-runs` with a unique `request_id`, non-blank `purpose`, `server_instance_id`, and `expected_revisions` fencing.
   - `stop` intentionally omits `expected_revision` so emergency stops are always accepted even if an arm revision advanced mid-fault.

4. **Mandatory Session Keepalive Stream (`session/connections/{id}/live`)**:
   - `POST /session/connect` issues a `connection_id` and requires `record: true` when `capabilities.recording_required` is `true` (as observed on `host2-robot23`).
   - Per `sdk/src/session.rs`, the RUA server drops a client connection after **30 seconds** unless the client holds `GET /v1/robots/{id}/session/connections/{connection_id}/live` open AND includes `X-Rua-Connection: <connection_id>` on subsequent power and job requests.
   - `RuaSdkClient` runs a dedicated daemon keepalive thread per active connection and broadcasts server `session` SSE updates to connected browser tabs.

5. **Calibrated Hardware Limits vs. Generic URDF Limits**:
   - The URDF served at `GET /model/{arm}/robot.urdf` lists nominal limits (e.g., `elbow_flex: [-96.8°, +96.8°]`), whereas the live physical robot's LeRobot calibration profile enforces asymmetric calibrated bounds.
   - By probing `POST /jobs/compile` with a zero-move non-mutating check at bootstrap, `RuaSdkClient` extracts `artifact.targets[arm].joint_limits`, `max_joint_speed`, and `trajectory_limits` directly from the controller:
     - `shoulder_pan`: `[-114.99°, +112.12°]`
     - `shoulder_lift`: `[-106.85°, +102.33°]`
     - `elbow_flex`: `[-104.54°, +88.03°]`
     - `wrist_flex`: `[-108.37°, +98.08°]`
     - `wrist_roll`: `[-169.23°, +168.80°]`
   - Notably, at rest `elbow_flex` sits at `88.2°` (`1.5395 rad`), slightly above its `88.03°` (`1.5364 rad`) upper limit; the UI clamps synced targets safely inside calibrated limits so slider dispatches do not trigger compiler range rejections.

6. **Multi-Room Camera Streaming (`shared_cameras` + JPEG Fallback)**:
   - On `host2-robot23`, `GET /media/access-token` returns a primary LiveKit room token **and** a `shared_cameras` entry for `host2_arm23_wrist` with its own room token on `wss://rua-production-hebbian.livekit.cloud`.
   - The frontend connects `LivekitClient.Room` to both the primary room and every `shared_cameras` room concurrently, while providing a seamless non-overlapping JPEG frame stream (`GET /api/robots/{id}/cameras/{name}`) and MJPEG fallback if WebRTC is blocked or toggled.
   - `POST /media/camera-invites` lets operators add phone/tablet/laptop cameras via QR code right inside the app, automatically surfacing new feeds in the All Cameras grid.

7. **Live URDF + 16 STL Mesh Proxying in the Main Frame**:
   - The server exposes `GET /v1/robots/{id}/model/{arm}/robot.urdf` and all 16 referenced STL meshes (`soft-gripper-camera/*.stl`, SO-101 links, and STS3215 servos).
   - `twin3d.js` builds a live Three.js kinematic chain showing **Measured**, **Commanded**, and **Target/Preview** overlays alongside the table surface guard (`Z = 0m`, `leeway = 0.01m`), with a built-in zero-dependency 3D Kinematic Canvas fallback using `tool.model_points` if offline.
