# Timestamp-Enabled Camera Publisher & Multi-Camera Sync

Deep analysis, architecture, live validation results, and remaining limitations for RUA Studio's custom timestamp-enabled camera publisher and synchronization pipeline (implemented and validated on `2026-12-20` with **zero physical robot motion**).

---

## 1. Root-Cause Investigation

Inspecting [`Hebbian-Robotics/livekit-cameras`](https://github.com/Hebbian-Robotics/livekit-cameras) (`b7a671d`), [`Hebbian-Robotics/rua`](https://github.com/Hebbian-Robotics/rua), `livekit-client@2.26.3`, and live `host2-robot23` (`3a5b6731-c72f-4524-bbf5-ad978ca9bc4e`) traffic established why `overhead` and `wormeye` lacked capture timestamps:

1. **Upstream browser publisher omits frame metadata.** `livekit-cameras/src/phone-camera-session.ts` creates `new Room({ adaptiveStream: false, dynacast: false })` without `frameMetadata: { worker }` and calls `publishTrack(...)` without `frameMetadata: { timestamp: true, frameId: true }`. By contrast, the native Rust publisher (`native/publisher/src/publisher.rs:288-354`) sets `metadata_features.user_timestamp = true` (host receipt time in Unix microseconds; `frame_id: None`), which is why `host2_arm23_wrist` already had `x-captured-at-unix-ns`.
2. **Stock `livekit-client.fm.worker.js` uses unsynchronized `Date.now()`.** In `livekit-client@2.26.3`, the stock metadata worker writes an XOR-`0xFF` TLV trailer ending in `LKTS` (tag `1` = 8-byte `userTimestamp` in µs, tag `2` = 4-byte `frameId`, tag `3` = `userData`), stamping `BigInt(Date.now()) * 1000n` inside the sender-side encoded-frame transform (1 ms granularity, no UTC offset correction, post-encode time).
3. **Does RUA preserve timestamps through JPEG extraction?**
   - **`user_timestamp`: YES (verified both in source and live on RUA Cloud).** `livekit-cameras/native/frames/src/subscriber.rs:170-175` multiplies nonzero `frame.frame_metadata.user_timestamp` by `1_000` into `captured_at_unix_ns`; `rua/livekit-cameras/src/snapshots.rs:366-378` emits `x-captured-at-unix-ns`; `rua/server/src/camera_proxy.rs:116-123` forwards it. Live `GET /v1/robots/{id}/cameras/ts_probe_a` and `ts_probe_b` returned `X-Captured-At-Unix-Ns` from our browser publisher.
   - **`frame_id`: NO (dropped).** `CameraFrame` (`native/camera-frame-store/src/lib.rs`) and `camera_proxy.rs` do not store or forward `frame_id` or `user_data`.
   - **Buffered matching: NO (single latest frame only).** RUA retains only one JPEG per track and enforces `MAX_IN_FLIGHT = 4` / `750 ms` upstream timeout. Three parallel HTTP GETs routinely exhibited `34–166 ms` skew and `226–2177 ms` RTT under venue Wi-Fi load.
   - **Therefore**, we implemented a **trusted backend LiveKit subscriber** ([`livekit_subscriber.py`](livekit_subscriber.py)) that preserves both `user_timestamp` and `frame_id`, encodes upright JPEGs lazily from the exact corresponding decoded `VideoFrame`, and matches triplets from a per-camera ring buffer, while keeping RUA HTTP JPEG as an automatic fallback when a stream is warming up or stale.

---

## 2. Architecture

| Component | File(s) | Role |
| --- | --- | --- |
| UTC clock reference | [`clock_sync.py`](clock_sync.py) | Pure-stdlib multi-server SNTPv4 client (`time.google.com`, `time.cloudflare.com`, `time.apple.com`) with RFC 4330 random originate cookie, interval-overlap falseticker filtering, 4 probes/server, 15 ppm drift allowance, and spike rejection (never overwrites a fresh tight lock with a noisy Wi-Fi spike). Never modifies OS time. |
| Isolated HTTPS host & invites | [`camera_publisher.py`](camera_publisher.py) | Dedicated TLS 1.2+ server (default `0.0.0.0:8443`) with auto-generated local CA + 90-day SAN leaf cert in git-ignored `.tls/` (`0700` dir, `0600` keys) or custom `--publisher-cert`/`--publisher-key` or external `--publisher-url`. Rewrites RUA `POST /media/camera-invites` URLs to `/cam/#url=...&token=...&rk=...` and generates SVG QR codes via `segno` (EC level L, 2-module border). |
| Custom browser publisher | [`static/cam/`](static/cam/) | Zero-build ES-module port of `Hebbian-Robotics/livekit-cameras` (`b7a671d`, MIT; see [`static/cam/UPSTREAM.md`](static/cam/UPSTREAM.md)) using locally vendored, SRI-verified `livekit-client@2.26.3`. Preserves 1280×720 @ 15 fps, `simulcast: false`, video-only, `facingMode: "environment"`, lens memory, zoom, wake lock, and rotation (`automatic`/`0`/`90`/`180`/`270`). Adds `frameMetadata: { timestamp: true, frameId: true }`, 4-timestamp UTC sync (`clock-sync.js`), SGT display, and auto-reconnect. |
| Synced metadata worker | [`static/cam/fm-synced.worker.js`](static/cam/fm-synced.worker.js) | Byte-compatible with `livekit-client.fm.worker.js` (`LKTS` trailer, `RTCRtpScriptTransform` and `createEncodedStreams`). Anchors worker monotonic time to main thread via `clockPing`/`clockPong`, applies slewed UTC offset (steps if `> 200 ms`), uses `encodedFrame.getMetadata().captureTime` when present on a direct camera track (`browser_capture_time`), else `performance.now()` (`browser_post_encode`, or `browser_canvas_encode` during manual rotation). |
| Backend LiveKit subscriber | [`livekit_subscriber.py`](livekit_subscriber.py) | Joins primary + `shared_cameras` rooms as a hidden, subscribe-only viewer (`GET /media/access-token`; does **not** touch the robot control session or `len(clients) == 1` check). Buffers up to 36 decoded frames/camera, encodes quality-85 upright JPEGs matching `livekit-camera-frames` rotation semantics, tracks FPS/latency/RFC 3550 jitter/frame-ID drops, and performs sweep-line matching targeting `≤ 50 ms`. |
| Studio & Option B sync | [`app.py`](app.py), [`rua_sdk_bridge.py`](rua_sdk_bridge.py), [`static/camera-sync.js`](static/camera-sync.js), [`static/app.js`](static/app.js), [`static/index.html`](static/index.html) | Upgraded `+ Cam` modal (presets for `overhead`/`wormeye`, live TS status, replacement warning, 216×216 SVG QR, masked invite URL cleared on close, one-click `Open on this Mac`, CA cert download & SHA-256 fingerprint). `Sync` dialog automatically prioritizes genuine source timestamps over Option B delays and falls back seamlessly without interrupting streams. |
| Planner / safety bridge | [`sorting/views.py`](sorting/views.py), [`planner.py`](planner.py) | `survey()` uses buffered source-timestamp-matched triplets when available, keeps all existing `timing()` invariants (`MAX_SPAN_NS = 250 ms`, `MAX_AGE_NS = 2 s`, `t > after`, no duplicates), and adds `provenance_issue()` to strictly **tighten** checks (refuses unsynced clocks, unverified UTC, manual canvas rotation, `> 100 ms` uncertainty, or `span + top2_uncertainty > 250 ms` for non-inspection runs). |

### Security & Credential Handling

- **Control-plane isolation:** Studio's main HTTP server stays bound to `127.0.0.1` (preserving `--sort-station`'s loopback requirement). The LAN HTTPS publisher (`:8443`) serves **only** an explicit allowlist (`/cam/*`, vendored `livekit-client`, `/cam/api/time`, `/cam/api/clock-report`, `/cam/ca.crt`, `/cam/health`). All `/api/robots/*`, `/api/planner/*`, and `/static/app.js` paths return `404`.
- **Strict headers:** `Content-Security-Policy` (`script-src 'self'; style-src 'self'; worker-src 'self'; frame-ancestors 'none'`), `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `Permissions-Policy: camera=(self), microphone=(), geolocation=()`.
- **Private tokens:** LiveKit publish-only JWTs (1-hour TTL, `canPublishSources: ["camera"]`, `canSubscribe: false`, `canPublishData: false`) stay in the URL fragment (`#url=...&token=...`), are stripped immediately on load via `history.replaceState`, live only in memory (never `localStorage`/`sessionStorage`/disk/logs), are masked (`type="password"`) in `+ Cam`, and are cleared when the modal closes.
- **Scoped diagnostics:** `POST /cam/api/clock-report` requires a short-lived, in-memory random `rk` key (stored hashed, omitted when using an external `--publisher-url`) and accepts only allowlisted non-secret telemetry fields.
- **No timestamp fabrication:** `X-Captured-At-Unix-Ns` and `Survey.stamps[role]` are populated **only** from nonzero publisher-supplied `FrameMetadata.user_timestamp` or RUA's `x-captured-at-unix-ns`. `X-Verified-Exposure` is always `false`.

