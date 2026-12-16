// Shared race dashboard for the laptop screen.
import { connectHub, escapeHtml, formatLap } from "./net.js";

const $ = (sel) => document.querySelector(sel);
const ROAD_HALF_WIDTH = 72; // mm: 16 fine lanes x 9 mm
const LANE_DIVIDERS = [-36, 0, 36]; // between the 4 painted lanes

const hub = connectHub({
  hello: () => ({ type: "hello", role: "dashboard" }),
  onMessage,
  onStatus: (ok) => {
    const badge = $("#dash-conn");
    badge.textContent = ok ? "hub online" : "offline";
    badge.className = `badge ${ok ? "on" : "off"}`;
  },
});

$("#scan").addEventListener("click", () => hub.send({ type: "scan" }));
$("#reset").addEventListener("click", () => hub.send({ type: "resetLaps" }));
$("#stop-all").addEventListener("click", () => hub.send({ type: "stopAll" }));
addEventListener("keydown", (e) => {
  if (e.key === "Escape") hub.send({ type: "stopAll" }); // panic button
});

let state = null;
let lastOrder = "";
const cards = new Map();

function onMessage(msg) {
  if (msg.type === "state") {
    state = msg;
    render();
  } else if (msg.type === "event") {
    onEvent(msg);
  }
}

function render() {
  $("#join-url").textContent = state.joinUrl;
  $("#scan").textContent = state.sim ? "Simulator" : state.scanning ? "Scanning…" : "Scan for cars";
  $("#scan").disabled = state.sim || state.scanning;
  $("#empty").hidden = state.cars.length > 0;

  const standings = [...state.cars].sort(
    (a, b) => b.laps - a.laps || (a.bestLap ?? Infinity) - (b.bestLap ?? Infinity) || a.name.localeCompare(b.name),
  );
  standings.forEach((car, i) => updateCard(cards.get(car.id) ?? createCard(car), car, i + 1));
  // Only move nodes when the order changes: re-inserting restarts CSS animations.
  const order = standings.map((c) => c.id).join();
  if (order !== lastOrder) {
    lastOrder = order;
    for (const car of standings) $("#cards").appendChild(cards.get(car.id));
  }
  for (const [id, card] of cards) {
    if (!state.cars.some((c) => c.id === id)) {
      card.remove();
      cards.delete(id);
    }
  }
}

function createCard(car) {
  const card = document.createElement("article");
  card.className = "card";
  card.innerHTML = `
    <div class="card-top">
      <span class="pos" data-f="pos"></span>
      <div class="who"><h3 data-f="name"></h3><p data-f="driver"></p></div>
      <span class="badge" data-f="status"></span>
    </div>
    <div class="laps"><b data-f="laps"></b><span>LAPS</span></div>
    <div class="times">
      <div><small>LAST</small><b data-f="last"></b></div>
      <div><small>BEST</small><b data-f="best"></b></div>
    </div>
    <div class="speed"><div class="bar"><i data-f="speedbar"></i></div><span data-f="speed"></span></div>
    <div class="road">${LANE_DIVIDERS.map((o) => `<i style="left:${pct(o)}%"></i>`).join("")}<span class="dot" data-f="dot"></span></div>
    <footer><span data-f="battery"></span><span data-f="debug"></span></footer>`;
  card.addEventListener("animationend", () => card.classList.remove("flash"));
  card.fields = Object.fromEntries([...card.querySelectorAll("[data-f]")].map((el) => [el.dataset.f, el]));
  cards.set(car.id, card);
  return card;
}

function pct(offset) {
  return ((Math.max(-ROAD_HALF_WIDTH, Math.min(ROAD_HALF_WIDTH, offset)) + ROAD_HALF_WIDTH) / (2 * ROAD_HALF_WIDTH)) * 100;
}

function updateCard(card, car, position) {
  const f = card.fields;
  card.style.setProperty("--car", car.color);
  card.classList.toggle("offline", car.status !== "connected");
  card.classList.toggle("offtrack", car.delocalized);
  f.pos.textContent = position;
  f.name.textContent = car.name;
  f.driver.textContent = car.driver ? `${car.driver}${car.driverOnline ? "" : " (away)"}` : "No driver";
  f.status.textContent = car.onCharger ? "ON CHARGER" : car.delocalized ? "OFF TRACK" : car.status;
  f.status.className = `badge ${car.status === "connected" && !car.delocalized ? "on" : "off"}`;
  f.laps.textContent = car.laps;
  f.last.textContent = formatLap(car.lastLap);
  f.best.textContent = formatLap(car.bestLap);
  f.speedbar.style.width = `${Math.min(100, (car.speed / Math.max(1, state.maxSpeed)) * 100)}%`;
  f.speed.textContent = `${car.speed} mm/s`;
  f.dot.hidden = car.offset == null;
  if (car.offset != null) f.dot.style.left = `${pct(car.offset)}%`;
  f.battery.textContent = car.lowBattery
    ? "Battery LOW"
    : car.battery != null
      ? `Battery ${car.battery}%`
      : "Battery –";
  f.battery.classList.toggle("low", car.lowBattery);
  const reversed = car.reversed ? " · ↺ reversed" : "";
  f.debug.textContent = car.piece != null ? `piece ${car.piece} · loc ${car.location}${reversed}` : "";
}

function onEvent(ev) {
  let text = null;
  if (ev.kind === "lap") {
    const who = ev.driver ? `${ev.driver} (${ev.car})` : ev.car;
    text = `${who}: lap ${ev.lap} in ${formatLap(ev.time)}${ev.best ? " ★" : ""}`;
    banner(`${escapeHtml(ev.driver || ev.car)} · LAP ${ev.lap} · ${formatLap(ev.time)}${ev.best ? " <em>BEST</em>" : ""}`, ev.carId);
    const card = cards.get(ev.carId);
    if (card) {
      card.classList.remove("flash");
      void card.offsetWidth; // restart the CSS animation
      card.classList.add("flash");
    }
  } else if (ev.kind === "offtrack") {
    text = `${ev.car} is off the track!`;
  } else if (ev.kind === "info") {
    text = ev.text;
  }
  if (!text) return;
  const li = document.createElement("li");
  li.textContent = text;
  const feed = $("#feed");
  feed.prepend(li);
  while (feed.children.length > 14) feed.lastChild.remove();
}

let bannerTimer = null;
function banner(html, carId) {
  const el = $("#banner");
  const car = state?.cars.find((c) => c.id === carId);
  el.style.setProperty("--car", car?.color ?? "#fff");
  el.innerHTML = html;
  el.classList.add("show");
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(() => el.classList.remove("show"), 2500);
}
