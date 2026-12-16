// Phone controller: pick a car, then drive it.
import { connectHub, escapeHtml, formatLap } from "./net.js";

const $ = (sel) => document.querySelector(sel);
const clamp01 = (v) => Math.max(0, Math.min(1, v));

// --- identity (persisted so a reloaded/reconnected phone keeps its car) ---
// crypto.randomUUID needs HTTPS; getRandomValues works on plain http.
function randomId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
}
const playerId = localStorage.getItem("od.playerId") || randomId();
localStorage.setItem("od.playerId", playerId);

const nameInput = $("#name");
nameInput.value = localStorage.getItem("od.name") || `Driver ${Math.floor(Math.random() * 90 + 10)}`;

let state = null;
let myCarId = null;
let goUntil = 0; // show "GO!" until this time
let resultsDismissed = false;
let throttle = 0;
let lastSent = { value: -1, at: 0 };

const hub = connectHub({
  hello: () => ({ type: "hello", role: "controller", playerId, name: nameInput.value.trim() }),
  onMessage,
  onStatus: (ok) => {
    $("#conn").hidden = ok;
    if (!ok) setThrottle(0, false); // never resume at speed after a reconnect
  },
});

function onMessage(msg) {
  switch (msg.type) {
    case "state":
      state = msg;
      render();
      break;
    case "you":
      if (msg.stopped) {
        setThrottle(0, false);
        toast(msg.reason || "Car stopped");
      }
      if (msg.carId !== myCarId) {
        myCarId = msg.carId;
        setThrottle(0, false);
      }
      render();
      break;
    case "event":
      onEvent(msg);
      break;
    case "error":
      toast(msg.message);
      break;
  }
}

function onEvent(ev) {
  const mine = Boolean(myCarId && state?.race?.entries?.[myCarId]);
  if (ev.kind === "race") {
    if (ev.phase !== "results") resultsDismissed = false;
    return;
  }
  if (ev.kind === "countdown" && mine) {
    navigator.vibrate?.(80);
    return;
  }
  if (ev.kind === "go" && mine) {
    goUntil = performance.now() + 1000;
    navigator.vibrate?.(300);
    render();
    setTimeout(render, 1050);
    return;
  }
  if (ev.carId !== myCarId) return;
  if (ev.kind === "jumpstart") {
    toast(`JUMP START! +${ev.penalty}s penalty`);
    navigator.vibrate?.([100, 60, 100, 60, 100]);
  } else if (ev.kind === "finish") {
    toast(ev.place === 1 ? `🏆 YOU WIN! ${formatLap(ev.time)}` : `Finished P${ev.place} · ${formatLap(ev.time)}`);
    navigator.vibrate?.([60, 40, 60, 40, 200]);
  } else if (ev.kind === "lap") {
    const of = ev.of ? `/${ev.of}` : "";
    toast(`Lap ${ev.lap}${of} · ${formatLap(ev.time)}${ev.best ? " ★ best" : ""}`);
    navigator.vibrate?.([30, 40, 30]);
  } else if (ev.kind === "lowbattery") {
    toast("Battery low: charge soon");
  } else if (ev.kind === "offtrack") {
    toast("Off track! Put your car back on.");
    navigator.vibrate?.(200);
  }
}

// --- rendering ---

function render() {
  const driving = Boolean(myCarId);
  $("#pick").hidden = driving;
  $("#drive").hidden = !driving;
  if (!state) return;
  if (driving) renderDrive(state.cars.find((c) => c.id === myCarId));
  else renderPick();
}

let lastPickHtml = "";
function renderPick() {
  const html = state.cars
    .map((car) => {
      const taken = car.driver && car.id !== myCarId;
      const status = car.status === "connected" ? "Ready" : car.status === "connecting" ? "Connecting…" : "Offline";
      const battery = car.lowBattery ? " · LOW BATTERY" : car.battery != null ? ` · ${car.battery}%` : "";
      return `<button class="car-card" data-car="${escapeHtml(car.id)}" style="--car:${car.color}" ${taken ? "disabled" : ""}>
        <span class="swatch"></span>
        <span class="car-name">${escapeHtml(car.name)}</span>
        <span class="car-meta">${status}${battery}</span>
        <span class="car-driver">${taken ? `Driven by ${escapeHtml(car.driver)}` : "Free"}</span>
      </button>`;
    })
    .join("");
  if (html !== lastPickHtml) {
    $("#car-list").innerHTML = html;
    lastPickHtml = html;
  }
  $("#no-cars").hidden = state.cars.length > 0;
}