### Why `< 50 ms` works at 15 fps

At 15 fps (period `T = 66.7 ms`), three un-genlocked periodic streams always admit a sweep-line triplet of span `≤ 2T/3 = 44.4 ms` (the complement of the largest gap among 3 points on a circle of circumference `T`). Buffering ~2.4 s of frames per camera lets the matcher absorb asymmetric WebRTC latency and hit `≤ 50 ms` whenever all three streams are delivering steadily.

---

## 3. Running & Onboarding Cameras

Start Studio with the sorting virtual environment (for `livekit` + `segno` + `opencv-python-headless`):

```sh
.venv/bin/python app.py --no-browser --no-auto-recovery --port 8797 --publisher-https-port 8443
```

Optional flags: `--publisher-url https://...` (or `RUA_PUBLISHER_URL`), `--publisher-cert` / `--publisher-key`, `--publisher-https-host`, `--no-publisher-https`, `--no-livekit-subscriber`, `--no-ntp-sync`.

1. Open Studio and click **`+ Cam`**.
2. Click **`overhead`** (or **`wormeye`**) → **Create Invite**.
3. On a **phone/tablet** on the same Wi-Fi, scan the QR code (or copy the HTTPS link). On first visit with the local CA, verify the displayed SHA-256 fingerprint and accept the warning, or install `/cam/ca.crt`.
4. On **this Mac** (USB/built-in webcam), click **Open on this Mac** (`http://127.0.0.1:<port>/cam/` — secure context, no TLS warning).
5. Tap **Start streaming** and grant camera permission. Keep orientation on **Automatic** for direct-camera timestamps.
6. Verify in **Sync** (or `GET /api/robots/{id}/cameras/sync-status`) that all three feeds show `LiveKit` SGT timestamps and `source_timestamp` mode.

