// Phone controller: pick a car, then drive it.
import { confetti } from "./confetti.js";
import { connectHub, escapeHtml, formatLap } from "./net.js";
import { createSound } from "./sound.js";
import { createTilt } from "./tilt.js";

const $ = (sel) => document.querySelector(sel);
const clamp01 = (v) => Math.max(0, Math.min(1, v));

// --- identity (persisted so a reloaded/reconnected phone keeps its car) ---
// crypto.randomUUID needs HTTPS; getRandomValues works on plain http.
function randomId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
}
// The secure (https) page has its own storage: the link to it carries who we are.
const handover = new URLSearchParams(location.hash.slice(1));
if (handover.get("id")) {
  localStorage.setItem("od.playerId", handover.get("id"));
  if (handover.get("name")) localStorage.setItem("od.name", handover.get("name"));
  history.replaceState(null, "", location.pathname);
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
let profile = null;
const sound = createSound("od.sound");
const tilt = createTilt((dir) => hub.send({ type: "lane", dir }));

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
      profile = msg.profile ?? null;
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
    sound.play("count");
    return;
  }
  if (ev.kind === "go" && mine) {
    goUntil = performance.now() + 1000;
    navigator.vibrate?.(300);
    sound.play("go");
    render();
    setTimeout(render, 1050);
    return;
  }
  if (ev.kind === "lost") {
    toast(ev.carId === myCarId ? "Your car lost its connection!" : `⚠ ${ev.car} is stuck in lane ${ev.lane}`);
    return;
  }
  if (onBattleEvent(ev)) return;
  if (ev.carId !== myCarId) return;
  if (ev.kind === "record") {
    toast(ev.level === "track" ? `🏁 TRACK RECORD! ${formatLap(ev.time)}` : `Your best lap yet: ${formatLap(ev.time)}`);
    sound.play("record");
  } else if (ev.kind === "jumpstart") {
    sound.play("denied");
    toast(`JUMP START! +${ev.penalty}s penalty`);
    navigator.vibrate?.([100, 60, 100, 60, 100]);
  } else if (ev.kind === "finish") {
    toast(ev.place === 1 ? `🏆 YOU WIN! ${formatLap(ev.time)}` : `Finished P${ev.place} · ${formatLap(ev.time)}`);
    navigator.vibrate?.([60, 40, 60, 40, 200]);
    sound.play(ev.place === 1 ? "win" : "lap");
    if (ev.place === 1) confetti(myColor());
  } else if (ev.kind === "lap") {
    const of = ev.of ? `/${ev.of}` : "";
    toast(`Lap ${ev.lap}${of} · ${formatLap(ev.time)}${ev.best ? " ★ best" : ""}`);
    navigator.vibrate?.([30, 40, 30]);
    sound.play("lap");
  } else if (ev.kind === "lowbattery") {
    toast("Battery low: charge soon");
  } else if (ev.kind === "offtrack") {
    toast("Off track! Put your car back on.");
    navigator.vibrate?.(200);
  }
}

const myColor = () => state?.cars.find((c) => c.id === myCarId)?.color;

function shake() {
  const el = $("#drive");
  el.classList.remove("shake");
  void el.offsetWidth; // restart the animation
  el.classList.add("shake");
  const hurt = $("#hurt");
  hurt.classList.remove("on");
  void hurt.offsetWidth;
  hurt.classList.add("on");
}

