// Shared race dashboard for the laptop screen.
import { confetti } from "./confetti.js";
import { connectHub, escapeHtml, formatLap } from "./net.js";
import { createSound } from "./sound.js";

const $ = (sel) => document.querySelector(sel);
const ROAD_HALF_WIDTH = 72; // mm: 16 fine lanes x 9 mm
const LANE_DIVIDERS = [-45, 0, 45]; // between the 4 lanes, which are 45 mm apart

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
$("#map-track").addEventListener("click", () => hub.send({ type: "mapTrack" }));
$("#reset").addEventListener("click", () => hub.send({ type: "resetLaps" }));
$("#stop-all").addEventListener("click", () => hub.send({ type: "stopAll" }));
const startRace = () =>
  hub.send({
    type: "raceStart",
    laps: Number($("#race-laps").value),
    mode: $("#race-mode").value,
    bots: Number($("#race-bots").value),
    skill: $("#race-skill").value,
  });
$("#speed-level").addEventListener("change", (e) => hub.send({ type: "speedLevel", level: e.target.value }));
$("#cards").addEventListener("change", (e) => {
  const card = e.target.closest("[data-car-id]");
  if (card) hub.send({ type: "handicap", carId: card.dataset.carId, percent: Number(e.target.value) });
});
$("#obstacles").addEventListener("click", (e) => {
  const button = e.target.closest("[data-clear]");
  if (button) hub.send({ type: "clearObstacle", carId: button.dataset.clear });
});

// Browsers only play sound after a click, so any click on the page wakes it up.
const sound = createSound("od.dash.sound", { announcer: true });
const showSound = () => ($("#sound").textContent = sound.on ? (sound.running ? "🔊" : "🔈 Click for sound") : "🔇");
addEventListener("pointerdown", () => {
  sound.unlock();
  setTimeout(showSound, 150);
});
$("#sound").addEventListener("click", () => {
  if (sound.on && !sound.running) return; // that click just woke it up
  sound.setOn(!sound.on);
  setTimeout(showSound, 150);
});
showSound();
for (const menu of ["#race-mode", "#race-bots"]) {
  $(menu).addEventListener("change", () => state && renderRaceChrome(state.race)); // they show or hide other menus
}
$("#race-start").addEventListener("click", startRace);
$("#race-again").addEventListener("click", startRace);
$("#line-up").addEventListener("click", () => hub.send({ type: "lineUp" }));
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
  renderTrack(state.track, state.race);
  renderObstacles(state.obstacles ?? []);
  renderRecords(state.records ?? { table: [] });
  const level = $("#speed-level");
  if (!level.options.length) {
    for (const [name, mmPerSecond] of Object.entries(state.speedLevels)) {
      level.add(new Option(`${name[0].toUpperCase()}${name.slice(1)} (${mmPerSecond} mm/s)`, name));
    }
  }
  if (document.activeElement !== level) level.value = state.speedLevel ?? "";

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

let lastObstacles = "";
function renderObstacles(list) {
  const html = list
    .map((o) => `<div><b>⚠ ${escapeHtml(o.car)} lost its connection in lane ${o.lane + 1}.</b>
      <span>Take it off the track. Other cars are keeping out of that lane.</span>
      <button data-clear="${escapeHtml(o.carId)}">It's off the track</button></div>`)
    .join("");
  if (html === lastObstacles) return;
  lastObstacles = html;
  $("#obstacles").innerHTML = html;
  $("#obstacles").hidden = !html;
}

let lastRecords = "";
function renderRecords({ track, table }) {
  const html = table
    .map((r, i) => `<li><b>${i + 1}</b><span>${escapeHtml(r.driver)}</span><em>${formatLap(r.time)}</em></li>`)
    .join("") + (track ? `<li class="who">Record: ${escapeHtml(track.driver)} in ${escapeHtml(track.car)}, ${track.date}</li>` : "");
  if (html === lastRecords) return;
  lastRecords = html;
  $("#record-table").innerHTML = html;
  $("#records").hidden = !table.length;
}