### New/Updated Endpoints

- `GET /cam/` — Timestamp-enabled browser camera publisher (Stream / Viewer / Setup).
- `GET /cam/api/time` — 4-timestamp SNTP-backed UTC exchange (`t1_us`, `t2_us`, `server_offset_ms`, `server_uncertainty_ms`, `synced`, `reference`, `stratum`, `sgt`).
- `POST /cam/api/clock-report` — `X-Report-Key`-authenticated publisher clock/metadata telemetry.
- `GET /api/publisher/status` — HTTPS host, TLS fingerprint, NTP clock, reports, and subscriber availability.
- `GET /api/robots/{id}/cameras/sync-status` — Per-camera FPS, latency, RFC 3550 jitter, frame-ID drops, 3-camera match, and pairwise source skew.
- `GET /api/robots/{id}/cameras/sync-snapshot?cameras=...&allow_local=0|1&include_images=0|1` — Matched triplet metadata (and optional base64 JPEGs).
- `GET /api/robots/{id}/cameras/{name}?source=auto|livekit|rua` — JPEG with `X-Captured-At-Unix-Ns` (genuine only), `X-Captured-Sgt`, `X-Frame-Id`, `X-Timestamp-Source`, `X-Timestamp-Kind`, `X-Frame-Transport`, `X-Clock-Synced`, `X-Utc-Verified`, `X-Clock-Offset-Ms`, `X-Clock-Uncertainty-Ms`, and `X-Verified-Exposure: false`.

