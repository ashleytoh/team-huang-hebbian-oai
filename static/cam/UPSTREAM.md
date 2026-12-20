# Upstream Attribution & Changes

This browser camera publisher is adapted from Hebbian Robotics' official
open-source repository:

- **Repository:** https://github.com/Hebbian-Robotics/livekit-cameras
- **Base commit:** `b7a671d` ("Allow a per-camera encoder bitrate ceiling (#40)")
- **License:** MIT (see [`LICENSE`](./LICENSE))
- **LiveKit SDK:** `livekit-client@2.26.3` (vendored locally at
  `/static/vendor/livekit-2.26.3/livekit-client.umd.js`, Apache-2.0, matching the
  upstream dependency version and RUA Studio's SRI digest).

## Module mapping

| Upstream (`livekit-cameras/src/`) | This publisher (`static/cam/`) |
| --- | --- |
| `livekit-url.ts`, `errors.ts` | `livekit-url.js` |
| `room-connection.ts` | `room-connection.js` (Web API base64url JWT decode; no `jose` bundle needed) |
| `phone-orientation.ts` | `phone-orientation.js` |
| `phone-lenses.ts` | `phone-lenses.js` |
| `phone-errors.ts` | `phone-errors.js` (+ insecure-context guidance) |
| `phone-camera-session.ts`, `phone-camera-machine.ts` | `phone-camera-session.js` |
| `app.tsx`, `phone.tsx`, `room-viewer.tsx`, `room-setup.tsx` | `index.html`, `app.js`, `styles.css` |
| *(new)* | `clock-sync.js` (4-timestamp UTC sync + SGT formatting) |
| *(new, `LKTS` wire-compatible with `livekit-client.fm.worker.js`)* | `fm-synced.worker.js` |

## Why zero-build ES modules

RUA Studio runs as a zero-build Python web server and this workstation has no
Node.js/pnpm toolchain installed. Porting the exact upstream modules to native
ES modules allows serving the publisher directly over an isolated HTTPS listener
with a strict Content Security Policy (`script-src 'self'; style-src 'self';
worker-src 'self'`), zero third-party runtime requests, and zero build step.

## Preserved upstream contracts

- Invite fragment format: `#url=<encoded-wss-url>&token=<encoded-jwt>` (plus
  optional `rk=<short-lived-diagnostic-key>` issued by Studio; stripped from
  the address bar immediately via `history.replaceState`).
- Video-only capture (`Track.Source.Camera`, no microphone), `1280×720`
  (`VideoPresets.h720`) at `15 fps`, `simulcast: false`, `adaptiveStream: false`,
  `dynacast: false`, `facingMode: "environment"` default, remembered lens in
  `localStorage`, zoom, wake lock, and `automatic` / `0°` / `90°` / `180°` /
  `270°` rotation.
- Participant identity and room grants remain exclusively issued and verified by
  RUA (`POST /v1/robots/{id}/media/camera-invites`) and LiveKit Cloud.

## Timestamp & reliability additions

1. **LiveKit native per-frame metadata:** passes `frameMetadata: { worker }` to
   `new Room(...)` and `frameMetadata: { timestamp: true, frameId: true }` to
   `publishTrack(...)`, advertising `PTF_USER_TIMESTAMP` and `PTF_FRAME_ID`.
2. **UTC clock synchronization:** `clock-sync.js` runs a warmed-up,
   lowest-RTT-filtered 4-timestamp exchange against `/cam/api/time` (backed by
   multi-server SNTPv4 on the Studio host), reporting offset, RTT, jitter, and
   total uncertainty, and displays all timestamps in Singapore time (`Asia/Singapore`).
3. **Worker clock anchoring & honest provenance:** `fm-synced.worker.js` uses
   `encodedFrame.getMetadata().captureTime` when supplied by the browser on a
   direct camera track (`browser_capture_time`), and otherwise stamps
   `performance.now()` inside the sender encoded transform
   (`browser_post_encode`, or `browser_canvas_encode` when manual rotation is
   active). It never invents or subtracts an unmeasured encode delay.
4. **Automatic reconnection:** combines LiveKit's `DefaultReconnectPolicy` with
   exponential-backoff session reconnection on unexpected disconnects, stopping
   cleanly on `CLIENT_INITIATED`, `DUPLICATE_IDENTITY`, `PARTICIPANT_REMOVED`,
   `ROOM_DELETED`, or expired JWTs.
