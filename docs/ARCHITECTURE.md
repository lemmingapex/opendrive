# Architecture and roadmap

## Why this stack

The goal is the fewest moving parts that run on a laptop, with nothing to install on the phones.

| Piece | Choice | Why |
|---|---|---|
| Bluetooth | **Python + bleak** | Pure-Python cross-platform BLE: CoreBluetooth on macOS, BlueZ on Linux. No native compiling. Mature and async. |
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
3. **`sim.py`**: `SimCar` consumes the same command bytes and emits the same notification bytes as a real car (wheel distances included), while driving a copy of the real test oval. Everything above the transport gets exercised without hardware or drained batteries.
4. **`track.py`**: the track map. A `LapRecorder` per car turns positions and transitions into pieces and finds clean laps; `map_from_laps` builds the map (piece order from the ids, curve direction from the wheel distances, standard-kit geometry). A `CarTracker` per car follows it around the map and decides when it crosses the line, and whether that crossing is a real lap. Without a map it falls back to "came off piece 34 forwards".
5. **`race.py`**: lap timing (`LapCounter.crossed`), pieces since the line, and split times for gaps.
6. **`racing.py`**: race mode (grid, countdown on the cars' lights, race, results), with **`battle.py`** for weapons, **`driving.py`** for speed assists and **`records.py`** for profiles and best laps.
7. **`hub.py`**: the game server. It tracks players (identified by a random id stored on the phone), who drives which car, throttle mapping, safety stops, the track map (mapping lap, passive learning, saving it) and events (laps, off-track). It broadcasts a full state snapshot to every screen whenever something changes.
8. **`server.py`**: HTTP routes, the `/ws` endpoint, and the QR code.

### Phone ↔ hub messages

Phone → hub:

| `type` | Fields | Meaning |
|---|---|---|
| `hello` | `role` (`controller`/`dashboard`), `playerId`, `name`, `guest` | First message on every (re)connect. A `guest` (test scripts) leaves no records |
| `claim` / `release` | `carId` | Take or give up a car |
| `input` | `throttle` 0..1 | Sent on change and every 250 ms as a heartbeat |
| `lane` | `dir` -1/+1 | Change lanes |
| `uturn` | | U-turn |
| `scan`, `stopAll`, `resetLaps` | | Dashboard race control |
| `fire` | `weapon`, `on` (false = let go of the tractor beam) | Use a weapon |
| `speedLevel` / `handicap` / `clearObstacle` | `level` / `carId`, `percent` / `carId` | Top speed; one car's share of it; a lost car was taken off the track |
| `raceStart` / `raceAbort` / `raceEnd` | `laps`, `mode` (`race`/`battle`/`last`), `bots` (0–3), `skill` (`easy`/`medium`/`hard`) | Start a race, abort it (stops every car), leave the results screen |
| `lineUp` | | Drive every car on the track to the line and leave it there (`raceAbort` or STOP ALL cancels it) |
| `mapTrack` | | Drive every car round slowly until one has done a clean lap (STOP ALL cancels it) |

Hub → phone:

| `type` | Meaning |
|---|---|
| `state` | Every car's telemetry, driver, laps, times and place on the map (`track`: piece index, mm from the line, the piece's span, reversed), plus `track` (map pieces with their start poses, `version`, whether it's `stale`, and the `mapping` lap in progress). Sent when anything changes (≤10 Hz) and at least every 2 s, which phones use to detect a dead socket |
| `you` | Your player id and current car. `stopped` + `reason` when the hub forced a stop |
| `event` | `lap`, `badlap` (crossed the line without driving the lap), `offtrack`, `info`, and in races `race` (phase change), `countdown`, `go`, `jumpstart`, `finish`, `results`; also `lost` (a car dropped out on the track), `record`, and in battles `shot`, `hit`, `takedown`, `respawn`, `pickup`, `suddendeath`, `out` |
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
| 0x2C | → car | Set offset from road center | `offset:f32`. Only changes where the car *believes* it is: follow it with a lane change to move the car |
| 0x32 | → car | Turn | `type:u8` (3 = U-turn), `trigger:u8` (0 = now). Not reliable: the car may spin 360° and carry on |
| 0x4A | → car | Stop at the next piece joint | none. The car brakes itself, with no Bluetooth delay |
| 0x33 | → car | Lights pattern | `count:u8` + 3× `(channel, effect, start, end, cycles/10s)` |
| 0x1A / 0x1B | ↔ | Battery request / response | `mV:u16` |
| 0x27 | ← car | Position update | `location:u8, piece:u8, offset:f32, speed:u16, flags:u8, …`. Flag 0x40: reading this piece backwards (piece laid the other way round, or car driving backwards) |
| 0x29 | ← car | Transition (entered a new piece) | `…`, then at payload bytes 14/15 the left/right wheel distance (cm) on the piece just left: the inside wheel is shorter on a curve. A U-turn also sends one spurious transition |
| 0x2B | ← car | Delocalized (lost the track) | |
| 0x4D | ← car | Jolt | Fires on a bump, but also on the car's own lane changes and hard stops. Two cars jolting at the same moment may have touched |

Road pieces: 34 then 33 are start/finish (the painted line is the joint between them), 17/18/20/23 curves, 36/39/40/48/51 straights, 10 intersection.

## Roadmap

### Phase 1: Prototype ✅ (this repo)

Car discovery, auto-connect, per-car colors, a phone controller (throttle, lanes, U-turn, stop), lap counting, the dashboard, the simulator, safety stops, and tests.

### Phase 2: Validate on hardware ✅

Checked on a real Groundshock, and recorded in [tests/fixtures/](../tests/fixtures/): model ids, the finish piece, lane offsets and their sign, location-id lane calibration, U-turns and the reversed flag, engine lights, wheel distances, and the battery flags. See the table in the README. 0x86 (sent once on connect) is reported by other projects to mean "cycle overtime"; the hub ignores it.

### Phase 3: Race mode ✅ (in [opendrive/racing.py](../opendrive/racing.py))

- **Grid → countdown → race → results**, run from the dashboard (5 or 10 laps). Every car with a driver enters.
- **Grid**: every car starts at the painted line, each in its own lane. The hub drives the cars round slowly. When one is on piece 34, settled in its lane, the hub sends "stop at the next joint" (0x4A), and that joint is the line. Cars often miss the one code on 34 that comes early enough, so with a map the hub also asks by itself, 220 mm onto 34. (Not sooner: the car slows to a crawl as soon as it's asked, and on carpet a long crawl can stall.) A car that still stalls short of the line gets a push after 3 s. A car that isn't ready in time goes round again. Lanes are assigned once the cars have calibrated, in their left-to-right order, so lane changes never cross. A car that reads the start/finish piece backwards is facing the wrong way and gets U-turned; with a map, so does a car that reads any other piece the wrong way twice in a row. Real cars often spin a full circle instead of half of one, so the hub checks the next track codes and tries again after 1.5 s. Cars that come off the track, or don't arrive within 75 s, don't start.
- **Countdown on the cars' own lights**: three red blinks, then green. Throttle before green is a **jump start**: a 2 s penalty and no reaction time.
- Laps count from the start signal. Live positions come from laps plus piece transitions since the line. Finished cars keep driving (a victory lap), because a car parked on a live track gets hit.
- The race ends when everyone finishes, or 20 s after the winner. Results show total time, best lap, the fastest lap of the race (⚡) and reaction times.
- **Lanes**: the four lane centers are ±22.5 and ±67.5 mm from the road's center, 45 mm apart. A car reads its real lane from the road's codes, and the hub steers it back after two reports in a row outside its lane. Checked with three cars racing two laps: all 211 readings were on the lane center.

### Phase 4: Track map ✅ (in [opendrive/track.py](../opendrive/track.py))

- **Mapping lap**: **Map track** on the dashboard sends every car on the track round at the same slow speed (lights pulsing cyan), so none is in another's way. The first clean lap by any of them becomes the map. The piece ids give the order; the wheel distances in transition messages give each curve's direction. Geometry is the standard kit's: straights 560 mm (start/finish split 340 + 220), curves 90° with a 280 mm center-line radius.
- **Pieces laid backwards**: a car reads them backwards (flag 0x40) while driving forwards, and a backwards curve turns the other way. The map records which pieces are flipped, and a car is driving backwards only when the flag disagrees with its piece's orientation. Confirmed with four cars on a 13-piece track with four flipped pieces ([tests/fixtures/big_track/](../tests/fixtures/big_track/)).
- **Passive learning**: two clean laps in a row by any car (the same piece order, a loop that closes) build or rebuild the map. Saved to `~/.opendrive/track.json`.
- **Laps start at the painted line**: piece 33 is the first piece of the map and 34 the last.
- **Changed tracks**: the same unknown piece reported twice within a minute marks the map stale. One-off unknown pieces are misreads (about 1 report in 400) and are ignored. Laps fall back to the simple rule until the track is re-mapped.
- **Following cars**: each car's tracker steps one piece per transition (backwards when reversed) and is corrected by position reports. Repeated ids (two 18s) are told apart by the piece before. The dashboard draws the track with a live dot per car, slid along between updates at the car's speed.
- **Lap validity**: a crossing counts only if the car drove at least all but one piece since the line. If the hub lost track of the car on the way (a hard bump can look like a joint), the lap counts, but not for the records. Tested against a real recording of a U-turn shuttle.
- **Gaps**: each lap counter records when a car first reached each piece of each lap. The gap to the leader is the difference at the same point.
- Not yet: the position within a piece comes from speed × time since the transition. Location ids also encode it (straights have 3 rows per lane), which could make battle-mode hit checks more precise.

### Phase 5: Battle mode ✅ (in [opendrive/battle.py](../opendrive/battle.py))

Virtual weapons with **physical consequences**: the hub slows the real car. The weapons and their numbers are in the README and in `WEAPONS` / `BattleSettings`.

- **The engine is pure rules**: 20 times a second the hub's drive loop passes in every car's `Spot` (mm along the lap, lane, direction, speed) and the time. Out come events, `speed_effect(car)` (a multiplier and a cap) and `light(car)`. No car or network code, so the rules are tested on plain numbers.
- **Effects only change the speed the driver asks for.** The deadman stop, STOP ALL and the phone's throttle still win.
- **Knocked-out cars crawl** (320 mm/s) instead of stopping, because parked cars get rammed. Cars out of lives drive on without weapons.
- **Modes**: *Battle race* and *Last car standing* (three lives). A takedown refills the winner's energy instead of giving a time bonus, so the order at the line is the result.
- Positions within a piece are dead reckoning from the last joint (tens of mm off), so ranges are generous and mines trigger on "passed it in this lane".
- Checked with four real cars in a 3-lap battle race: hits and knockouts slowed the cars as intended, and all four finished. *Last car standing* needs its sudden death: with 2.5 times the damage alone, two evenly matched cars on a 6.9 m track met once in two minutes and nobody was knocked out. So in sudden death the blaster's range also grows by 10 cm a second. With that, two real cars played to a winner in 92 seconds.
- **First game with a person on a real phone** (against three computer drivers): of 67 shots, 40 had nobody in range and 11 had the car two or more lanes over, and nothing on the phone said so. Now `aim` in each fighter's state names who a shot would hit, and FIRE lights up. Lane changes took about a third of a second from the hub getting the press to the car being done.
- Left out: a *time trial* mode. Lap records cover it: drive alone and beat the table.

**Driving assists** ([opendrive/driving.py](../opendrive/driving.py)), always on:

- **Curves** (`curve_plan`): grip allows a certain speed for each lane's radius. All curves in a row count as one bend with one steady speed, that of its tightest curve in this lane. On the straight in between the hub picks one top speed: where speeding up from the last bend at 1500 mm/s² meets slowing down for the next at 1500. So a straight takes two speed commands: up as the car leaves the bend, down at the braking point. Both are sent early by the 0.12 s the radio takes.
  - Speeding up waits until the car has really left the bend. The first try sent it early too, and used the length of the center line for every lane and the last reported speed. On real cars that told an outside-lane car to speed up in the middle of the last curve, and Groundshock flew off. Now the tracker counts the real length of the lane, and between reports the car's speed follows what it was told (`Car.speed_now`).
  - **How fast through a bend** (`curve_speed`, 850 mm/s on the center line; 1000 at Insane): this is what decides whether cars fishtail. Transitions carry the distance each wheel turned, so sliding can be measured: wheel distance against road length, and the left-right difference against the one at line-up speed. In 3-lap races with three real cars, 1000 → 850 cut that wobble in bends from 5.4 to 2.9 cm (Skull) and from 7.1 to 4.0 (Guardian), for 12% longer laps. Nuke, whose tires grip worst, got faster. 700 was hardly any steadier. The smoother plan itself sends a third of the speed commands but did not reduce the sliding.
  - **Insane** (`_bend_speed`): with a fixed 1000 mm/s in bends, full throttle was safe and slow (a calculated 5.9 s a lap and 1170 mm/s at most on the 13-piece track). So above 75% throttle the bend speed rises to 1500, with quicker acceleration (2500) and braking (2000). Four real cars, flat out: at 1300 none came off in 24 laps (best laps 4.9 to 5.3 s), at 1450 one of four did in about 40 seconds, at 1600 two of three were off within six seconds.
- **Lane changes** (`lane_change_accel`): a swerve at the usual 6000 mm/s² pulls harder sideways than a curve does. Above 600 mm/s it's 2500, or 1500 in a curve: about 0.3 s instead of 0.2 s for one lane.
- **Traffic**: closing in on a slower car in the same lane is limited to 4 mm/s per mm of gap beyond 150 mm.
- The floor is always `min_speed`, because a slower car can't steer out of the way.

### Bots ✅ (in [opendrive/bots.py](../opendrive/bots.py))

- For one race, the hub gives cars nobody picked to up to three bots. A bot is a normal `Player` with a `BotDriver` instead of a phone. The drive loop asks it for `Moves` (throttle, lane, weapon) 20 times a second and handles them like a phone's messages, so every rule and safety stop applies to bots too.
- They dodge mines they notice, overtake, move over to line up a shot, and go for power zones when low. A `Skill` sets the pace, reaction time, rate of fire and how often they notice a mine.
- People come first: outside a race, picking a bot's car takes it over. Bots leave no records.

### Phase 6: Feel and polish ✅, not yet tried on real phones

- **Sound**: everything is synthesized with Web Audio ([web/js/sound.js](../web/js/sound.js)): engine hum, weapons, countdown. The dashboard's announcer uses the browser's speech synthesis.
- **Records and handicaps** in `~/.opendrive/records.json`. Lap records are per track layout, and only laps the map confirms count.
- **Confetti**, home-screen app manifest and icons.