---

## 4. Measured Validation Results (2026-12-20, No Robot Motion)

### A. Trusted UTC Clock Sync (SNTPv4)

| Server | Stratum | Offset vs Mac | RTT Delay | Uncertainty |
| --- | --- | --- | --- | --- |
| `time.google.com` | 1 | `+7.830 ms` | `10.193 ms` | `±5.173 ms` (later refined to `±3.34 ms`) |
| `time.cloudflare.com` | 3 | `+7.803 ms` | `8.794 ms` | `±30.108 ms` |
| `time.apple.com` | 2 | `+7.810 ms` | `10.389 ms` | `±47.049 ms` |

3/3 inliers, **consensus spread `0.027 ms`**. Browser publisher 4-timestamp lock (Chrome 160):
- HTTPS (`https://127.0.0.1:8443/cam/`): offset `+8.036 ms`, uncertainty **`±3.836 ms`**, min RTT `0.887 ms`, jitter `0.015 ms`.
- Loopback (`http://127.0.0.1:8797/cam/`): offset `+8.084 ms`, uncertainty **`±4.113 ms`**, min RTT `1.181 ms`, jitter `0.059 ms`.
- Verified LAN TLS probe (`https://192.168.100.63:8443/cam/api/time` with `.tls/rua-cam-ca.crt`): `200 OK`, RTT `14.58 ms`, `synced: true`.

### B. All Three Live Physical Cameras (`host2-robot23`)

Measured with [`scripts/benchmark_camera_sync.py`](scripts/benchmark_camera_sync.py) (without displacing the existing `overhead`/`wormeye` publishers, which are still running the upstream untimestamped page):

| Camera | Resolution / Codec | Advertised Features | LiveKit `ts` / `fid` | Inter-frame p50 / p95 | Latency (p50 / min / latest) | RUA JPEG RTT p50 | LK JPEG RTT p50 | Pixel MAE (RUA vs LK) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `host2_arm23_wrist` | 320×240 VP8 | `USER_TIMESTAMP` | 585/585, 0 | 65.3 / 169.4 ms | 267.9 / 121.9 / 144.2 ms (jitter 55.4 ms) | 226.5 ms (age 259.9 ms) | 1.38 ms (age 171.0 ms) | 1.50 / 255 |
| `overhead` | 1280×720 VP8 | *(none — legacy page)* | 0/482, 0 | 65.4 / 481.4 ms | N/A (no source TS) | 337.2 ms | 3.24 ms | 1.53 / 255 |
| `wormeye` | 1280×720 VP8 | *(none — legacy page)* | 0/473, 0 | 63.3 / 481.8 ms | N/A (no source TS) | 385.3 ms | 3.03 ms | 1.89 / 255 |

- **Option B fallback (3 live cameras):** `19/19` matched samples `≤ 50 ms` (`min 1.69 ms`, `p50 20.52 ms`, `p95 42.45 ms`, `max 44.44 ms`; 5/25 samples returned `none` during a >1 s Wi-Fi stall, 1/25 had no overlap within ±150 ms). Note: local-arrival spread is **not** verified exposure skew.
- **Safety check:** `survey(..., inspection=False)` refused execution (`No capture timestamp: overhead, wormeye. Inspection only; cannot authorize or verify motion.`). `survey(..., inspection=True)` succeeded with `overhead: None, wormeye: None, wrist: <ns>`.

