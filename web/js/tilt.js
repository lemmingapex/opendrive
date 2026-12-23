// Tilt to steer: lean the phone past an angle to change one lane, come back
// to the middle to arm the next one. Motion sensors only work on https pages.

const FIRE_DEG = 20;
const REARM_DEG = 9;

export function createTilt(onLane) {
  let active = false;
  let armed = true;
  let zero = null;

  function onOrientation(e) {
    if (e.beta == null || e.gamma == null) return;
    // Which sensor axis means "lean left/right" depends on how the phone is held.
    const angle = (screen.orientation?.angle ?? window.orientation ?? 0) % 360;
    const lean = { 0: e.gamma, 90: e.beta, 180: -e.gamma, 270: -e.beta, [-90]: -e.beta }[angle] ?? e.gamma;
    if (zero == null) zero = lean; // however you hold it now is "straight on"
    const tilt = lean - zero;
    if (armed && Math.abs(tilt) > FIRE_DEG) {
      armed = false;
      onLane(tilt > 0 ? 1 : -1);
    } else if (!armed && Math.abs(tilt) < REARM_DEG) armed = true;
  }

  return {
    get active() { return active; },
    supported: () => window.isSecureContext && "DeviceOrientationEvent" in window,
    // Call from a tap: iOS asks for permission.
    async start() {
      if (typeof DeviceOrientationEvent.requestPermission === "function") {
        if ((await DeviceOrientationEvent.requestPermission()) !== "granted") return false;
      }
      zero = null;
      armed = true;
      if (!active) addEventListener("deviceorientation", onOrientation);
      return (active = true);
    },
    stop() {
      removeEventListener("deviceorientation", onOrientation);
      active = false;
    },
  };
}
