// Ported from Hebbian-Robotics/livekit-cameras (MIT) src/room-connection.ts @ b7a671d.
// Uses standard Web APIs to decode JWT claims for UI display only; LiveKit verifies
// the signature and enforces all room grants. Zero third-party runtime dependencies.

import { liveKitServerUrl } from "./livekit-url.js";

function decodeBase64UrlUtf8(segment) {
  if (!segment || !/^[A-Za-z0-9_-]+={0,2}$/.test(segment)) {
    throw new Error("Invalid base64url segment.");
  }
  const padded = segment.replace(/-/g, "+").replace(/_/g, "/")
    + "=".repeat((4 - (segment.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
}

export function decodeJwtPayload(token) {
  const parts = String(token ?? "").split(".");
  if (parts.length !== 3 || !parts[0] || !parts[1] || !parts[2]) {
    throw new Error("Malformed JWT.");
  }
  const header = JSON.parse(decodeBase64UrlUtf8(parts[0]));
  if (!header || typeof header !== "object" || Array.isArray(header)) {
    throw new Error("Malformed JWT header.");
  }
  const claims = JSON.parse(decodeBase64UrlUtf8(parts[1]));
  if (!claims || typeof claims !== "object" || Array.isArray(claims)) {
    throw new Error("Malformed JWT payload.");
  }
  return claims;
}

function readRoomToken(value, label) {
  let claims;
  try {
    claims = decodeJwtPayload(value);
  } catch {
    throw new Error(`Enter a valid ${label}.`);
  }
  if (typeof claims.sub !== "string" || !claims.sub.trim()) {
    throw new Error(`The ${label} must include a participant identity.`);
  }
  const video = claims.video;
  const grants = typeof video === "object" && video !== null ? video : undefined;
  const publishSources = grants?.canPublishSources;
  return {
    value,
    identity: claims.sub,
    ...(typeof grants?.room === "string" ? { room: grants.room } : {}),
    ...(typeof claims.exp === "number" && Number.isFinite(claims.exp)
      ? { expiresAt: claims.exp }
      : {}),
    canStream:
      grants?.canPublish !== false &&
      (!Array.isArray(publishSources) ||
        publishSources.length === 0 ||
        publishSources.includes("camera")),
    canView: grants?.canSubscribe !== false,
  };
}

export function readRoomSettings(serverUrl, token, viewerToken = "", reportKey = "") {
  const url = liveKitServerUrl(serverUrl);
  const connectionToken = readRoomToken(String(token ?? "").trim(), "connection token");
  const optionalViewerToken = String(viewerToken ?? "").trim();
  const cleanReportKey = String(reportKey ?? "").trim();
  return {
    serverUrl: url.href,
    token: connectionToken,
    ...(optionalViewerToken
      ? { viewerToken: readRoomToken(optionalViewerToken, "viewer token") }
      : {}),
    ...(cleanReportKey && /^[A-Za-z0-9_-]{8,128}$/.test(cleanReportKey)
      ? { reportKey: cleanReportKey }
      : {}),
  };
}

export function viewAfterSetup(settings) {
  if (settings.token.canStream) return "publish";
  if ((settings.viewerToken ?? settings.token).canView) return "room";
  throw new Error(
    "Enter a token that can publish camera video or subscribe to the room.",
  );
}

/** Prevent Stream and Room viewer from replacing each other's LiveKit participant. */
export function createRoomConnectionClaims() {
  const participants = new Set();
  return ({ serverUrl, token }) => {
    const participant = JSON.stringify([serverUrl, token.room, token.identity]);
    if (participants.has(participant)) return undefined;
    participants.add(participant);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      participants.delete(participant);
    };
  };
}
