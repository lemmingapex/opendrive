"""Command line entry point.

    python -m opendrive                 # run the hub (same as `serve`)
    python -m opendrive serve --sim 3   # run with 3 simulated cars
    python -m opendrive scan            # list nearby cars
    python -m opendrive test-drive      # drive one car gently from the terminal
    python -m opendrive battery-test    # time every car until its low-battery flag
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from . import protocol
from .hub import Settings

DEFAULT_TRACK_FILE = Path.home() / ".opendrive" / "track.json"


async def scan(seconds: float) -> list:
    from bleak import BleakScanner

    print(f"Scanning {seconds:.0f}s for Anki cars (take them off the charger to wake them)...")
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    cars = []
    for address, (device, adv) in found.items():
        if protocol.is_anki_advertisement(adv.service_uuids, adv.manufacturer_data):
            model = protocol.model_from_manufacturer_data(adv.manufacturer_data)
            cars.append((device, model))
            print(f"  {protocol.model_name(model):<14} model={model}  rssi={adv.rssi}  id={address}")
    if not cars:
        print("  No cars found.")
    return cars


async def test_drive(address: str | None, speed: int) -> None:
    from .cars import BleCar

    cars = await scan(5)
    if address:
        cars = [c for c in cars if c[0].address.lower().startswith(address.lower())]
    if not cars:
        return
    device, model = cars[0]

    def on_event(car, msg):
        kind = msg["type"]
        if kind == "position":
            print(f"    piece={msg['piece']:<3} location={msg['location']:<3} offset={msg['offset']:>6}  speed={msg['speed']}")
        elif kind in ("battery", "version", "delocalized", "status"):
            print(f"    {kind}: {msg}")

    car = BleCar(device, model, "#00c8ff", on_event)
    print(f"Connecting to {car.name}...")
    await car.connect()
    try:
        await asyncio.sleep(1)
        print(f"Driving at {speed} mm/s")
        car.set_speed(speed, 1000)
        await asyncio.sleep(4)
        print("Lane change right")
        await car.change_lane(+1)
        await asyncio.sleep(3)
        print("Lane change left")
        await car.change_lane(-1)
        await asyncio.sleep(3)
        print("Stopping")
        car.set_speed(0, 2000)
        await asyncio.sleep(1.5)
    finally:
        await car.disconnect()
        print("Disconnected")


def main() -> None:
    parser = argparse.ArgumentParser(prog="opendrive", description="Local multiplayer hub for Anki Overdrive cars")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging (shows unknown car messages)")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the hub web server (default)")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--https-port", type=int, default=8443,
                       help="also serve https here, which phones need for tilt steering (0 = off)")
    serve.add_argument("--sim", type=int, default=0, metavar="N", help="use N simulated cars instead of Bluetooth")
    serve.add_argument("--max-speed", type=int, default=Settings.max_speed, help="mm/s at full throttle")
    serve.add_argument("--flip-lanes", action="store_true", help="swap lane left/right if they feel reversed")
    serve.add_argument("--track-file", type=Path, default=None,
                       help=f"where the learned track map is kept (default {DEFAULT_TRACK_FILE}; "
                            "not saved with --sim unless given)")

    scan_p = sub.add_parser("scan", help="list nearby cars")
    scan_p.add_argument("--seconds", type=float, default=6)

    drive = sub.add_parser("test-drive", help="connect to one car and drive it briefly")
    drive.add_argument("--car", help="id prefix of the car to use (from `scan`)")
    drive.add_argument("--speed", type=int, default=400)

    battery = sub.add_parser("battery-test", help="drive all cars gently and time each until its low-battery flag")
    battery.add_argument("--speed", type=int, default=400)
    battery.add_argument("--seconds", type=float, default=120, help="maximum test length")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("bleak").setLevel(logging.WARNING)

    if args.command == "scan":
        asyncio.run(scan(args.seconds))
    elif args.command == "test-drive":
        asyncio.run(test_drive(args.car, args.speed))
    elif args.command == "battery-test":
        from .battery_test import run as battery_test

        asyncio.run(battery_test(args.speed, args.seconds))
    else:
        from .server import run

        sim = getattr(args, "sim", 0)
        track_file = getattr(args, "track_file", None) or (None if sim else DEFAULT_TRACK_FILE)
        settings = Settings(
            sim_cars=sim,
            track_file=track_file,
            records_file=track_file.with_name("records.json") if track_file else None,
            max_speed=getattr(args, "max_speed", Settings.max_speed),
            flip_lanes=getattr(args, "flip_lanes", False),
        )
        run(settings, getattr(args, "host", "0.0.0.0"), getattr(args, "port", 8080), getattr(args, "https_port", 8443))


if __name__ == "__main__":
    main()