function renderDrive(car) {
  const alert = $("#car-alert");
  if (!car) {
    alert.textContent = "This car is no longer available.";
    alert.hidden = false;
    return;
  }
  document.body.style.setProperty("--car", car.color);
  $("#hud-name").textContent = car.driver ? `${car.name} · ${car.driver}` : car.name;
  $("#hud-battery").textContent = car.lowBattery ? "LOW BATTERY" : car.battery != null ? `${car.battery}%` : "";
  $("#hud-battery").classList.toggle("low", car.lowBattery);
  const race = state.race;
  const entry = race.entries[car.id];
  const racing = Boolean(entry) && race.phase !== "idle";
  $("#stat-pos-box").hidden = !racing;
  $("#stat-pos").textContent = entry ? `P${entry.pos}` : "–";
  $("#stat-speed").textContent = car.speed;
  $("#stat-laps").textContent = racing ? `${entry.finishTime != null ? race.laps : entry.lap}/${race.laps}` : car.laps;
  $("#stat-last").textContent = formatLap(racing ? entry.lastLap : car.lastLap);
  $("#stat-best").textContent = formatLap(racing ? entry.bestLap : car.bestLap);
  renderRace(race, entry);
  document.querySelectorAll("#lane-pips i").forEach((pip, i) => pip.classList.toggle("on", car.lane === i));

  let problem = "";
  if (car.status === "connecting") problem = "Connecting to car…";
  else if (car.status !== "connected") problem = "Car disconnected. Reconnecting…";
  else if (car.delocalized) problem = "Off track! Put the car back on the track.";
  alert.textContent = problem;
  alert.hidden = !problem;
}

function renderRace(race, entry) {
  let big = "";
  let sub = "";
  let tone = "";
  let rows = "";
  if (entry && race.phase === "grid") {
    const waiting = Object.values(race.entries).filter((e) => !e.gridded && !e.dns).length;
    big = entry.gridded ? "ON THE GRID" : "LINING UP";
    sub = entry.gridded ? `Waiting for ${waiting} more car${waiting === 1 ? "" : "s"}` : "Your car is driving to the start line";
  } else if (entry && race.phase === "countdown") {
    big = String(race.countdown || "");
    sub = "Hit the throttle on GREEN";
    tone = "tone-red";
  } else if (entry && race.phase === "racing" && performance.now() < goUntil) {
    big = "GO!";
    tone = "tone-green";
  } else if (entry && race.phase === "racing" && entry.penalty > 0) {
    big = "JUMP START";
    sub = `Penalty: ${entry.penalty.toFixed(1)}s`;
    tone = "tone-red";
  } else if (race.phase === "results" && race.results.length && !resultsDismissed) {
    const mine = race.results.find((r) => r.carId === myCarId);
    big = !mine ? "RESULTS" : mine.place === 1 ? "🏆 YOU WIN" : mine.place ? `P${mine.place}` : mine.status.toUpperCase();
    sub = "Tap to close";
    tone = "tone-results";
    rows = race.results
      .map((r) => {
        const place = r.place ?? r.status.toUpperCase();
        const extra = r.reaction != null ? ` · react ${r.reaction.toFixed(2)}s` : r.jumpStart ? " · jump start" : "";
        return `<li class="${r.carId === myCarId ? "me" : ""}" style="--car:${r.color}">
          <b>${place}</b><span>${escapeHtml(r.driver)}</span>
          <em>${r.time != null ? formatLap(r.time) : "–"}${r.fastest ? " ⚡" : ""}${extra}</em></li>`;
      })
      .join("");
  }
  const overlay = $("#race-overlay");
  overlay.hidden = !big;
  overlay.className = `race-overlay ${tone}`;
  $("#race-big").textContent = big;
  $("#race-sub").textContent = sub;
  if (rows !== lastResultRows) {
    $("#race-results").innerHTML = rows;
    lastResultRows = rows;
  }
}
let lastResultRows = "";