// Returns true when the event is dealt with.
function onBattleEvent(ev) {
  const me = ev.carId === myCarId;
  const byMe = ev.byCar === myCarId;
  switch (ev.kind) {
    case "shot":
      if (me) sound.play(ev.weapon);
      return true;
    case "hit":
      if (me && ev.shielded) {
        toast("🛡️ Blocked!");
        sound.play("blocked");
      } else if (me) {
        shake();
        sound.play(ev.weapon === "mine" ? "explosion" : "hit");
        navigator.vibrate?.(ev.weapon === "mine" ? [200, 50, 200] : 90);
        if (ev.weapon === "mine") toast(byMe ? "💣 Your own mine!" : `💣 ${ev.by}'s mine!`);
        if (ev.weapon === "emp") toast(`⚡ Zapped by ${ev.by}!`);
      } else if (byMe) {
        sound.play(ev.shielded ? "blocked" : "hit");
        if (ev.weapon === "mine") toast(`💣 ${ev.driver} hit your mine!`);
      }
      return true;
    case "takedown":
      if (me) {
        sound.play("explosion");
        navigator.vibrate?.([300, 80, 300]);
      } else if (byMe) {
        toast(`💥 You took out ${ev.driver}! Full recharge`);
        sound.play("record");
        navigator.vibrate?.([40, 40, 40, 40, 120]);
      }
      return true;
    case "respawn":
      if (me) {
        toast("Back in the fight!");
        sound.play("respawn");
      }
      return true;
    case "pickup":
      if (me) {
        toast("🔋 Power zone! +50 energy");
        sound.play("pickup");
        navigator.vibrate?.(40);
      }
      return true;
    case "suddendeath":
      toast("☠️ SUDDEN DEATH! Hits hurt more, blasters reach further");
      sound.play("alarm");
      return true;
    case "out":
      if (me) {
        toast(`You're out! ${ev.left} left`);
        sound.play("lose");
      }
      return true;
    case "results": {
      const mine = ev.results.find((r) => r.carId === myCarId);
      if (mine?.place === 1 && mine.time == null) {
        sound.play("win"); // last car standing: there's no finish line
        confetti(myColor());
      }
      return true;
    }
  }
  return false;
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
  const p = $("#profile");
  p.hidden = !profile || !(profile.races || profile.laps);
  if (!p.hidden) {
    const bits = [`${profile.races} race${profile.races === 1 ? "" : "s"}`, `${profile.wins} 🏆`, `${profile.takedowns} 💥`, `${profile.laps} laps`];
    if (profile.best != null) bits.push(`best here ${formatLap(profile.best)}`);
    p.textContent = bits.join(" · ");
  }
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
  const lapsOnly = !racing || !race.laps; // last car standing has no lap count
  $("#stat-laps").textContent = lapsOnly ? (racing ? entry.lapsDone : car.laps) : `${entry.finishTime != null ? race.laps : entry.lap}/${race.laps}`;
  sound.setEngine(car.status === "connected" && car.targetSpeed ? Math.min(1, car.targetSpeed / 1800) : 0);
  renderBattle(race, entry);
  $("#stat-last").textContent = formatLap(racing ? entry.lastLap : car.lastLap);
  $("#stat-best").textContent = formatLap(racing ? entry.bestLap : car.bestLap);
  renderRace(race, entry);
  document.querySelectorAll("#lane-pips i").forEach((pip, i) => pip.classList.toggle("on", car.lane === i));

  let problem = "";
  if (car.status === "connecting") problem = "Connecting to car…";
  else if (car.status !== "connected") problem = "Car disconnected. Reconnecting…";
  else if (car.offTrack) problem = "Off track! Put the car back on the track.";
  alert.textContent = problem;
  alert.hidden = !problem;
}

