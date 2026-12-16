# Architecture and roadmap

## Why this stack

The goal is the fewest moving parts that run on both a Mac laptop and a Raspberry Pi, with nothing to install on the phones.

| Piece | Choice | Why |
|---|---|---|
| Bluetooth | **Python + bleak** | Pure-Python cross-platform BLE: CoreBluetooth on macOS, BlueZ on Linux and the Pi. No native compiling. Mature and async. |
| Web + realtime | **aiohttp** | One library serves the pages *and* the WebSockets, in the same asyncio event loop as bleak, so car events and phone input share one thread with no locks. |
| Phone UI | **Plain HTML/CSS/JS modules** | No build step, no framework, and it loads instantly on any phone browser. A WebSocket over plain `http://` on a LAN works in iOS Safari and Android Chrome. |
| QR code | **segno** | Pure Python. Prints the join link in the terminal and on the dashboard. |

Alternatives considered:

- **Node.js + noble**: one language end to end, but noble is a native addon that frequently breaks on new Node and macOS releases. bleak has no native build.
- **Web Bluetooth straight from each phone**: iOS Safari doesn't support Web Bluetooth. It would also scatter game state across phones, leaving no single source of truth for laps, hits and race control.
- **A native app**: what Anki did. It defeats "open a link and play".

## How the pieces fit

```
Phone ──JSON over WebSocket──▶ server.py ──▶ hub.py ──▶ cars.py ──BLE bytes──▶ car
  ▲                                            │            ▲
  └──────── state snapshots (≤10 Hz) ──────────┘            └── notifications (position, battery…)
```

One asyncio event loop runs everything:

1. **`protocol.py`**: pure encode/decode of the Overdrive wire format (`[size][id][payload]`, little-endian). It has no I/O, so it's easy to unit-test.
2. **`cars.py`**: a `Car` holds live telemetry (road piece, lateral offset, speed, battery) and the driving API (`set_speed`, `change_lane`, `u_turn`, colors). Speed changes are *coalesced*: the newest value wins and is sent at most every 40 ms, so a phone sliding its throttle can't flood the Bluetooth link. `BleCar` adds the bleak transport.
3. **`sim.py`**: `SimCar` consumes the same command bytes and emits the same notification bytes as a real car, while driving a virtual oval. Everything above the transport gets exercised without hardware or drained batteries.
4. **`race.py`**: lap detection from road-piece reports (entering piece 34 = crossing the finish line).
5. **`hub.py`**: the game server. It tracks players (identified by a random id stored on the phone), who drives which car, throttle mapping, safety stops, and events (laps, off-track). It broadcasts a full state snapshot to every screen whenever something changes.
6. **`server.py`**: HTTP routes, the `/ws` endpoint, and the QR code.

### Phone ↔ hub messages

Phone → hub:

| `type` | Fields | Meaning |
|---|---|---|
| `hello` | `role` (`controller`/`dashboard`), `playerId`, `name` | First message on every (re)connect |
| `claim` / `release` | `carId` | Take or give up a car |
| `input` | `throttle` 0..1 | Sent on change and every 250 ms as a heartbeat |
| `lane` | `dir` -1/+1 | Change lanes |
| `uturn` | | U-turn |
| `scan`, `stopAll`, `resetLaps` | | Dashboard race control |
| `raceStart` / `raceAbort` / `raceEnd` | `laps` | Start a race, abort it (stops every car), leave the results screen |

Hub → phone:

| `type` | Meaning |
|---|---|
| `state` | Every car's telemetry, driver, laps and times. Sent when anything changes (≤10 Hz) and at least every 2 s, which phones use to detect a dead socket |
| `you` | Your player id and current car. `stopped` + `reason` when the hub forced a stop |
| `event` | `lap`, `offtrack`, `info`, and in races `race` (phase change), `countdown`, `go`, `jumpstart`, `finish`, `results` |
| `error` | Shown as a toast |

### Latency budget

Thumb → phone JS (~1 frame) → Wi-Fi (~5–20 ms) → hub → BLE write without response (one connection interval, ~15–30 ms) → car. Roughly 30–60 ms end to end, which is responsive enough that the car feels attached to your thumb.

### Safety model

The hub is the only thing that can move a car, and it fails toward stopped:

- **Deadman**: no input from a phone for 1 s → stop that car and reset that phone's slider.
- **Force stops** (deadman, STOP ALL) briefly ignore in-flight throttle messages, so a phone can't immediately undo them.
- Phones reset the throttle to 0 on reconnect and when the page is hidden.
- Ctrl-C → every car gets speed 0 and a clean Bluetooth disconnect.

## Overdrive protocol cheat sheet

Service `BE15BEEF-6186-407E-8381-0BD89C4D8DF4`. Write commands to `…BEE1`, subscribe to notifications on `…BEE0`.

