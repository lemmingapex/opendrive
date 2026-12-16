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
const startRace = () => hub.send({ type: "raceStart", laps: Number($("#race-laps").value) });
$("#race-start").addEventListener("click", startRace);
$("#race-again").addEventListener("click", startRace);
$("#race-free").addEventListener("click", () => hub.send({ type: "raceEnd" }));
$("#race-abort").addEventListener("click", () => hub.send({ type: "raceAbort" }));
addEventListener("keydown", (e) => {
  if (e.key === "Escape") hub.send({ type: "stopAll" }); // panic button
});

let state = null;
let lastOrder = "";
let clockBase = null; // race elapsed seconds at clockAt (performance.now ms)
let clockAt = 0;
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
  renderRaceChrome(state.race);

  const entries = state.race.entries;
  const freeOrder = (a, b) =>
    b.laps - a.laps || (a.bestLap ?? Infinity) - (b.bestLap ?? Infinity) || a.name.localeCompare(b.name);
  const raceOrder = (a, b) => (entries[a.id]?.pos ?? 99) - (entries[b.id]?.pos ?? 99) || freeOrder(a, b);
  const standings = [...state.cars].sort(state.race.phase === "idle" ? freeOrder : raceOrder);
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
    <div class="tag" data-f="tag" hidden></div>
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
  const race = state.race;
  const entry = race.entries[car.id];
  f.pos.textContent = entry ? `P${entry.pos}` : race.phase === "idle" ? position : "–";
  card.classList.toggle("spectating", race.phase !== "idle" && !entry);
  f.name.textContent = car.name;
  f.driver.textContent = car.driver ? `${car.driver}${car.driverOnline ? "" : " (away)"}` : "No driver";
  f.status.textContent = car.onCharger ? "ON CHARGER" : car.delocalized ? "OFF TRACK" : car.status;
  f.status.className = `badge ${car.status === "connected" && !car.delocalized ? "on" : "off"}`;
  f.laps.textContent = entry ? `${entry.lapsDone}/${race.laps}` : car.laps;
  f.last.textContent = formatLap(entry ? entry.lastLap : car.lastLap);
  f.best.textContent = formatLap(entry ? entry.bestLap : car.bestLap) + (entry?.fastest ? " ⚡" : "");
  const tag = raceTag(race, entry);
  f.tag.hidden = !tag;
  f.tag.textContent = tag;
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

function raceTag(race, entry) {
  if (!entry) return "";
  if (entry.dns) return "DID NOT START";
  if (race.phase === "grid") return entry.gridded ? "ON THE GRID" : "LINING UP…";
  if (race.phase === "countdown") return entry.jumpStart ? "JUMP START!" : "READY";
  if (entry.place) return entry.place === 1 ? "🏆 WINNER" : `FINISHED P${entry.place}`;
  if (entry.penalty > 0) return `JUMP START · ${entry.penalty.toFixed(1)}s`;
  if (race.phase === "results") return "DID NOT FINISH";
  return "";
}

function renderRaceChrome(race) {
  const phase = race.phase;
  const active = ["grid", "countdown", "racing"].includes(phase);
  $("#race-start").hidden = phase !== "idle";
  $("#race-laps-box").hidden = active;
  $("#race-abort").hidden = !active;
  $("#race-again").hidden = phase !== "results";
  $("#race-free").hidden = phase !== "results";
  $("#reset").hidden = phase !== "idle";

  const bar = $("#race-bar");
  bar.hidden = phase === "idle";
  bar.className = `race-bar phase-${phase}`;
  const entries = Object.values(race.entries);
  const laps = `${race.laps} lap${race.laps === 1 ? "" : "s"}`;
  let title = "";
  if (phase === "grid") {
    const ready = entries.filter((e) => e.gridded).length;
    title = `RACE · ${laps} · Lining up: ${ready}/${entries.length} on the grid`;
  } else if (phase === "countdown") {
    title = `RACE · ${laps} · Get ready…`;
  } else if (phase === "racing") {
    const leader = entries.find((e) => e.pos === 1);
    title = `RACE · Lap ${leader ? leader.lap : 1}/${race.laps}`;
  } else if (phase === "results") {
    title = `RACE FINISHED · ${laps}`;
  }
  $("#race-title").textContent = title;
  if (race.elapsed != null) {
    clockBase = race.elapsed;
    clockAt = performance.now();
  } else if (phase !== "racing") {
    clockBase = phase === "results" ? clockBase : null;
  }

  const results = $("#results");
  results.hidden = phase !== "results";
  if (phase === "results") renderResults(race.results);
}

