// Ported from Hebbian-Robotics/livekit-cameras (MIT) src/phone-orientation.ts @ b7a671d.

export const cameraRotations = ["automatic", "0", "90", "180", "270"];

export function orientedFrameSize(width, height, rotation) {
  return rotation === "90" || rotation === "270"
    ? { width: height, height: width }
    : { width, height };
}