| Id | Direction | Message | Payload |
|---|---|---|---|
| 0x90 | → car | SDK mode (required after connecting) | `on:u8, flags:u8` (`0x01` = override localization) |
| 0x24 | → car | Set speed | `speed:i16 mm/s, accel:i16 mm/s², respect_limit:u8` |
| 0x25 | → car | Change lane | `h_speed:u16, h_accel:u16, offset:f32 mm, hop:u8, tag:u8` |
| 0x2C | → car | Set offset from road center | `offset:f32` (calibration) |
| 0x32 | → car | Turn | `type:u8` (3 = U-turn), `trigger:u8` (0 = now) |
| 0x33 | → car | Lights pattern | `count:u8` + 3× `(channel, effect, start, end, cycles/10s)` |
| 0x1A / 0x1B | ↔ | Battery request / response | `mV:u16` |
| 0x27 | ← car | Position update | `location:u8, piece:u8, offset:f32, speed:u16, flags:u8, …` |
| 0x29 | ← car | Transition (entered a new piece) | `…, left/right wheel distance (cm)` (useful for mapping curves) |
| 0x2B | ← car | Delocalized (lost the track) | |

Road pieces: 33/34 start/finish, 17/18/20/23 curves, 36/39/40/48/51 straights, 10 intersection.

## Roadmap

### Phase 1: Prototype ✅ (this repo)

Car discovery, auto-connect, per-car colors, a phone controller (throttle, lanes, U-turn, stop), lap counting, the dashboard, the simulator, safety stops, and tests.

### Phase 2: Validate on hardware

Run `test-drive` on each car and record what the cars actually report: lane offsets and sign, the finish piece id, U-turn behavior, lights, and battery range. Look for unknown message ids with `-v`. Fix the constants, and then mark the "verify" table in the README as confirmed.

### Phase 3: Race mode ✅ (in [opendrive/racing.py](../opendrive/racing.py))

- **Grid → countdown → race → results**, run from the dashboard (1/3/5/10 laps). Every car with a driver enters.
- **Grid**: the hub drives each car slowly to the finish piece in its own lane (U-turning any car that faces backwards) and parks it there. Cars that don't arrive within 30 s don't start.
- **Countdown on the cars' own lights**: three red blinks, then green. Throttle before green is a **jump start**: a 2 s penalty and no reaction time.
- Laps count from the start signal. Live positions come from laps plus piece transitions since the line. Finished cars keep driving (a victory lap), because a car parked on a live track gets hit.
- The race ends when everyone finishes, or 20 s after the winner. Results show total time, best lap, the fastest lap of the race (⚡) and reaction times.
- Still to do: confetti, sound, and a lap-validity check (laps currently count in either direction, so a U-turn shuttle across the line could be abused).

### Phase 4: Track map

- **Scan lap**: one car drives a slow lap and records the sequence of road pieces. Curve direction comes from the left/right wheel distances in transition messages.
- The dashboard draws the track and shows live car dots on it.
- Each car's **progress** (piece index + location within the piece) gives exact running order and gaps. That's the foundation for weapons.

### Phase 5: Battle mode (the fun part)

Virtual weapons with **physical consequences**: the hub actually slows, shoves or stops the target car.

| Weapon | Energy | Targeting | Effect on the target car |
|---|---|---|---|
| **Blaster** (primary) | 15 | Nearest car ahead within ~1.5 pieces, same or adjacent lane | 10 damage. Speed capped at 60% for 0.6 s, engine lights flash |
| **Tractor beam** (hold) | drains | Car directly ahead | Target slows. You get a draft speed bonus |
| **Mine** | 35 | Dropped at your piece + lane | First car through it takes 25 damage and spins out (stop, red flash, 1 s) |
| **EMP** | 60 | Everyone within 1 piece | Throttle dead for 1.5 s |
| **Shield** | 30 | Self | Absorbs the next hit within 3 s |
| **Boost** | 25 | Self | Max speed +25% for 2 s |

- HP 100, energy 100, regenerating ~15/s. At 0 HP a car is **disabled**: it coasts to a stop, throbs red, and respawns after 4 s.
- **Power zones** (a liberty): the dashboard lights up a random piece and lane. Drive through it to refill energy, which pulls people into lane battles.
- Modes: *Battle race* (laps, plus a bonus per takedown), *Last car standing*, *Time trial*.
- Phone controls grow a **FIRE** button under the left thumb and a weapon selector. Hits trigger screen shake, sound and vibration (Android).

### Phase 6: Feel and polish

- Sound: engine hum tied to speed, weapon sounds, and announcer callouts through Web Audio on the phones and the dashboard.
- **Tilt-to-steer** lanes like the original app. iOS motion sensors require HTTPS, so this needs a local certificate (mkcert) or a self-signed one plus a one-time trust step.
- Add-to-home-screen manifest, persistent player profiles and records, car stats (speed and handling) as handicaps.

### Phase 7: Raspberry Pi hub

- Pi 4 or 5 with Raspberry Pi OS. Same code: bleak uses BlueZ. Run it as a `systemd` service.
- Make the Pi its own Wi-Fi hotspot (`nmcli device wifi hotspot ssid OPENDRIVE …`) so the whole set is portable, and print a QR card for the box lid.
- The onboard Bluetooth handles about 4 simultaneous car connections. For more, add a USB Bluetooth dongle and split cars across adapters (bleak supports choosing an adapter).
