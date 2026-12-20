// Ported from Hebbian-Robotics/livekit-cameras (MIT) src/phone-errors.ts @ b7a671d,
// extended with explicit secure-context guidance for camera capture.

import { errorMessage } from "./livekit-url.js";

export function phoneStartError(error, stage, inviteExpiry, now = Date.now() / 1000) {
  if (inviteExpiry !== undefined && now >= inviteExpiry) {
    return "This camera link has expired. Create a new invite in RUA Studio (+ Cam). If it is new, check your device's date and time.";
  }
  if (stage === "camera" && typeof window !== "undefined" && !window.isSecureContext) {
    return "Camera access requires HTTPS (or localhost). Open the HTTPS invite link from RUA Studio (+ Cam).";
  }
  const name = error instanceof Error ? error.name : "";
  if (stage === "camera") {
    if (name === "NotAllowedError" || name === "SecurityError") {
      return "Camera access was denied. Allow camera access in your browser settings and try again.";
    }
    if (name === "NotFoundError" || name === "OverconstrainedError") {
      return "No suitable camera was found. Check your camera settings and try again.";
    }
    if (name === "NotReadableError") {
      return "The camera could not be opened. Close other apps using it and try again.";
    }
  }
  const prefix = {
    camera: "Could not open the camera",
    prepare: "Could not prepare camera video",
    connect: "Could not connect to the camera service",
    publish: "Connected, but could not publish the camera",
  }[stage] || "Camera error";
  const detail = errorMessage(error, "Unknown error");
  return `${prefix}: ${detail}.${stage === "connect" ? " Check your device's network connection and try again." : ""}`;
}