### C. Live End-to-End Custom Publisher + Real Wrist Camera (`ts_probe_a`, `ts_probe_b`, `host2_arm23_wrist`)

Two real headless Google Chrome 160 tabs opened RUA-issued invites for temporary cameras `ts_probe_a` (over `https://127.0.0.1:8443/cam/`) and `ts_probe_b` (over `http://127.0.0.1:8797/cam/`) with `1280×720 @ 15.0 fps VP8`, then cleanly disconnected (leaving only the 3 original cameras):

- **Fragment privacy & CSP:** Both stripped `#url=...&token=...&rk=...` to `#view=publish`; `localStorage` and `sessionStorage` remained empty; `0` JS/CSP errors.
- **Metadata & RUA preservation:** Both advertised `['USER_TIMESTAMP', 'FRAME_ID']` (`createEncodedStreams`, `browser_post_encode`, VP8 encode `1.5–2.2 ms`, `0` duplicates, `0` out-of-order timestamps). RUA Cloud `GET /cameras/{name}` preserved `X-Captured-At-Unix-Ns` and dropped `X-Frame-Id`; our backend LiveKit subscriber preserved **both**.
- **Rotation honesty:** Switching `ts_probe_b` to `90°` changed output to `720×1280` and `metaBasis` to `Canvas post-encode`; switching back to `automatic` restored `1280×720` and `Publisher post-encode`.
- **3-camera source-timestamped skew (Run 1, steady 30/30 samples):**
  - **Buffered LiveKit subscriber:** `min 1.43 ms`, **`p50 5.78 ms`**, **`p95 16.01 ms`**, **`max 16.18 ms`** — **30/30 (100%) ≤ 50 ms**.
  - **Naive latest-frame LiveKit:** `min 44.53 ms`, `p50 341.81 ms`, `p95 483.91 ms`, `max 552.58 ms`.
  - **RUA parallel HTTP JPEG:** `[66.98, 125.78, 165.51, 34.81] ms` (1/4 ≤ 50 ms; 1/5 round incomplete).
- **3-camera source-timestamped skew (Run 2, tight `±3.8–4.1 ms` UTC lock, during a transient Wi-Fi dropout):**
  - 22/30 samples were **properly rejected** (`none`) during a stream stall (while naive latest-frame spiked to `p50 2463 ms`, `max 12671 ms`).
  - Of the 8 matched samples: `min 5.21 ms`, **`p50 16.64 ms`**, `max 86.88 ms` (**7/8 = 87.5% ≤ 50 ms**).
  - Steady-state pairwise skew after recovery: `wrist↔ts_probe_a = 0.81 ms`, `wrist↔ts_probe_b = 0.76 ms`, `ts_probe_a↔ts_probe_b = 0.05 ms` (RFC 3550 jitter `6.78 ms` / `3.30 ms`).
  - RUA parallel HTTP JPEG: `[98.59, 150.05, 33.74, 50.55, 133.78] ms` (1/5 ≤ 50 ms).

### D. Automated Checks

- `.venv/bin/python -m unittest discover -s tests`: **115/115 passed** (including 17 new tests in [`tests/test_camera_sync.py`](tests/test_camera_sync.py)).
- `universal_pick_and_place_policy` unit tests: **22/22 passed**.
- [`static/camera-sync-test.html`](static/camera-sync-test.html) in Chrome 160: **27/27 passed** (including `fm-synced.worker.js` ↔ stock `livekit-client.fm.worker.js` `LKTS` wire-format interop).
- System `/usr/bin/python3` import check: passes cleanly with `LIVEKIT_SUBSCRIBER_AVAILABLE = False` fallback.

---

## 5. Remaining Limitations

