// Ported from Hebbian-Robotics/livekit-cameras (MIT) src/phone-lenses.ts @ b7a671d.

const BACK_LENS_LABELS = [
  { pattern: /^back ultra wide camera$/i, name: "0.5×" },
  { pattern: /^back camera$/i, name: "1×" },
  { pattern: /^back telephoto camera$/i, name: "Tele" },
];

// Browsers expose camera labels after granting capture permission.
export async function availableCameras() {
  if (!navigator.mediaDevices?.enumerateDevices) return [];
  const devices = await navigator.mediaDevices.enumerateDevices();
  return devices
    .filter((device) => device.kind === "videoinput" && device.deviceId)
    .map((device, index) => {
      const lensLabel = BACK_LENS_LABELS.find(({ pattern }) =>
        pattern.test(device.label),
      );
      return {
        deviceId: device.deviceId,
        name: lensLabel?.name ?? (device.label || `Camera ${index + 1}`),
      };
    });
}

export function zoomRange(track) {
  if (typeof track?.getCapabilities !== "function") return null;
  const { zoom } = track.getCapabilities() || {};
  if (zoom?.min === undefined || zoom.max === undefined) return null;
  if (zoom.max <= zoom.min) return null;
  return { min: zoom.min, max: zoom.max, step: zoom.step || 0.1 };
}

export function currentZoom(track) {
  return track?.getSettings?.().zoom ?? null;
}

export async function applyZoom(track, zoom) {
  await track.applyConstraints({ advanced: [{ zoom }] });
}
