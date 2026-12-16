# OpenDrive

Local multiplayer racing for **Anki Overdrive** cars, years after the official app went dark.

A laptop (later a Raspberry Pi) acts as the hub. It talks to the cars over Bluetooth and serves a web page over Wi-Fi. Friends open that page in the phone browser they already have, pick a car, and drive. The laptop screen is the shared race dashboard: standings, lap times, lane positions, a race feed, and a QR code so people can join.

```
 phones (Safari / Chrome)          laptop / Pi hub                    cars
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

1. Open the dashboard on the laptop: **http://localhost:8080/dashboard**. Cars are found and connected automatically; press **Scan for cars** to pick up any that woke later. Each car's engine light changes to its color in the UI.
2. On the phone, scan the QR code, type your name, and tap a car. The car pulses its light so you can spot it.
3. Drive:
   - **Throttle** (right): drag up and down. It stays where you leave it, like the original app.
   - **◀ ▶**: change lanes.
   - **U-TURN** and **STOP**.

To stop every car at once, press **STOP ALL** on the dashboard (or press Esc), or press Ctrl-C in the terminal.

Options: `--max-speed 1200` (mm/s at full throttle, default 1000), `--flip-lanes`, `--port`, `-v` (debug logging, including any car messages the decoder doesn't recognize).

### 7. Race!

With everyone holding a car, pick the number of laps on the dashboard and press **Start race**:

1. **Lining up**: the hub drives every car to the start line, each in its own lane. Hands off: throttles are locked.
2. **Countdown**: the cars' engine lights blink **red, red, red**, then turn **green**. Phones and the dashboard count down with them. Touch the throttle before green and you get a **2-second jump-start penalty**.
3. **Race**: positions, laps and the race clock update live. When you finish, keep driving: it's a victory lap.
4. **Results**: podium, total times, best laps, the race's fastest lap ⚡ and everyone's reaction time. Press **Race again** or **Free drive**.

**Abort race** or **STOP ALL** stops every car immediately.

---

## Safety behavior

These are physical toys, so the hub stops cars on its own when control is lost:

- A phone sends its throttle at least every 250 ms. If the hub hears nothing for **1 second** (screen locked, app switched, Wi-Fi dropped), it stops that car and resets the phone's slider to zero.
- When a phone reconnects, its throttle starts at zero, so a car never takes off unexpectedly.
- A dropped phone keeps its car reserved for 30 s, so a quick reload doesn't lose the seat.
- Ctrl-C stops and disconnects every car cleanly.

## What to verify on real cars

The Bluetooth protocol comes from Anki's open-source drive-sdk plus community reverse-engineering. Real captures from a Groundshock are saved in [tests/fixtures/](tests/fixtures/) and replayed by the tests.

| Assumption | Status |
|---|---|
| Model id is byte 1 of the manufacturer data | ✅ Confirmed (Groundshock = 8) |
| Road piece **34** is the finish line (followed by 33) | ✅ Confirmed: laps count on a real oval |
| Write-without-response supported (low latency) | ✅ Confirmed |
| Lane changes move the car, and the car reports its new offset | ✅ Confirmed |
| Car reports low battery / on charger (message 0x3F) | ✅ Decoded and shown in the UI |
| Location ids encode the physical lane (16 fine lanes, 4 per painted lane) | ✅ Confirmed. Cars are auto-calibrated from it, so they land in the four painted lanes wherever they start |
| Negative offset is "left" | ✅ Confirmed: ◀ moves the car to its own left (`--flip-lanes` exists if a car ever disagrees) |
| U-turn (0x32) | ✅ Confirmed. Position flag 0x40 is set while driving backwards |
| Engine color via lights pattern (0x33) | ✅ Confirmed: the race countdown blinks red, red, red, then green on a real car |

**Batteries:** these cells are years old. A car can report "fully charged" and still sag into low battery within a minute of driving, then shut off. The dashboard and phone show **LOW BATTERY** when the car itself raises that flag, and the hub reconnects automatically once the car is charged and woken.

To check battery health, put the cars on the track and run:

```bash
python -m opendrive battery-test
```

Every car drives gently in its own lane, and each one stops as soon as it raises its low-battery flag. The report gives the time each car lasted and a verdict. A healthy car runs the full 2 minutes without the flag. Worn cells usually flag within seconds. Don't trust the charger's green light or the voltage read on the charger: worn cells report "fully charged" there too.

## Troubleshooting

- **Phone can't open the page**: the phone and laptop must be on the same Wi-Fi network. Guest and corporate networks often block device-to-device traffic. On macOS, accept the "allow incoming connections" prompt for Python, or check **System Settings → Network → Firewall**. As a last resort, a phone hotspot with the laptop joined to it works.
- **`scan` finds nothing**: wake the cars (step 3), check that no other app is connected to them, and charge them.
- **Car connects but won't move**: it must be on the track and able to read it. Lift it, set it back down, and try a higher throttle. Very low speeds can stall on curves.
- **"OFF TRACK"**: the car lost the track, usually by flying out of a curve at high speed. Put it back on.

## Development

```bash
python -m unittest discover -s tests -t .
```

The tests cover protocol encoding and decoding, lap counting, and the full server with simulated cars driven over WebSockets: claiming cars, lap events, lane changes, the deadman stop, and reconnecting.

```
opendrive/
  protocol.py   Overdrive BLE messages: encode commands, decode notifications (pure)
  cars.py       Car state + driving API; BleCar = real car over bleak
  sim.py        SimCar: speaks the same bytes, drives a virtual oval
  race.py       Lap counting
  hub.py        Cars, players, claims, safety watchdog, state broadcast
  server.py     aiohttp: pages, /ws WebSocket, QR code
  __main__.py   CLI: serve | scan | test-drive
web/
  index.html    phone controller      js/controller.js
  dashboard.html laptop dashboard     js/dashboard.js
  js/net.js     auto-reconnecting WebSocket
  css/app.css
```