1. **Physical `overhead` and `wormeye` devices must be re-scanned onto the new QR.** To avoid disrupting the active commissioning session, we did not displace the live `overhead` or `wormeye` publishers; until an operator opens the new `+ Cam` invite on those two devices, they continue emitting no `user_timestamp` and Studio stays in Option B fallback (inspection-only for motion).
2. **Software timestamps, not hardware-triggered sensor exposure.** In Chrome 160, sender-side `RTCEncodedVideoFrame.getMetadata().captureTime` is not populated (`has_capture_time: false`), so `fm-synced.worker.js` stamps post-encode time (`browser_post_encode`, adding camera driver/ISP latency plus `~1.5–2.2 ms` VP8 encode time on desktop; potentially ~10–30 ms on mobile). Similarly, `host2_arm23_wrist` stamps Linux host receipt time (`native/publisher/README.md:38`) and does not emit `frame_id`. Physical rolling-shutter/exposure skew can only be verified with a shared optical flash/LED timer and cannot be eliminated without hardware genlock.
3. **Wrist host clock is not directly disciplined by Studio.** `host2_arm23_wrist` runs on Hebbian's remote robot host (observed within ~10–20 ms of UTC during `state` probes, and `clock_synced` is reported as `null` / `unknown_remote_host` rather than assumed).
4. **Local-CA HTTPS & macOS Firewall for phones.** By default `:8443` uses a locally generated CA (`.tls/rua-cam-ca.crt`), so phones must either accept the certificate warning after verifying the SHA-256 fingerprint or install the CA. Also, macOS Application Firewall is enabled (`State = 1`) on this workstation; incoming Wi-Fi connections from a phone to `192.168.100.63:8443` were verified from the host itself, not from a separate physical phone, and may require allowing incoming connections to Python (or hosting `static/cam/` + `/static/vendor/livekit-2.26.3/` behind a publicly trusted HTTPS URL via `--publisher-url` / `RUA_PUBLISHER_URL`). Note: if hosted on a purely static external host without `/cam/api/time`, the publisher falls back to the phone's unsynced device clock unless a reverse proxy also exposes `/cam/api/time`.
5. **Mobile browser / iOS Safari testing.** Automated live browser testing ran on desktop Google Chrome 160 (using `createEncodedStreams`). The `RTCRtpScriptTransform` branch in `fm-synced.worker.js` follows `livekit-client@2.26.3`'s exact contract for Safari/Firefox, and should be smoke-tested on the actual iOS/Android phones when scanning the QR code (older browsers without either API still stream video cleanly, without timestamps).
6. **Wi-Fi jitter & bandwidth.** Under congested Wi-Fi, WebRTC's adaptive jitter buffer expands (observed up to ~1–2.6 s on `host2_arm23_wrist` during multi-stream bursts, with `frame_id` gaps recorded accurately) and stalls >1 s cause `match_buffered_frames` to refuse matching until fresh frames resume. Also, `15 fps` caps worst-case steady-state phase-matching error at `44.4 ms`; if a camera drops below ~13 fps (e.g. `wormeye` dipped to `5.7 fps` during a burst), consecutive frame spacing exceeds 50 ms.
7. **Token lifetime & existing Studio ports.** RUA camera invite JWTs expire after 1 hour; auto-reconnect cannot renew an expired JWT without a new `+ Cam` invite. Also, `ts_probe_a`/`ts_probe_b` were tested on the new `.venv` Studio instance at `http://127.0.0.1:8797/` (HTTPS `:8443`); the pre-existing `8795` and `8796` processes were left running untouched and should be restarted with `.venv/bin/python app.py` when convenient.
8. **Concurrent `allow_unsourced_fixed` flag.** Another concurrent session added an opt-in `allow_unsourced_fixed` parameter (default `False`) across `planner.py` and `sorting/`. Compatibility was preserved in `sorting/views.py` with the default strictly `False`; once `overhead` and `wormeye` are connected via the new timestamped publisher, keep `allow_unsourced_fixed_cameras` disabled (`false`) in `observations/sort-station.json`.