$("#race-overlay").addEventListener("click", () => {
  if (state?.race?.phase === "results") {
    resultsDismissed = true;
    render();
  }
});

let toastTimer = null;
function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2200);
}

// --- pick screen ---

$("#car-list").addEventListener("click", (e) => {
  const card = e.target.closest("[data-car]");
  if (!card || card.disabled) return;
  hub.send({ type: "claim", carId: card.dataset.car });
  document.documentElement.requestFullscreen?.().catch(() => {}); // Android only
});

nameInput.addEventListener("change", () => {
  const name = nameInput.value.trim() || "Driver";
  nameInput.value = name;
  localStorage.setItem("od.name", name);
  hub.send({ type: "hello", role: "controller", playerId, name });
});

// --- driving controls ---

const throttleEl = $("#throttle");
let throttlePointer = null;

function throttleFromEvent(e) {
  const r = throttleEl.getBoundingClientRect();
  return clamp01((r.bottom - e.clientY) / r.height);
}
throttleEl.addEventListener("pointerdown", (e) => {
  throttlePointer = e.pointerId;
  throttleEl.setPointerCapture(e.pointerId);
  setThrottle(throttleFromEvent(e));
});
throttleEl.addEventListener("pointermove", (e) => {
  if (e.pointerId === throttlePointer) setThrottle(throttleFromEvent(e));
});
for (const type of ["pointerup", "pointercancel"]) {
  throttleEl.addEventListener(type, (e) => {
    if (e.pointerId === throttlePointer) throttlePointer = null;
  });
}

function setThrottle(value, send = true) {
  throttle = value < 0.03 ? 0 : value;
  throttleEl.style.setProperty("--t", throttle.toFixed(3));
  if (send) pushInput(true);
}

// Send on change (max ~25/s) and every 250ms as a heartbeat. If the hub stops
// hearing from us for 1s it stops the car (phone locked, out of range...).
function pushInput(changed = false) {
  if (!myCarId) return;
  const now = performance.now();
  const due = changed ? now - lastSent.at >= 40 : throttle !== lastSent.value || now - lastSent.at >= 250;
  if (due && hub.send({ type: "input", throttle })) lastSent = { value: throttle, at: now };
}
setInterval(() => pushInput(false), 50);

function bindPress(el, action) {
  el.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    el.classList.add("pressed");
    action();
    navigator.vibrate?.(12);
  });
  for (const type of ["pointerup", "pointercancel", "pointerleave"]) {
    el.addEventListener(type, () => el.classList.remove("pressed"));
  }
}
const laneLeft = () => hub.send({ type: "lane", dir: -1 });
const laneRight = () => hub.send({ type: "lane", dir: 1 });
const uTurn = () => hub.send({ type: "uturn" });
const stop = () => setThrottle(0);

bindPress($("#lane-left"), laneLeft);
bindPress($("#lane-right"), laneRight);
bindPress($("#uturn"), uTurn);
bindPress($("#stop"), stop);
$("#leave").addEventListener("click", () => {
  setThrottle(0);
  hub.send({ type: "release" });
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") setThrottle(0);
});

// Keyboard, handy when testing from a laptop browser.
addEventListener("keydown", (e) => {
  if (!myCarId || e.target === nameInput || e.repeat) return;
  const actions = {
    ArrowUp: () => setThrottle(clamp01(throttle + 0.1)),
    ArrowDown: () => setThrottle(clamp01(throttle - 0.1)),
    ArrowLeft: laneLeft,
    ArrowRight: laneRight,
    " ": stop,
    u: uTurn,
  };
  const action = actions[e.key];
  if (action) {
    e.preventDefault();
    action();
  }
});

// iOS: block pinch-zoom gestures that slip past user-scalable=no.
document.addEventListener("gesturestart", (e) => e.preventDefault());
