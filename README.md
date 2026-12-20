# RUA Studio — All Cameras, Motor Sliders, Camera Sync & Telemetry Web App

A zero-dependency local web application integrating directly with **Hebbian RUA** (`https://api.hebbianrobotics.com` or local `http://127.0.0.1:8792`) to inspect live cameras, monitor 10 Hz arm/motor telemetry, visualize a 3D URDF + STL digital twin in the Main Frame, synchronize multi-camera feeds to UTC, and control robot joints, gripper, and Cartesian poses safely.

> **Autonomy Module:** The sorting metrology, vision, station policy, and universal pick-and-place package is distributed as an encrypted, access-controlled archive in [`autonomy-module.tar.gz.enc`](autonomy-module.tar.gz.enc) (verified by [`autonomy-module.sha256`](autonomy-module.sha256)). All Studio web server, SDK bridge, LiveKit camera sync, SNTP clock discipline, 3D digital twin, and OpenAI client code is included directly in this repository.

## Quick Start

Ensure you are signed into RUA CLI (already configured if `rua auth status` succeeds), or set `RUA_API_TOKEN` / `RUA_API_URL`:

```bash
python3 app.py
```

Open **http://127.0.0.1:8795/** (auto-opens by default; pass `--no-browser` or `--port 8796` to customize).

New Studio processes start with **automatic recovery off**. This prevents background session connections, fault clearing, power restoration and remote auto-fix requests. Manual controls are still available. `--auto-recovery` explicitly opts into automatic recovery.

### Optional Flags

```bash
python3 app.py --port 8795 --api-url https://api.hebbianrobotics.com --robot host2-robot23
```

## Key Capabilities

- **Main Frame (Telemetry & Control)**:
  - Toggle between **Split (3D Twin + cameras)**, **3D Twin**, and **Camera** modes.
  - Real-time Three.js URDF + STL digital twin (proxied from RUA `/model/{arm}/...`) showing **Measured**, **Commanded**, and **Slider/IK Preview** ghost poses + table surface guard, with automatic built-in 3D Kinematic Canvas fallback.
  - Live HUD readout (`Tool XYZ mm`, `Jaw Yaw`, `Degrees from down`, `Gripper %`, `Command outcome`) and 60fps Canvas oscilloscope charts (`Joint Angles °`, `Velocity °/s & Effort %`, `Gripper %`).
- **All Cameras Wall & UTC Sync**:
  - Streams **LiveKit WebRTC** video with automatic or manual **JPEG Stream** fallback, **Pin to Main Frame**, **Snapshot Download**, **Fullscreen**, and **`+ Cam` Timestamped QR Invites** for phones/webcams.
  - **Timestamped Camera Publisher (`/cam/`, HTTPS on `:8443`)**: Adapted from [Hebbian-Robotics/livekit-cameras](https://github.com/Hebbian-Robotics/livekit-cameras) (`b7a671d`, MIT), enabling per-frame `userTimestamp` + `frameId` (`LKTS` packet trailer) synced to a multi-server SNTPv4 UTC reference. See [CAMERA_SYNC.md](CAMERA_SYNC.md).
- **Motor Values & Sliders**:
  - Per-joint sliders bounded by **calibrated RUA compiler limits**, with live measured ticks, velocity (`°/s`), effort bars (`%`), micro-nudges, non-moving `/jobs/compile` validation, Cartesian IK Pose Preview (`/pose_previews`), and Interactive Follow.
- **OpenAI Client (`openai_client.py`)**:
  - Zero-dependency OpenAI API wrapper reading `OPENAI_API_KEY` from `.env` or environment variables.
- **RUA Safety & Session Lifecycle**:
  - Holds `GET /session/connections/{id}/live` keepalive automatically while connected.
  - Top-bar **Connect / Disconnect**, **Enable Arm**, **Disable (Home)**, **Disable In Place**, **Clear Fault**, **Approve Recovery**, and **E-STOP** (`Escape` shortcut).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Installing the Autonomy Module (Authorized Teammates)

Verify the checksum and decrypt with the shared team passphrase (never committed to Git):

```bash
shasum -a 256 -c autonomy-module.sha256
openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -in autonomy-module.tar.gz.enc -out autonomy-module.tar.gz
tar -xzf autonomy-module.tar.gz
```
