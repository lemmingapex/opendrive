// A few seconds of confetti over the whole page.
const COLORS = ["#ff2d55", "#0a84ff", "#30d158", "#ffd60a", "#bf5af2", "#ff9f0a", "#ffffff"];

export function confetti(accent, seconds = 5) {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  document.querySelector("canvas.confetti")?.remove();
  const canvas = document.createElement("canvas");
  canvas.className = "confetti";
  document.body.appendChild(canvas);
  const g = canvas.getContext("2d");
  const w = (canvas.width = innerWidth);
  const h = (canvas.height = innerHeight);
  const colors = accent ? [...COLORS, accent, accent, accent] : COLORS;
  const bits = Array.from({ length: Math.min(260, Math.round(w / 5)) }, () => ({
    x: Math.random() * w,
    y: -Math.random() * h * 0.8 - 20,
    vx: (Math.random() - 0.5) * 80,
    vy: 180 + Math.random() * 220,
    size: 6 + Math.random() * 8,
    spin: Math.random() * 6,
    color: colors[Math.floor(Math.random() * colors.length)],
  }));
  const start = performance.now();
  let last = start;
  function frame(now) {
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    const left = seconds - (now - start) / 1000;
    if (left <= 0 || !canvas.isConnected) return canvas.remove();
    g.clearRect(0, 0, w, h);
    g.globalAlpha = Math.min(1, left);
    for (const b of bits) {
      b.x += (b.vx + Math.sin(now / 300 + b.spin) * 40) * dt;
      b.y += b.vy * dt;
      if (b.y > h + 20 && left > 2) b.y = -20;
      g.save();
      g.translate(b.x, b.y);
      g.rotate(now / 250 + b.spin);
      g.fillStyle = b.color;
      g.fillRect(-b.size / 2, -b.size / 4, b.size, b.size / 2);
      g.restore();
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
}