function createCard(car) {
  const card = document.createElement("article");
  card.className = "card";
  card.dataset.carId = car.id;
  card.innerHTML = `
    <div class="card-top">
      <span class="pos" data-f="pos"></span>
      <div class="who"><h3 data-f="name"></h3><p data-f="driver"></p></div>
      <span class="badge" data-f="status"></span>
    </div>
    <div class="tag" data-f="tag" hidden></div>
    <div class="vitals" data-f="vitals" hidden>
      <div class="gauge hp"><i data-f="hpbar"></i><span data-f="hp"></span></div>
      <div class="gauge energy"><i data-f="energybar"></i><span data-f="energy"></span></div>
      <div class="score" data-f="score"></div>
    </div>
    <div class="laps"><b data-f="laps"></b><span>LAPS</span></div>
    <div class="times">
      <div><small>LAST</small><b data-f="last"></b></div>
      <div><small>BEST</small><b data-f="best"></b></div>
    </div>
    <div class="speed"><div class="bar"><i data-f="speedbar"></i></div><span data-f="speed"></span></div>
    <div class="road">${LANE_DIVIDERS.map((o) => `<i style="left:${pct(o)}%"></i>`).join("")}<span class="dot" data-f="dot"></span></div>
    <footer><span data-f="battery"></span><span data-f="debug"></span>
      <label title="Handicap: this car's share of the top speed">Power
        <select data-f="handicap"><option>100</option><option>90</option><option>80</option><option>70</option></select>%</label></footer>`;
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
  card.classList.toggle("offtrack", car.offTrack);
  const race = state.race;
  const entry = race.entries[car.id];
  f.pos.textContent = entry ? `P${entry.pos}` : race.phase === "idle" ? position : "–";
  card.classList.toggle("spectating", race.phase !== "idle" && !entry);
  f.name.textContent = car.name;
  f.driver.textContent = car.driver ? `${car.bot ? "🤖 " : ""}${car.driver}${car.driverOnline ? "" : " (away)"}` : "No driver";
  const offTrack = car.offTrack;
  f.status.textContent = car.onCharger ? "ON CHARGER" : offTrack ? "OFF TRACK" : car.status;
  f.status.className = `badge ${car.status === "connected" && !offTrack ? "on" : "off"}`;
  f.laps.textContent = entry ? (race.laps ? `${entry.lapsDone}/${race.laps}` : entry.lapsDone) : car.laps;
  if (document.activeElement !== f.handicap) f.handicap.value = car.handicap ?? 100;
  const b = entry?.battle;
  f.vitals.hidden = !b;
  card.classList.toggle("down", Boolean(b) && (b.down > 0 || b.out));
  if (b) {
    f.hpbar.style.width = `${b.hp}%`;
    f.hp.textContent = `♥ ${b.hp}`;
    f.energybar.style.width = `${b.energy}%`;
    f.energy.textContent = `⚡ ${b.energy}`;
    f.score.textContent = `💥 ${b.takedowns}${b.lives != null ? ` · ${"♥".repeat(b.lives) || "OUT"}` : ""}`;
  }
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
  if (entry.battle && race.phase === "racing") {
    if (entry.battle.out) return "OUT";
    if (entry.battle.down > 0) return `KNOCKED OUT · ${Math.ceil(entry.battle.down)}`;
    if (entry.battle.shield) return "🛡️ SHIELD";
    if (entry.battle.zapped) return "⚡ ZAPPED";
  }
  if (race.mode === "last") return "";
  if (entry.place) return entry.place === 1 ? "🏆 WINNER" : `FINISHED P${entry.place}`;
  if (entry.penalty > 0) return `JUMP START · ${entry.penalty.toFixed(1)}s`;
  if (race.phase === "results") return "DID NOT FINISH";
  if (entry.gap != null) return entry.gap < 0.1 ? "WHEEL TO WHEEL" : `+${entry.gap.toFixed(1)}s BEHIND THE LEADER`;
  return "";
}

