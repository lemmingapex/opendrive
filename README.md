# OpenDrive

Local multiplayer racing for **Anki Overdrive** cars, years after the official app went dark.

A laptop acts as the hub. It talks to the cars over Bluetooth and serves a web page over Wi-Fi. Friends open that page in the phone browser they already have, pick a car, and drive. The laptop screen is the shared race dashboard: standings, lap times, lane positions, a race feed, and a QR code so people can join.

```
 phones (Safari / Chrome)          laptop hub                         cars
┌──────────────┐  WebSocket   ┌──────────────────────┐   Bluetooth LE  ┌─────┐
│ controller   │◀────────────▶│ aiohttp  ─▶  Hub     │◀──────────────▶ │ car │ x4
└──────────────┘   (Wi-Fi)    │ (web)     (game)     │                 └─────┘
┌──────────────┐              │            │ bleak   │
│ dashboard    │◀────────────▶│            ▼         │
└──────────────┘              └──────────────────────┘
```

**Stack:** Python 3.11+ · [bleak](https://github.com/hbldh/bleak) (Bluetooth) · [aiohttp](https://docs.aiohttp.org) (web + WebSockets) · plain HTML/CSS/JS with no build step. Three dependencies in total. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for why, and for the roadmap.

---

## Walkthrough: drive a car from your phone

Each step checks one layer, so when something goes wrong you know which layer it is.

### 1. Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Try it with simulated cars (no hardware)

```bash
python -m opendrive serve --sim 3
```

- Open **http://localhost:8080/dashboard** on the laptop.
- On your phone (same Wi-Fi), scan the QR code shown in the terminal or on the dashboard. Pick a car, slide the throttle up, and watch the dashboard count laps.
- In a desktop browser you can drive the controller with the keyboard: ↑/↓ throttle, ←/→ lanes, Space to stop, U for U-turn.

If the phone can't load the page, see [Troubleshooting](#troubleshooting). Fix that before moving on.

### 3. Wake the cars and let the laptop use Bluetooth

- Overdrive cars sleep when idle. **Set each car on its charger for a moment, then lift it off.** Its lights come on when it's awake. Put it on the track.
- Close the official Overdrive app on any phone or tablet: **a car accepts only one Bluetooth connection.**
- macOS asks once for Bluetooth permission for the app running Python (Terminal, iTerm or VS Code). If you clicked "Don't allow", turn it on under **System Settings → Privacy & Security → Bluetooth**.

### 4. Find the cars

```bash
python -m opendrive scan
```

Expected output:

```
Scanning 6s for Anki cars (take them off the charger to wake them)...
  Skull          model=9  rssi=-48  id=4F0C1A2E-...
  Groundshock    model=8  rssi=-52  id=91B3D7C0-...
```

On macOS the `id` is a per-computer UUID, not a MAC address. That's expected.

### 5. First drive from the terminal

With a car on the track:

```bash
python -m opendrive test-drive            # first car found
python -m opendrive test-drive --car 4F0C # a specific car, by id prefix
```

The car should light up cyan, drive slowly for 4 seconds, change one lane right, change back, stop, and disconnect. While it runs, the terminal prints what the car reports:

```
    piece=36  location=12  offset=  22.5  speed=398
```

This is the moment to check the hardware assumptions (see [What to verify on real cars](#what-to-verify-on-real-cars)).

### 6. Drive from your phone

```bash
python -m opendrive
```

1. Open the dashboard on the laptop: **http://localhost:8080/dashboard**. Cars are found and connected automatically; press **Scan for cars** to pick up any that woke later. Each car has its own color, close to its paint, on its engine light and on every screen: Nuke green, Guardian silver, Skull red, Groundshock blue, Thermo gold, Big Bang orange. The supertrucks, the Fast & Furious cars, Nuke Phantom and the older Anki Drive cars have theirs too. If two cars would look alike, the second one gets a different color.
2. On the phone, scan the QR code, type your name, and tap a car. The car pulses its light so you can spot it.
3. Drive:
   - **Throttle** (right): drag up and down. It stays where you leave it, like the original app.
   - **◀ ▶**: change lanes.
   - **U-TURN** and **STOP**.

To stop every car at once, press **STOP ALL** on the dashboard (or press Esc), or press Ctrl-C in the terminal.

**Going faster:** the **Speed** menu on the dashboard sets the top speed: Chill (700 mm/s), Normal (1000), Fast (1400) or Insane (1800). With a track map, the hub plans ahead: it speeds up out of a bend, slows down gently before the next one, holds one steady speed through it, and eases off behind a slower car in the same lane. So the extra speed is for the straights. **Insane is dangerous on purpose**: up to three-quarters throttle the hub still gets you round, but above that it lets you into the bends faster and faster, until you fly off. Go flat out on the straights and ease off for the bends. (Bots always ease off.) Without a map, every car is held to a speed that's safe in curves. To even out a race, give a car a **Power** handicap (70–100%) on its card.

**Slow lane changes:** below about 300 mm/s real cars ignore lane changes, so the hub briefly speeds a slow car up to 450 mm/s to change lanes. If you pick a lane while standing still, the car changes over once it's rolling.

Options: `--max-speed 1200` (mm/s at full throttle, default 1000), `--flip-lanes`, `--port`, `-v` (debug logging, including any car messages the decoder doesn't recognize).

### 7. Map the track

Put the cars on the track and press **Map track** on the dashboard. Every car's lights pulse cyan and they all drive slowly at the same speed, so no car runs into a parked one. As soon as any of them completes a clean lap, they stop and the track appears on the dashboard with a live dot for every car. The cars read the piece ids as they drive, and the left and right wheel distances on each piece show which way each curve turns, the same way the original app's scan lap worked. Pieces laid the other way round are fine: the map notes them. On the 13-piece test track, mapping took about 20 seconds.

You can also skip the button: two clean laps in a row by any car teach the hub the track. The map is saved in `~/.opendrive/track.json` (change it with `--track-file`). If you rebuild the track, the hub notices pieces the map doesn't have, says so, and re-maps after the next two clean laps.

With a map, a lap only counts if the car drove the whole track: U-turning back and forth over the line doesn't count, and the race feed calls it out. Races also show each car's gap to the leader.

### 8. Race!

With everyone holding a car, pick 5 or 10 laps on the dashboard and press **Start race**:

1. **Lining up**: the hub drives every car to the painted start/finish line, each in its own lane. The cars go round slowly and brake at the line, so this can take up to a lap or two. Lanes keep the cars' left-to-right order, so nobody cuts across anybody. A car that's off the track, or stuck for 12 seconds, sits the race out. Hands off: throttles are locked.
2. **Countdown**: the cars' engine lights blink **red, red, red**, then turn **green**. Phones and the dashboard count down with them. Touch the throttle before green and you get a **2-second jump-start penalty**.
3. **Race**: positions, laps, gaps to the leader and the race clock update live. When you finish, keep driving: it's a victory lap.
4. **Results**: podium, total times, best laps, the race's fastest lap ⚡ and everyone's reaction time. Press **Race again** or **Free drive**.

**Bots**: short of drivers? Choose 1 to 3 **Bots** and their **Skill** next to the lap count. For one race they drive cars nobody picked, in every mode, and they shoot, dodge mines and overtake. Easy ones are slow and miss a lot; Hard ones are nearly flat out. They never set lap records.

**Line up**: brings every car on the track to the start line, with or without a driver, and leaves it there. It's a quick check that all of them drive and face the right way. If nobody moves after that, **Start race** goes straight to the countdown. Take cars without a driver off the track before you race: they'd be in the way.

**Abort race** or **STOP ALL** stops every car immediately.

### 9. Battle!

Pick a **Mode** next to the lap count (battles need the track map):

- **Battle race**: a normal race, with weapons.
- **Last car standing**: three lives each, laps don't matter, the last one left wins. After a minute it's sudden death: hits do 2.5 times the damage, and blasters reach further every second until they cover the whole track. A car that stays off the track for 15 seconds is out. Needs two drivers (bots count).

| Weapon | Energy | What it does |
|---|---|---|
| **FIRE** (hold it) | 12 | Hits the nearest car ahead, in your lane or the next: 10 damage, and it slows down for a moment. The button lights up and names your target when a shot would hit |
| 💣 Mine | 35 | Stays on the track in your lane. The first car over it takes 25 damage and spins out. After 3 seconds that can be you |
| 🧲 Tractor beam (hold it) | 10, then 22 a second | Holds back the car ahead in your lane and speeds you up |
| ⚡ EMP | 60 | Everyone near you, in front or behind, crawls and can't shoot for 1.5 seconds |
| 🛡️ Shield | 30 | Takes the next hit within 3 seconds |
| 🚀 Boost | 25 | 30% faster for 2 seconds (the hub still brakes for curves) |

Hits happen to the real cars: they slow down and their lights flash (pulsing white means a shield). At 0 health a car is **knocked out**: it crawls and throbs red for 4 seconds, then returns with full health. Taking someone out refills your energy. Drive through a glowing 🔋 **power zone** on the dashboard's map for energy and health.

### 10. Extras

- **Sound**: tap 🔊 on a phone, or click it on the dashboard (which also has an announcer). Browsers stay silent until you've tapped the page once.
- **Add to Home Screen** makes the controller open full screen, like an app.
- **Records**: drivers' races, wins and takedowns, and the best laps for each track layout, are kept in `~/.opendrive/records.json`.

---

## Safety behavior

These are physical toys, so the hub stops cars on its own when control is lost:

- A phone sends its throttle at least every 250 ms. If the hub hears nothing for **1 second** (screen locked, app switched, Wi-Fi dropped), it stops that car and resets the phone's slider to zero.
- When a phone reconnects, its throttle starts at zero, so a car never takes off unexpectedly.
- A dropped phone keeps its car reserved for 30 s, so a quick reload doesn't lose the seat.
- Ctrl-C stops and disconnects every car cleanly.
- If a car loses its connection on the track, everyone is warned and the other cars are moved out of its lane and kept out. Take it off the track, then press **It's off the track** on the dashboard. The lane also opens again when the car reconnects.
- Weapons never start or fully stop a car: a car only moves while its driver holds the throttle, and a hit car crawls instead of parking in everyone's way.

## What to verify on real cars

The Bluetooth protocol comes from Anki's open-source drive-sdk plus community reverse-engineering. Real captures from a Groundshock are saved in [tests/fixtures/](tests/fixtures/) and replayed by the tests.

| Assumption | Status |
|---|---|
| Model id is byte 1 of the manufacturer data | ✅ Confirmed (Groundshock = 8) |
| The painted start/finish line is the joint from piece **34** onto **33** | ✅ Confirmed: laps count there, and cars line up with their noses right on the paint |
| The car can stop itself at the next joint (0x4A) | ✅ Confirmed on all four cars |
| Write-without-response supported (low latency) | ✅ Confirmed |
| Lane changes move the car, and the car reports its new offset | ✅ Confirmed |
| Car reports low battery / on charger (message 0x3F) | ✅ Decoded and shown in the UI |
| Location ids encode the physical lane (16 fine lanes, 4 per painted lane) | ✅ Confirmed. Cars are auto-calibrated from it, and steered back if they drift out of their lane. Lane centers are 45 mm apart |
| Slow cars ignore lane changes | ✅ Measured on four cars: none at 265 mm/s, slow at 300–350, about a second from 420 up |
| A parked car says it's "not on the track" | ✅ Confirmed: until it has driven for about half a second. So the hub only believes it once the car is moving |
| Speed level Fast, braking for curves at `curve_speed` 1000 | ✅ Four cars raced two laps on a 15-piece track and none came off, with up to about 1480 mm/s on straights. Insane (at 90%, three cars on tired batteries) was no faster over a lap, and one car came off |
| Bend speed and fishtailing | ✅ Three cars, 3-lap races at Fast: `curve_speed` 850 instead of 1000 cut the wobble in bends by over 40% on Skull and Guardian, for 12% longer laps. 700 was hardly steadier. So it's 850, and 1000 at Insane |
| Flat out at Insane | ✅ Four cars: bends at 1300 mm/s, no crash in 24 laps; at 1450 one car flew off; at 1600 two of three did right away. So full throttle at Insane means 1500 |
| A track with a bridge (figure eight) | ✅ Mapped in one lap and drawn right, as a flat crossing. No trouble at Normal. At Fast two cars lost control in the curve right after the bridge, in a few dozen passes |
| Bots | ✅ A Hard bot drove Nuke to the end of a 3-lap battle race against a test driver |
| A U-turn makes a car say "not on the track" | ✅ Seen on a real Skull, for one second. The hub waits 2.5 seconds without track codes before believing it |
| Track codes in curves at speed | ✅ Above about 950 mm/s cars stop reporting codes in curves. The hub follows them by the joints between pieces |
| Sound and home-screen app on real phones | ❓ Not tried yet |
| Negative offset is "left" | ✅ Confirmed: ◀ moves the car to its own left (`--flip-lanes` exists if a car ever disagrees) |
| U-turn (0x32) | ⚠️ Works about 7 times in 10. Of 27 tries on real cars, 19 worked, 6 spun a full circle and carried on the same way, and 2 came off the track. While lining up, the hub checks the track codes after a turn and tries again: all 9 cars that started the wrong way round reached the line, in under 30 seconds |
| Position flag 0x40 | ✅ Means "reading this piece backwards": either the piece is laid the other way round, or the car is driving backwards. Only the start/finish piece, or the track map, tells which. Lanes read mirrored on such pieces |
| Curve location ids | ✅ Decoded: 2 code rows per lane for lanes 0-9, 3 for lanes 10-15, so cars calibrate their lane on curves too |
| Engine color via lights pattern (0x33) | ✅ Confirmed: the race countdown blinks red, red, red, then green on a real car |
| Transition message carries each wheel's distance (cm) on the piece just left | ✅ Confirmed: the inside wheel is shorter on curves, so the track maps from one lap of recordings |

**Batteries:** worn cells can report "fully charged" and still sag into low battery within a minute of driving, then shut off. (With new cells, all four test cars ran the full battery test without a low flag, staying around 3.9 V.) The dashboard and phone show **LOW BATTERY** when the car itself raises that flag, and the hub reconnects automatically once the car is charged and woken.

To check battery health, put the cars on the track and run:

```bash
python -m opendrive battery-test
```

Every car drives gently in its own lane, and each one stops as soon as it raises its low-battery flag. The report gives the time each car lasted and a verdict. A healthy car runs the full 2 minutes without the flag. Worn cells usually flag within seconds. Don't trust the charger's green light or the voltage read on the charger: worn cells report "fully charged" there too.

## Troubleshooting

- **Phone can't open the page**: the phone and laptop must be on the same Wi-Fi network. Guest and corporate networks often block device-to-device traffic. On macOS, accept the "allow incoming connections" prompt for Python, or check **System Settings → Network → Firewall**. As a last resort, a phone hotspot with the laptop joined to it works.
- **`scan` finds nothing**: wake the cars (step 3), check that no other app is connected to them, and charge them.
- **Car connects but won't move**: it must be on the track and able to read it. Lift it, set it back down, and try a higher throttle. Very low speeds can stall on curves.
- **A car fishtails in bends**: its tires are dusty or worn. Clean them with a damp cloth, use a lower speed level, or give it a lower **Power**.
- **"OFF TRACK"**: the car lost the track, usually by flying out of a curve at high speed. Put it back on.

## Development

```bash
python -m unittest discover -s tests -t .
```

The tests cover protocol encoding and decoding, lap counting, track mapping and lap validity (replaying real recordings, including a real U-turn shuttle over the line), and the full server with simulated cars driven over WebSockets: claiming cars, lap events, lane changes, the deadman stop, reconnecting, mapping laps and races.

```
opendrive/
  protocol.py   Overdrive BLE messages: encode commands, decode notifications (pure)
  cars.py       Car state + driving API; BleCar = real car over bleak
  sim.py        SimCar: speaks the same bytes, drives the real test oval
  track.py      Track map: learn the layout, follow cars on it, check laps
  race.py       Lap timing
  racing.py     Race mode: grid, countdown, race, results
  battle.py     Weapons, health, energy, mines and power zones
  bots.py       Computer drivers that fill the grid
  driving.py    Speed assists: a smooth plan for curves, and slower cars
  records.py    Driver profiles, best laps, handicaps
  hub.py        Cars, players, claims, safety watchdog, state broadcast
  server.py     aiohttp: pages, /ws WebSocket, QR code
  __main__.py   CLI: serve | scan | test-drive | battery-test
web/
  index.html    phone controller      js/controller.js
  dashboard.html laptop dashboard     js/dashboard.js
  js/net.js     auto-reconnecting WebSocket
  css/app.css
```