let weaponsShown = "";
function renderBattle(race, entry) {
  const b = race.phase === "racing" ? entry?.battle : null;
  const armed = Boolean(b) && !b.out && !b.done;
  $("#vitals").hidden = !b;
  $("#weapons").hidden = !armed;
  $("#drive").classList.toggle("armed", armed);
  if (!armed) stopFiring();
  if (!b) return;
  const weapons = race.battle.weapons;
  const kinds = Object.keys(weapons).filter((k) => k !== "blaster");
  if (kinds.join() !== weaponsShown) {
    weaponsShown = kinds.join();
    $("#specials").innerHTML = kinds
      .map((k) => `<button data-weapon="${k}" aria-label="${weapons[k].name}"><b>${weapons[k].icon}</b><small>${weapons[k].name}</small><small>⚡${weapons[k].energy}</small></button>`)
      .join("");
  }
  document.querySelectorAll("[data-weapon]").forEach((el) => {
    const k = el.dataset.weapon;
    el.classList.toggle("empty", b.energy < weapons[k].energy || b.down > 0 || b.zapped);
    el.classList.toggle("active", (k === "shield" && b.shield) || (k === "boost" && b.boost) || (k === "tractor" && !!b.pulling));
  });
  $("#fire").classList.toggle("locked", Boolean(b.aim));
  $("#aim").textContent = b.aim ? `🎯 ${b.aim}` : "no target";
  $("#hp-bar").style.width = `${b.hp}%`;
  $("#hp-text").textContent = `♥ ${b.hp}`;
  $("#energy-bar").style.width = `${b.energy}%`;
  $("#energy-text").textContent = `⚡ ${b.energy}`;
  $("#score").textContent = `💥 ${b.takedowns}${b.lives != null ? `  ${"♥".repeat(b.lives) || "OUT"}` : ""}`;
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
  } else if (entry?.battle && race.phase === "racing" && entry.battle.down > 0) {
    big = "KNOCKED OUT";
    sub = `Back in ${Math.ceil(entry.battle.down)}…`;
    tone = "tone-down";
  } else if (race.phase === "results" && race.results.length && !resultsDismissed) {
    const mine = race.results.find((r) => r.carId === myCarId);
    big = !mine ? "RESULTS" : mine.place === 1 ? "🏆 YOU WIN" : mine.place ? `P${mine.place}` : mine.status.toUpperCase();
    sub = "Tap to close";
    tone = "tone-results";
    rows = race.results
      .map((r) => {
        const place = r.place ?? r.status.toUpperCase();
        const time = r.time != null ? formatLap(r.time) : r.survived != null ? `out at ${formatLap(r.survived)}` : "–";
        const kills = r.takedowns ? ` · ${r.takedowns} 💥` : "";
        const extra = kills + (r.reaction != null ? ` · react ${r.reaction.toFixed(2)}s` : r.jumpStart ? " · jump start" : "");
        return `<li class="${r.carId === myCarId ? "me" : ""}" style="--car:${r.color}">
          <b>${place}</b><span>${escapeHtml(r.driver)}</span>
          <em>${time}${r.fastest ? " ⚡" : ""}${extra}</em></li>`;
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
// --- weapons ---
// Holding FIRE keeps shooting; the tractor beam pulls for as long as it's held.
let firing = null;
let beaming = false;
function fire(weapon, el) {
  if (el?.classList.contains("empty")) sound.play("denied");
  hub.send({ type: "fire", weapon });
}
function stopFiring() {
  clearInterval(firing);
  firing = null;
  if (beaming) hub.send({ type: "fire", weapon: "tractor", on: false });
  beaming = false;
}
let pressedAt = 0;
const held = new Map(); // pointer id -> weapon button, so two thumbs don't mix
$("#weapons").addEventListener("pointerdown", (e) => {
  const el = e.target.closest("[data-weapon]");
  if (!el) return;
  e.preventDefault();
  const weapon = el.dataset.weapon;
  held.set(e.pointerId, el);
  pressedAt = performance.now();
  el.classList.add("pressed");
  navigator.vibrate?.(12);
  fire(weapon, el);
  if (weapon === "blaster") {
    clearInterval(firing);
    firing = setInterval(() => fire("blaster"), 200); // the hub enforces the real rate
  } else if (weapon === "tractor") beaming = true;
});
for (const type of ["pointerup", "pointercancel"]) {
  addEventListener(type, (e) => {
    const el = held.get(e.pointerId);
    if (!el) return;
    held.delete(e.pointerId);
    el.classList.remove("pressed");
    if (el.dataset.weapon === "tractor" && performance.now() - pressedAt < 400) toast("🧲 Hold it down to pull");
    if (el.dataset.weapon === "blaster" || el.dataset.weapon === "tractor") stopFiring();
  });
}

// --- sound and tilt ---
addEventListener("pointerdown", () => sound.unlock());
function showToggles() {
  $("#sound").textContent = sound.on ? "🔊" : "🔇";
  $("#sound").setAttribute("aria-pressed", sound.on);
  $("#tilt").classList.toggle("on", tilt.active);
  $("#tilt").setAttribute("aria-pressed", tilt.active);
}
$("#sound").addEventListener("click", () => {
  sound.setOn(!sound.on);
  showToggles();
});
$("#tilt").addEventListener("click", async () => {
  if (tilt.active) {
    tilt.stop();
    toast("Tilt steering off");
  } else if (tilt.supported()) {
    const ok = await tilt.start().catch(() => false);
    toast(ok ? "Tilt steering on: lean to change lanes" : "Your phone didn't allow motion sensors");
  } else if (state?.secureUrl) {
    const link = $("#tilt-link");
    link.textContent = state.secureUrl;
    link.href = `${state.secureUrl}#${new URLSearchParams({ id: playerId, name: nameInput.value })}`;
    $("#tilt-help").showModal();
  } else toast("Tilt steering isn't available on this phone");
  showToggles();
});
$("#tilt-close").addEventListener("click", () => $("#tilt-help").close());
showToggles();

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
  if (document.visibilityState === "hidden") {
    setThrottle(0);
    stopFiring();
    sound.setEngine(0);
  }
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
    f: () => fire("blaster"),
    1: () => fire("mine"),
    2: () => fire("tractor"),
    3: () => fire("emp"),
    4: () => fire("shield"),
    5: () => fire("boost"),
  };
  const action = actions[e.key];
  if (action) {
    e.preventDefault();
    action();
  }
});

addEventListener("keyup", (e) => {
  if (e.key === "2") hub.send({ type: "fire", weapon: "tractor", on: false });
});

// iOS: block pinch-zoom gestures that slip past user-scalable=no.
document.addEventListener("gesturestart", (e) => e.preventDefault());