function renderRaceChrome(race) {
  const phase = race.phase;
  const active = ["grid", "countdown", "racing"].includes(phase);
  $("#race-start").hidden = $("#line-up").hidden = phase !== "idle";
  $("#race-mode-box").hidden = active;
  $("#race-laps-box").hidden = active || $("#race-mode").value === "last";
  $("#race-bots-box").hidden = active;
  $("#race-skill-box").hidden = active || $("#race-bots").value === "0";
  $("#race-abort").hidden = !active;
  $("#race-abort").textContent = race.onlyLineUp ? "Stop line-up" : "Abort race";
  $("#race-again").hidden = phase !== "results";
  $("#race-free").hidden = phase !== "results";
  $("#reset").hidden = phase !== "idle";

  const bar = $("#race-bar");
  bar.hidden = phase === "idle";
  bar.className = `race-bar phase-${phase}`;
  const entries = Object.values(race.entries);
  const laps = race.laps ? `${race.laps} lap${race.laps === 1 ? "" : "s"}` : "3 lives each";
  const name = (race.modeName ?? "Race").toUpperCase();
  let title = "";
  if (phase === "grid") {
    const ready = entries.filter((e) => e.gridded).length;
    title = `${race.onlyLineUp ? "" : `${name} · ${laps} · `}Lining up: ${ready}/${entries.length} on the ${race.onlyLineUp ? "line" : "grid"}`;
  } else if (phase === "countdown") {
    title = `${name} · ${laps} · Get ready…`;
  } else if (phase === "racing") {
    const leader = entries.find((e) => e.pos === 1);
    title = race.laps
      ? `${name} · Lap ${leader ? leader.lap : 1}/${race.laps}`
      : `${name} · ${entries.filter((e) => e.battle && !e.battle.out).length} left${race.battle?.suddenDeath ? " · SUDDEN DEATH" : ""}`;
  } else if (phase === "results") {
    title = `${name} FINISHED`;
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
        ${r.takedowns != null ? `<span class="stat"><small>TAKEDOWNS</small><b>${r.takedowns} 💥</b></span>` : ""}
        <span class="stat"><small>${r.lives != null ? "LASTED" : "TIME"}</small><b>${r.lives != null ? (r.survived != null ? formatLap(r.survived) : "to the end") : r.time != null ? formatLap(r.time) : "–"}</b></span>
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
    sound.play("count");
    return;
  } else if (ev.kind === "go") {
    showCountdown("GO!", "green");
    text = "GO GO GO!";
    sound.play("go");
    sound.say("Go! Go! Go!");
  } else if (ev.kind === "jumpstart") {
    text = `${ev.driver} jumped the start! +${ev.penalty}s`;
    sound.say(`${ev.driver} jumped the start!`);
  } else if (ev.kind === "finish") {
    text = ev.place === 1 ? `🏆 ${ev.driver} wins in ${formatLap(ev.time)}!` : `${ev.driver} finishes P${ev.place} (${formatLap(ev.time)})`;
    banner(ev.place === 1 ? `🏆 ${escapeHtml(ev.driver)} <em>WINS!</em>` : `${escapeHtml(ev.driver)} · P${ev.place}`, ev.carId);
    if (ev.place === 1) celebrate(ev.driver, ev.carId);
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
    if (ev.of && ev.lap === ev.of - 1 && !finalLapCalled) {
      finalLapCalled = true;
      sound.say(`${ev.driver} is on the final lap!`);
    }
  } else if (ev.kind === "race") {
    finalLapCalled = false;
    if (ev.phase === "grid") sound.say("Drivers, line up!");
    return;
  } else if (ev.kind === "record") {
    if (ev.level !== "track") return;
    text = `🏁 Track record! ${ev.driver}: ${formatLap(ev.time)}`;
    banner(`🏁 TRACK RECORD <em>${formatLap(ev.time)}</em>`, ev.carId);
    sound.play("record");
    sound.say(`New track record by ${ev.driver}!`);
  } else if (ev.kind === "lost") {
    text = `⚠ ${ev.car} lost its connection in lane ${ev.lane}`;
    sound.play("alarm");
    sound.say(`Warning. ${ev.car} is stuck in lane ${ev.lane}.`);
  } else if (ev.kind === "shot") {
    drawShot(ev);
    sound.play(ev.weapon);
    return;
  } else if (ev.kind === "hit") {
    sound.play(ev.shielded ? "blocked" : ev.weapon === "mine" ? "explosion" : "hit");
    pulse(ev.carId, ev.shielded ? "#ffffff" : "#ff3b30");
    if (ev.weapon !== "mine") return;
    text = ev.byCar === ev.carId ? `💣 ${ev.driver} hit their own mine!` : `💣 ${ev.driver} hit ${ev.by}'s mine`;
  } else if (ev.kind === "takedown") {
    text = ev.by ? `💥 ${ev.by} took out ${ev.driver}!` : `💥 ${ev.driver} blew themselves up!`;
    banner(ev.by ? `${escapeHtml(ev.by)} 💥 <em>${escapeHtml(ev.driver)}</em>` : `💥 ${escapeHtml(ev.driver)}`, ev.byCar ?? ev.carId);
    sound.play("explosion");
    sound.say(ev.by ? `${ev.by} takes out ${ev.driver}!` : `${ev.driver} is down!`);
  } else if (ev.kind === "suddendeath") {
    text = "☠️ Sudden death! Hits do much more damage, and blasters reach further every second";
    banner("☠️ <em>SUDDEN DEATH</em>");
    sound.play("alarm");
    sound.say("Sudden death!");
  } else if (ev.kind === "out") {
    text = `${ev.driver} is out! ${ev.left} left`;
  } else if (ev.kind === "pickup") {
    sound.play("pickup");
    pulse(ev.carId, "#30d158");
    return;
  } else if (ev.kind === "results") {
    const best = ev.results.find((r) => r.place === 1);
    if (!best || best.lives == null) return; // races are celebrated at the finish line
    text = `🏆 ${best.driver} is the last car standing!`;
    celebrate(best.driver, best.carId);
  } else if (ev.kind === "offtrack") {
    text = `${ev.car} is off the track!`;
  } else if (ev.kind === "badlap") {
    text = `${ev.driver || ev.car}: lap not counted. Drive the whole track!`;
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

let finalLapCalled = false;
function celebrate(driver, carId) {
  sound.play("win");
  setTimeout(() => sound.say(`${driver} wins!`), 900);
  confetti(state?.cars.find((c) => c.id === carId)?.color);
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

// ---------------------------------------------------------------------------
// Track map: drawn from the hub's piece list, with a live dot for each car.
// Units are mm; y points down. Piece geometry mirrors opendrive/track.py.

const SVG_NS = "http://www.w3.org/2000/svg";
let trackVersion = -1;
let trackMap = null;
const carDots = new Map(); // car id -> { el, base, lo, hi, rev, speed, at, i, offset }

function pose(p, s, off) {
  const R = trackMap.curveRadius;
  const nx = -Math.sin(p.h), ny = Math.cos(p.h); // right of travel
  if (!p.turn) return [p.x + Math.cos(p.h) * s + nx * off, p.y + Math.sin(p.h) * s + ny * off];
  const t = p.turn;
  const cx = p.x + t * nx * R, cy = p.y + t * ny * R;
  const a = (t * s) / R;
  const ux0 = -t * nx, uy0 = -t * ny;
  const ux = ux0 * Math.cos(a) - uy0 * Math.sin(a), uy = ux0 * Math.sin(a) + uy0 * Math.cos(a);
  const r = R - t * off;
  return [cx + ux * r, cy + uy * r];
}

function piecePath(p, off) {
  const [x0, y0] = pose(p, 0, off);
  const [x1, y1] = pose(p, p.len, off);
  if (!p.turn) return `M${x0.toFixed(1)} ${y0.toFixed(1)}L${x1.toFixed(1)} ${y1.toFixed(1)}`;
  const r = trackMap.curveRadius - p.turn * off;
  return `M${x0.toFixed(1)} ${y0.toFixed(1)}A${r.toFixed(1)} ${r.toFixed(1)} 0 0 ${p.turn > 0 ? 1 : 0} ${x1.toFixed(1)} ${y1.toFixed(1)}`;
}

function svgEl(tag, attrs, parent) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  parent?.appendChild(el);
  return el;
}

function across(p, s, cls, svg, along = 0) {
  const hw = trackMap.roadHalfWidth;
  const dx = Math.cos(p.h) * along, dy = Math.sin(p.h) * along;
  const [x0, y0] = pose(p, s, -hw);
  const [x1, y1] = pose(p, s, hw);
  svgEl("line", { x1: x0 + dx, y1: y0 + dy, x2: x1 + dx, y2: y1 + dy, class: cls }, svg);
}

function drawTrack(map) {
  const svg = $("#track-svg");
  svg.replaceChildren();
  carDots.clear();
  trackMap = map;
  if (!map) return;
  const pad = 40;
  const [x0, y0, x1, y1] = map.bounds;
  svg.setAttribute("viewBox", `${x0 - pad} ${y0 - pad} ${x1 - x0 + 2 * pad} ${y1 - y0 + 2 * pad}`);
  const hw = map.roadHalfWidth;
  const all = (off) => map.pieces.map((p) => piecePath(p, off)).join("");
  svgEl("path", { d: all(0), class: "road", "stroke-width": 2 * hw }, svg);
  for (const p of map.pieces) across(p, 0, "seam", svg);
  for (const off of LANE_DIVIDERS) svgEl("path", { d: all(off), class: "divider" }, svg);
  for (const off of [-hw, hw]) svgEl("path", { d: all(off), class: "edge" }, svg);
  // The finish line: where lap counting happens (the start of the first piece).
  across(map.pieces[0], 0, "checker-a", svg, -6);
  across(map.pieces[0], 0, "checker-b", svg, 6);
  svgEl("g", { id: "track-items" }, svg);
  svgEl("g", { id: "track-shots" }, svg);
  svgEl("g", { id: "track-cars" }, svg);
}

function renderTrack(track, race) {
  const map = track.map;
  if (track.version !== trackVersion) {
    trackVersion = track.version;
    drawTrack(map);
  }
  $("#track-svg").toggleAttribute("hidden", !map); // SVG elements have no .hidden
  $("#track-svg").classList.toggle("stale", !!map?.stale);
  $("#track-empty").hidden = !!map || !!track.mapping;
  const summary = $("#track-summary");
  const mapButton = $("#map-track");
  mapButton.disabled = !!track.mapping || race.phase !== "idle";
  mapButton.textContent = map ? "Map again" : "Map track";
  if (track.mapping) {
    summary.textContent = `Mapping: ${track.mapping.cars} driving a slow lap…`;
    summary.className = "track-summary busy";
  } else if (map?.stale) {
    summary.textContent = "Track changed? Map it again, or drive two clean laps";
    summary.className = "track-summary warn";
  } else {
    summary.textContent = map ? map.summary : "";
    summary.className = "track-summary";
  }
  if (!map) return;

  renderItems(race.battle);
  const layer = $("#track-cars");
  const now = performance.now();
  const seen = new Set();
  for (const car of state.cars) {
    if (!car.track || car.status !== "connected") continue;
    seen.add(car.id);
    let dot = carDots.get(car.id);
    if (!dot) {
      const el = svgEl("g", { class: "car" }, layer);
      svgEl("circle", { r: 34 }, el);
      svgEl("text", {}, el);
      dot = { el };
      carDots.set(car.id, dot);
    }
    Object.assign(dot, {
      base: car.track.mm, lo: car.track.lo, hi: car.track.hi, rev: car.track.rev, i: car.track.i,
      speed: car.speed, offset: car.offset ?? 0, at: now,
    });
    dot.el.style.setProperty("--car", car.color);
    dot.el.querySelector("circle").setAttribute("fill", car.color);
    const entry = race.entries[car.id];
    dot.el.querySelector("text").textContent = entry ? entry.pos : (car.driver || car.name).slice(0, 1).toUpperCase();
    dot.el.classList.toggle("offtrack", car.offTrack);
    const b = entry?.battle;
    dot.el.classList.toggle("down", Boolean(b) && (b.down > 0 || b.out));
    dot.el.classList.toggle("shield", Boolean(b) && (b.shield || b.safe));
    dot.pulling = b?.pulling ?? null;
    dot.el.classList.toggle("stale", !!map.stale);
  }
  for (const [id, dot] of carDots) {
    if (!seen.has(id)) {
      dot.el.remove();
      carDots.delete(id);
    }
  }
}

const LANE_MM = [-67.5, -22.5, 22.5, 67.5];
function placeAt(mm, lane) {
  const p = trackMap.pieces.find((q) => mm < q.start + q.len) ?? trackMap.pieces.at(-1);
  return pose(p, mm - p.start, LANE_MM[lane]);
}

let lastItems = "";
function renderItems(battle) {
  const items = battle ? [...battle.zones.map((z) => ({ ...z, icon: "🔋", cls: "zone" })), ...battle.mines.map((m) => ({ ...m, icon: "💣", cls: "mine" }))] : [];
  const key = items.map((i) => i.cls + i.id + i.mm).join();
  if (key === lastItems && $("#track-items").childElementCount === items.length) return;
  lastItems = key;
  const layer = $("#track-items");
  layer.replaceChildren();
  for (const item of items) {
    const [x, y] = placeAt(item.mm, item.lane);
    const g = svgEl("g", { class: item.cls, transform: `translate(${x.toFixed(1)} ${y.toFixed(1)})` }, layer);
    const owner = state.cars.find((c) => c.id === item.owner);
    svgEl("circle", { r: item.cls === "zone" ? 30 : 22, style: owner ? `stroke:${owner.color}` : "" }, g);
    svgEl("text", {}, g).textContent = item.icon;
  }
}

function drawShot(ev) {
  const from = carDots.get(ev.carId)?.xy;
  const layer = $("#track-shots");
  if (!from || !layer) return;
  const color = state?.cars.find((c) => c.id === ev.carId)?.color ?? "#fff";
  if (ev.weapon === "emp") {
    const ring = svgEl("circle", { cx: from[0], cy: from[1], r: 500, class: "emp-ring" }, layer);
    setTimeout(() => ring.remove(), 700);
  } else if (ev.weapon === "blaster") {
    const to = carDots.get(ev.target)?.xy;
    if (!to) return pulse(ev.carId, color);
    const line = svgEl("line", { x1: from[0], y1: from[1], x2: to[0], y2: to[1], class: "laser", stroke: color }, layer);
    setTimeout(() => line.remove(), 220);
  }
}

function pulse(carId, color) {
  const at = carDots.get(carId)?.xy;
  if (!at) return;
  const ring = svgEl("circle", { cx: at[0], cy: at[1], r: 90, class: "pulse", stroke: color }, $("#track-shots"));
  setTimeout(() => ring.remove(), 450);
}

const beams = new Map(); // car id -> tractor beam line
function animateBeams() {
  for (const [id, dot] of carDots) {
    const target = dot.pulling && carDots.get(dot.pulling);
    let line = beams.get(id);
    if (!target?.xy || !dot.xy) {
      line?.remove();
      beams.delete(id);
      continue;
    }
    if (!line?.isConnected) {
      line = svgEl("line", { class: "beam" }, $("#track-shots"));
      beams.set(id, line);
    }
    for (const [k, v] of [["x1", dot.xy[0]], ["y1", dot.xy[1]], ["x2", target.xy[0]], ["y2", target.xy[1]]]) line.setAttribute(k, v);
  }
}

// Between hub updates, slide each dot along its piece at the car's speed.
function animateCars() {
  if (trackMap) {
    const now = performance.now();
    for (const dot of carDots.values()) {
      const p = trackMap.pieces[dot.i];
      if (!p) continue;
      const moved = (dot.speed * (now - dot.at)) / 1000;
      const mm = Math.max(dot.lo, Math.min(dot.hi, dot.base + (dot.rev ? -moved : moved)));
      const [x, y] = pose(p, mm - p.start, dot.offset);
      dot.xy = [x, y];
      dot.el.setAttribute("transform", `translate(${x.toFixed(1)} ${y.toFixed(1)})`);
    }
    animateBeams();
  }
  requestAnimationFrame(animateCars);
}
requestAnimationFrame(animateCars);
