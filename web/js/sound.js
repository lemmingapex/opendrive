// All sound is synthesized with Web Audio: no files to load.
//
// Browsers only allow sound after a tap, so call unlock() from a tap handler.

const store = {
  get: (k) => { try { return localStorage.getItem(k); } catch { return null; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

export function createSound(key, { announcer = false, onByDefault = true } = {}) {
  let ctx = null;
  let master = null;
  let engine = null;
  let noise = null;
  let on = (store.get(key) ?? (onByDefault ? "1" : "0")) === "1";

  function unlock() {
    if (!on) return;
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!ctx && Ctx) {
      ctx = new Ctx();
      master = ctx.createGain();
      master.gain.value = 0.5;
      const limiter = ctx.createDynamicsCompressor();
      master.connect(limiter).connect(ctx.destination);
      noise = ctx.createBuffer(1, ctx.sampleRate, ctx.sampleRate);
      const data = noise.getChannelData(0);
      for (let i = 0; i < data.length; i++) data[i] = Math.random() * 2 - 1;
    }
    if (ctx?.state === "suspended") ctx.resume().catch(() => {});
  }

  function setOn(value) {
    on = value;
    store.set(key, on ? "1" : "0");
    if (on) unlock();
    else {
      setEngine(0);
      ctx?.suspend().catch(() => {});
      window.speechSynthesis?.cancel();
    }
  }

  const ready = () => on && ctx && ctx.state === "running";

  // A note that slides from one pitch to another and fades out.
  function tone({ from, to = from, time = 0.15, type = "square", gain = 0.25, delay = 0 }) {
    const t = ctx.currentTime + delay;
    const osc = ctx.createOscillator();
    const amp = ctx.createGain();
    osc.type = type;
    osc.frequency.setValueAtTime(from, t);
    osc.frequency.exponentialRampToValueAtTime(Math.max(20, to), t + time);
    amp.gain.setValueAtTime(gain, t);
    amp.gain.exponentialRampToValueAtTime(0.001, t + time);
    osc.connect(amp).connect(master);
    osc.start(t);
    osc.stop(t + time + 0.02);
  }

  function burst({ time = 0.4, from = 2000, to = 100, gain = 0.5, delay = 0 }) {
    const t = ctx.currentTime + delay;
    const src = ctx.createBufferSource();
    const filter = ctx.createBiquadFilter();
    const amp = ctx.createGain();
    src.buffer = noise;
    filter.type = "lowpass";
    filter.frequency.setValueAtTime(from, t);
    filter.frequency.exponentialRampToValueAtTime(to, t + time);
    amp.gain.setValueAtTime(gain, t);
    amp.gain.exponentialRampToValueAtTime(0.001, t + time);
    src.connect(filter).connect(amp).connect(master);
    src.start(t);
    src.stop(t + time + 0.02);
  }

  const tune = (notes, step, type = "square") =>
    notes.forEach((f, i) => tone({ from: f, time: step * 1.6, type, gain: 0.2, delay: i * step }));

  const SOUNDS = {
    blaster: () => tone({ from: 1400, to: 180, time: 0.16, type: "sawtooth" }),
    mine: () => { tone({ from: 300, to: 120, time: 0.12 }); tone({ from: 900, time: 0.06, delay: 0.14 }); },
    tractor: () => tone({ from: 110, to: 220, time: 0.6, type: "sawtooth", gain: 0.2 }),
    emp: () => { burst({ time: 0.7, from: 6000, to: 200 }); tone({ from: 90, to: 1200, time: 0.5, type: "sawtooth" }); },
    shield: () => { tone({ from: 440, to: 880, time: 0.3, type: "sine" }); tone({ from: 660, to: 1320, time: 0.3, type: "sine", delay: 0.05 }); },
    boost: () => { burst({ time: 0.8, from: 300, to: 3000, gain: 0.35 }); tone({ from: 120, to: 500, time: 0.6, type: "sawtooth" }); },
    hit: () => { burst({ time: 0.22, from: 3000, to: 200 }); tone({ from: 200, to: 60, time: 0.2 }); },
    blocked: () => tone({ from: 1800, to: 1500, time: 0.25, type: "triangle", gain: 0.4 }),
    explosion: () => { burst({ time: 1.1, from: 1800, to: 50, gain: 0.9 }); tone({ from: 120, to: 30, time: 0.9, type: "sine", gain: 0.6 }); },
    pickup: () => tune([660, 880, 1320], 0.06, "triangle"),
    respawn: () => tune([330, 440, 660], 0.09, "triangle"),
    count: () => tone({ from: 440, time: 0.3 }),
    go: () => tone({ from: 880, time: 0.7 }),
    lap: () => tune([784, 1047], 0.09, "triangle"),
    record: () => tune([784, 988, 1175, 1568], 0.09, "triangle"),
    win: () => tune([523, 659, 784, 1047, 784, 1047, 1319], 0.13),
    lose: () => tune([392, 330, 262], 0.18, "triangle"),
    denied: () => tone({ from: 160, to: 120, time: 0.1, gain: 0.15 }),
    alarm: () => tune([700, 500, 700, 500], 0.14),
  };

  function play(name) {
    if (ready() && SOUNDS[name]) SOUNDS[name]();
  }

  // Engine hum: pitch and loudness follow the speed (0 = stopped, 1 = full).
  function setEngine(level) {
    if (!ctx || (!engine && (!level || !ready()))) return;
    if (!engine) {
      const osc = [ctx.createOscillator(), ctx.createOscillator()];
      const filter = ctx.createBiquadFilter();
      const amp = ctx.createGain();
      osc.forEach((o) => { o.type = "sawtooth"; o.connect(filter); o.start(); });
      osc[1].detune.value = 14;
      filter.type = "lowpass";
      amp.gain.value = 0;
      filter.connect(amp).connect(master);
      engine = { osc, filter, amp };
    }
    const t = ctx.currentTime;
    engine.osc.forEach((o, i) => o.frequency.setTargetAtTime((45 + 130 * level) * (i ? 1 : 2), t, 0.12));
    engine.filter.frequency.setTargetAtTime(200 + 1100 * level, t, 0.12);
    engine.amp.gain.setTargetAtTime(level > 0 ? 0.05 + 0.09 * level : 0, t, 0.1);
  }

  // Spoken announcements. Only the newest matters: don't let them queue up.
  function say(text) {
    if (!announcer || !on || !ctx || !window.speechSynthesis) return;
    speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(text);
    u.rate = 1.15;
    u.pitch = 0.8;
    speechSynthesis.speak(u);
  }

  return { unlock, play, setEngine, say, setOn, get on() { return on; }, get running() { return Boolean(ready()); } };
}