let lastResults = "";
function renderResults(rows) {
  const html = rows
    .map((r) => {
      const place = r.place ? ["🥇", "🥈", "🥉"][r.place - 1] ?? `P${r.place}` : r.status.toUpperCase();
      const reaction = r.reaction != null ? `${r.reaction.toFixed(2)}s` : r.jumpStart ? "jump start" : "–";
      return `<li style="--car:${r.color}" class="${r.place === 1 ? "winner" : ""}">
        <span class="place">${place}</span>
        <span class="swatch"></span>
        <span class="name"><b>${escapeHtml(r.driver)}</b><small>${escapeHtml(r.car)}</small></span>
        <span class="stat"><small>TIME</small><b>${r.time != null ? formatLap(r.time) : "–"}</b></span>
        <span class="stat"><small>BEST LAP</small><b>${formatLap(r.bestLap)}${r.fastest ? " ⚡" : ""}</b></span>
        <span class="stat"><small>REACTION</small><b>${reaction}</b></span>
      </li>`;
    })
    .join("");
  if (html !== lastResults) {
    $("#podium").innerHTML = html;
    lastResults = html;
  }
}

function tickClock() {
  const el = $("#race-clock");
  if (clockBase == null) {
    el.textContent = "";
  } else {
    const racing = state?.race.phase === "racing";
    const t = clockBase + (racing ? (performance.now() - clockAt) / 1000 : 0);
    const m = Math.floor(t / 60);
    el.textContent = `${m}:${(t - m * 60).toFixed(1).padStart(4, "0")}`;
  }
  requestAnimationFrame(tickClock);
}
requestAnimationFrame(tickClock);

let countdownTimer = null;
function showCountdown(text, tone) {
  const el = $("#countdown");
  el.textContent = text;
  el.className = `countdown show ${tone}`;
  clearTimeout(countdownTimer);
  countdownTimer = setTimeout(() => (el.className = "countdown"), tone === "green" ? 1200 : 900);
}

function onEvent(ev) {
  let text = null;
  if (ev.kind === "countdown") {
    showCountdown(String(ev.value), "red");
    return;
  } else if (ev.kind === "go") {
    showCountdown("GO!", "green");
    text = "GO GO GO!";
  } else if (ev.kind === "jumpstart") {
    text = `${ev.driver} jumped the start! +${ev.penalty}s`;
  } else if (ev.kind === "finish") {
    text = ev.place === 1 ? `🏆 ${ev.driver} wins in ${formatLap(ev.time)}!` : `${ev.driver} finishes P${ev.place} (${formatLap(ev.time)})`;
    banner(ev.place === 1 ? `🏆 ${escapeHtml(ev.driver)} <em>WINS!</em>` : `${escapeHtml(ev.driver)} · P${ev.place}`, ev.carId);
  } else if (ev.kind === "lap") {
    const who = ev.driver ? `${ev.driver} (${ev.car})` : ev.car;
    const of = ev.of ? `/${ev.of}` : "";
    text = `${who}: lap ${ev.lap}${of} in ${formatLap(ev.time)}${ev.best ? " ★" : ""}`;
    banner(`${escapeHtml(ev.driver || ev.car)} · LAP ${ev.lap}${of} · ${formatLap(ev.time)}${ev.best ? " <em>BEST</em>" : ""}`, ev.carId);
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
