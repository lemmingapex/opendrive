// Auto-reconnecting WebSocket to the hub, shared by the controller and dashboard.
//
// The hub sends a state snapshot at least every 2s, so if nothing arrives for
// 5s the socket is presumed dead (common after a phone sleeps) and replaced.

export function connectHub({ hello, onMessage, onStatus }) {
  let ws = null;
  let attempt = 0;
  let retryTimer = null;
  let lastMessageAt = 0;

  function open() {
    clearTimeout(retryTimer);
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const sock = new WebSocket(`${proto}://${location.host}/ws`);
    ws = sock;
    sock.onopen = () => {
      if (ws !== sock) return;
      attempt = 0;
      lastMessageAt = Date.now();
      onStatus?.(true);
      send(hello());
    };
    sock.onmessage = (e) => {
      if (ws !== sock) return;
      lastMessageAt = Date.now();
      try {
        onMessage(JSON.parse(e.data));
      } catch (err) {
        console.error(err);
      }
    };
    sock.onclose = () => {
      if (ws !== sock) return;
      ws = null;
      onStatus?.(false);
      retryTimer = setTimeout(open, Math.min(3000, 250 * 2 ** attempt++));
    };
  }

  function send(message) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(message));
      return true;
    }
    return false;
  }

  setInterval(() => {
    if (ws && ws.readyState === WebSocket.OPEN && Date.now() - lastMessageAt > 5000) ws.close();
  }, 1000);

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && !ws) open();
  });

  open();
  return { send };
}

export function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

export function formatLap(seconds) {
  if (seconds == null) return "–";
  if (seconds < 60) return `${seconds.toFixed(2)}s`;
  const m = Math.floor(seconds / 60);
  return `${m}:${(seconds - m * 60).toFixed(2).padStart(5, "0")}`;
}
