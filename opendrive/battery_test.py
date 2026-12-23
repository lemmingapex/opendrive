"""Battery health test: drive every car gently and time it until its low-battery flag.

Old Overdrive cells still report "fully charged" on the charger but sag under
load, so the only honest test is driving. Each car stops as soon as it raises
its own low-battery flag (running worn cells flat damages them further).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from . import protocol
from .cars import BleCar, assign_lanes, pick_color

POLL_SECONDS = 3.0
HEALTHY_SECONDS = 120  # a healthy car is rated for ~12 minutes; 2 minutes is a low bar


@dataclass
class Result:
    car: BleCar
    start_mv: int | None = None
    readings: list[tuple[float, int]] = field(default_factory=list)
    low_at: float | None = None
    dropped_at: float | None = None

    @property
    def done(self) -> bool:
        return self.low_at is not None or self.dropped_at is not None

    def verdict(self, duration: float) -> str:
        if self.dropped_at is not None and self.low_at is None:
            return "REPLACE: shut off without warning"
        if self.low_at is None:
            return "OK for this test" if duration >= HEALTHY_SECONDS else "OK so far (short test)"
        if self.low_at < 30:
            return "REPLACE: low within 30 s"
        if self.low_at < HEALTHY_SECONDS:
            return "WEAK: low within 2 min"
        return "OK"


async def run(speed: int = 400, max_seconds: float = HEALTHY_SECONDS, scan_seconds: float = 8) -> None:
    from bleak import BleakScanner

    print(f"Scanning {scan_seconds:.0f}s for cars...")
    found = await BleakScanner.discover(timeout=scan_seconds, return_adv=True)
    devices = [(d, a) for d, a in found.values() if protocol.is_anki_advertisement(a.service_uuids, a.manufacturer_data)]
    if not devices:
        print("No cars found. Wake them (charger on, then off) and put them on the track.")
        return

    results: dict[str, Result] = {}
    drive_start: float | None = None  # all reported times count from here

    def elapsed() -> float:
        return 0.0 if drive_start is None else time.monotonic() - drive_start

    def on_event(car: BleCar, msg: dict) -> None:
        r = results.get(car.id)
        if r is None:
            return
        kind = msg["type"]
        if kind == "battery":
            if r.start_mv is None:
                r.start_mv = msg["mv"]
            r.readings.append((elapsed(), msg["mv"]))
        elif kind == "vehicle_status" and msg["low_battery"] and r.low_at is None and r.readings:
            r.low_at = elapsed()
            car.set_speed(0, 2000)
            print(f"[{elapsed():5.1f}s] {car.name}: LOW BATTERY flag, stopping it ({car.battery_mv} mV)")
        elif kind == "status" and msg["status"] == "disconnected" and car.want_connected and r.dropped_at is None:
            r.dropped_at = elapsed()
            print(f"[{elapsed():5.1f}s] {car.name}: connection lost (shut off?)")

    cars = []
    for i, (device, adv) in enumerate(devices):
        model = protocol.model_from_manufacturer_data(adv.manufacturer_data)
        car = BleCar(device, model, pick_color(model, {c.color for c in cars}), on_event)
        if any(c.name == car.name for c in cars):
            car.name = f"{car.name} #{i + 1}"
        results[car.id] = Result(car)
        try:
            await car.connect()
            cars.append(car)
            print(f"Connected {car.name}")
        except Exception as e:
            print(f"Could not connect {car.name}: {e}")
            del results[car.id]

    try:
        await asyncio.sleep(1.5)  # initial battery readings, at rest
        print(f"Driving {len(cars)} car(s) at {speed} mm/s for up to {max_seconds:.0f}s. Ctrl-C stops everything.")
        drive_start = time.monotonic()
        for car in cars:
            if not results[car.id].done:  # already low at rest: don't drive it
                car.set_speed(speed, 800)
        last_poll = -POLL_SECONDS
        lanes_sent = False
        while elapsed() < max_seconds and not all(r.done for r in results.values()):
            driving = [r.car for r in results.values() if r.car.connected and not r.done]
            if not lanes_sent and (all(c.calibrated for c in driving) or elapsed() > 3):
                lanes_sent = True
                for car_id, lane in assign_lanes(driving).items():
                    await results[car_id].car.go_to_lane(lane)
            if elapsed() - last_poll >= POLL_SECONDS:
                last_poll = elapsed()
                for car in cars:
                    if car.connected:
                        await car.send(protocol.battery_request())
            await asyncio.sleep(0.2)
        duration = elapsed()
    finally:
        for car in cars:
            if car.connected:
                car.set_speed(0, 2000)
        await asyncio.sleep(1.5)
        for car in cars:
            await car.disconnect()

    print(f"\nBattery test: {speed} mm/s, {duration:.0f}s")
    print(f"{'Car':<14}{'at rest':>10}{'lowest':>10}{'low flag':>10}  verdict")
    for r in results.values():
        low_mv = min((mv for _, mv in r.readings), default=None)
        low_flag = f"{r.low_at:.0f}s" if r.low_at is not None else "never"
        print(f"{r.car.name:<14}{_mv(r.start_mv):>10}{_mv(low_mv):>10}{low_flag:>10}  {r.verdict(duration)}")


def _mv(mv: int | None) -> str:
    return f"{mv} mV" if mv is not None else "–"
