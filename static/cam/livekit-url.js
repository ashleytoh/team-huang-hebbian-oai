// Ported from Hebbian-Robotics/livekit-cameras (MIT) src/livekit-url.ts @ b7a671d.

/** Parse a secure LiveKit server URL, allowing unencrypted loopback for local development. */
export function liveKitServerUrl(value) {
  const url = new URL(String(value ?? "").trim());
  if (
    url.protocol !== "wss:" &&
    !(
      url.protocol === "ws:" &&
      ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
    )
  ) {
    throw new Error(
      "Use a wss:// LiveKit URL (ws:// is supported for localhost).",
    );
  }
  return url;
}

export function errorMessage(error, fallback = "Unknown error") {
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  if (typeof error === "string" && error.trim()) return error.trim();
  return fallback;
}
