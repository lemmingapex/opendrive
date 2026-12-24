"""Anki Overdrive Bluetooth LE protocol: encode commands, decode car messages.

Every message on the wire is:

    [size][msg_id][payload ...]

where ``size`` counts msg_id + payload (i.e. total length - 1) and multi-byte
values are little-endian. The hub writes commands to WRITE_CHAR_UUID and
receives car messages as notifications on READ_CHAR_UUID.

Sources: Anki's open-source drive-sdk (include/ankidrive/protocol.h) plus
community reverse-engineering of Overdrive-era firmware. Anything marked
"unverified" is a best guess that should be confirmed against real cars.

This module is pure (no I/O) so it can be unit-tested and reused by the
simulator.
"""

from __future__ import annotations

import struct
from enum import IntEnum

SERVICE_UUID = "be15beef-6186-407e-8381-0bd89c4d8df4"
READ_CHAR_UUID = "be15bee0-6186-407e-8381-0bd89c4d8df4"  # notify: car -> hub
WRITE_CHAR_UUID = "be15bee1-6186-407e-8381-0bd89c4d8df4"  # write:  hub -> car

# Anki's manufacturer-data marker. Depending on byte order handling in the
# BLE stack, it shows up as either key.
ANKI_MFG_KEYS = (0xBEEF, 0xEFBE)


class Msg(IntEnum):
    # hub -> car
    DISCONNECT = 0x0D
    PING_REQUEST = 0x16
    VERSION_REQUEST = 0x18
    BATTERY_LEVEL_REQUEST = 0x1A
    SET_LIGHTS = 0x1D
    SET_SPEED = 0x24
    CHANGE_LANE = 0x25
    CANCEL_LANE_CHANGE = 0x26
    SET_OFFSET_FROM_ROAD_CENTER = 0x2C
    TURN = 0x32
    LIGHTS_PATTERN = 0x33
    STOP_ON_TRANSITION = 0x4A  # the car brakes itself at the next joint between pieces
    SDK_MODE = 0x90
    # car -> hub
    PING_RESPONSE = 0x17
    VERSION_RESPONSE = 0x19
    BATTERY_LEVEL_RESPONSE = 0x1B
    POSITION_UPDATE = 0x27
    TRANSITION_UPDATE = 0x29
    INTERSECTION_UPDATE = 0x2A
    DELOCALIZED = 0x2B
    OFFSET_FROM_ROAD_CENTER_UPDATE = 0x2D
    # Overdrive-era messages, not in the drive-sdk. Names inferred from a
    # real capture (tests/fixtures/groundshock_probe.txt).
    SPEED_ACK = 0x36  # echoes speed:u16, accel:u16 after SET_SPEED
    STATUS = 0x3F  # on_track, on_charger, low_battery, full_battery (u8 each)
    LANE_CHANGE_RESULT = 0x41  # offset:f32 twice, then speed etc.
    # Jolt sensor: contact with another car, but also the car's own lane
    # changes and hard stops. Two cars reporting it together have touched.
    JOLT = 0x4D


# Lights (drive-sdk LIGHT_* channels and EFFECT_* values).
class Light(IntEnum):
    RED = 0
    TAIL = 1
    BLUE = 2
    GREEN = 3
    FRONT_LEFT = 4
    FRONT_RIGHT = 5


class Effect(IntEnum):
    STEADY = 0
    FADE = 1
    THROB = 2
    FLASH = 3
    RANDOM = 4


MAX_LIGHT_INTENSITY = 14

# TURN message types/triggers.
TURN_UTURN = 3
TURN_TRIGGER_IMMEDIATE = 0

# Road piece IDs reported in POSITION_UPDATE (Overdrive starter kits).
# Curves and straights come in several IDs; only start/finish matter for laps.
# The painted start/finish line is the joint between them: a car driving
# forwards rolls over 34, crosses the line, then rolls over 33.
PIECE_START = 33  # just after the line
PIECE_FINISH = 34  # the run-up to the line
PIECE_CURVES = {17, 18, 20, 23, 24, 27}
PIECE_STRAIGHTS = {36, 39, 40, 48, 51}
PIECE_INTERSECTION = 10

# Curves whose location ids are decoded (see fine_lane_from_location).
CURVES_WITH_KNOWN_LOCATIONS = {17, 18, 20, 23}

# The track prints 16 "fine lanes" 9 mm apart; each painted lane spans 4.
FINE_LANES = 16
FINE_LANE_MM = 9.0


def fine_lane_from_location(piece: int, location: int, reading_backwards: bool = False) -> int | None:
    """Fine lane (0 = far left ... 15 = far right, as the car sees it) from a position report.

    The location id encodes where the car is across the piece, in the
    piece's own orientation. Derived from real captures: straights have 3
    code rows per fine lane, the finish piece 2, the start piece 1. Curves
    have 2 rows for lanes 0-9 and 3 for the longer outer lanes 10-15.

    A car reading a piece backwards (flag 0x40: the piece is laid against
    the direction of travel, or the car is driving backwards) sees the
    lanes mirrored, so the lane is flipped into the car's own left/right.
    """
    if piece in PIECE_STRAIGHTS:
        lane = location // 3
    elif piece == PIECE_FINISH:
        lane = location // 2
    elif piece == PIECE_START:
        lane = location
    elif piece in CURVES_WITH_KNOWN_LOCATIONS:
        lane = location // 2 if location < 20 else 10 + (location - 20) // 3
    else:
        return None
    if not 0 <= lane < FINE_LANES:
        return None
    return FINE_LANES - 1 - lane if reading_backwards else lane


def encode_location(piece: int, lane: int, fraction: float) -> int:
    """Location id for a fine lane (piece orientation) and how far along the piece (0..1).

    The inverse of fine_lane_from_location, for the simulator.
    """
    def rows(n: int, base: int) -> int:
        return base + min(n - 1, int(fraction * n))

    if piece == PIECE_START:
        return lane
    if piece == PIECE_FINISH:
        return rows(2, lane * 2)
    if piece in PIECE_CURVES:
        return rows(2, lane * 2) if lane < 10 else rows(3, 20 + (lane - 10) * 3)
    return rows(3, lane * 3)


def fine_lane_offset(lane: int) -> float:
    """Offset from road center (mm) of a fine lane's center."""
    return (lane - (FINE_LANES - 1) / 2) * FINE_LANE_MM

# Car model IDs from the advertisement. 1-4 are in Anki's drive-sdk, 8-20 in
# github.com/Leicas/overdrive-arena; 5-7 are unconfirmed. 8, 9, 11 and 12 are
# checked on real cars. Unknown IDs fall back to "Car N".
MODEL_NAMES = {
    1: "Kourai",
    2: "Boson",
    3: "Rho",
    4: "Katal",
    5: "Hadion",
    6: "Spektrix",
    7: "Corax",
    8: "Groundshock",
    9: "Skull",
    10: "Thermo",
    11: "Nuke",
    12: "Guardian",
    14: "Big Bang",
    15: "Free Wheel",
    16: "X52",
    17: "X52 Ice",
    18: "MXT",  # later sold as Mammoth
    19: "Ice Charger",  # later sold as Dynamo
    20: "Nuke Phantom",
}


def model_name(model_id: int | None) -> str:
    if model_id is None:
        return "Car"
    return MODEL_NAMES.get(model_id, f"Car {model_id}")


def model_from_manufacturer_data(mfg: dict[int, bytes]) -> int | None:
    """Pull the model id out of a car's advertisement manufacturer data.

    The raw advertisement is [product_id(2)][reserved][model_id][identifier(4)].
    BLE stacks split off the first two bytes as the "company id" key, so the
    model id is at index 1 of the remaining value.
    """
    for key in ANKI_MFG_KEYS:
        value = mfg.get(key)
        if value and len(value) >= 2:
            return value[1]
    return None


def is_anki_advertisement(service_uuids: list[str], mfg: dict[int, bytes]) -> bool:
    if SERVICE_UUID in (u.lower() for u in service_uuids):
        return True
    return any(k in mfg for k in ANKI_MFG_KEYS)


# --------------------------------------------------------------------------
# Encoding (hub -> car)
# --------------------------------------------------------------------------


def _msg(msg_id: int, payload: bytes = b"") -> bytes:
    return bytes([len(payload) + 1, msg_id]) + payload


def sdk_mode(on: bool = True) -> bytes:
    """Required after connecting: hands control of the car to us.

    Flag 0x01 = OVERRIDE_LOCALIZATION, which lets lane changes work.
    """
    return _msg(Msg.SDK_MODE, bytes([1 if on else 0, 0x01]))


def set_speed(speed_mm_s: int, accel_mm_s2: int = 1500, respect_limit: bool = False) -> bytes:
    return _msg(Msg.SET_SPEED, struct.pack("<hhB", int(speed_mm_s), int(accel_mm_s2), int(respect_limit)))


def set_offset_from_road_center(offset_mm: float) -> bytes:
    """Tell the car where it currently is laterally (calibration)."""
    return _msg(Msg.SET_OFFSET_FROM_ROAD_CENTER, struct.pack("<f", offset_mm))


def change_lane(offset_mm: float, h_speed_mm_s: int = 600, h_accel_mm_s2: int = 6000, tag: int = 0) -> bytes:
    """Drive to an absolute lateral offset (mm from road center)."""
    return _msg(
        Msg.CHANGE_LANE,
        struct.pack("<HHfBB", int(h_speed_mm_s), int(h_accel_mm_s2), float(offset_mm), 0, tag & 0xFF),
    )


def cancel_lane_change() -> bytes:
    return _msg(Msg.CANCEL_LANE_CHANGE)


def u_turn() -> bytes:
    return _msg(Msg.TURN, bytes([TURN_UTURN, TURN_TRIGGER_IMMEDIATE]))


def stop_on_transition() -> bytes:
    """Brake at the next joint between pieces, timed by the car itself (no radio delay)."""
    return _msg(Msg.STOP_ON_TRANSITION)


def ping() -> bytes:
    return _msg(Msg.PING_REQUEST)


def version_request() -> bytes:
    return _msg(Msg.VERSION_REQUEST)


def battery_request() -> bytes:
    return _msg(Msg.BATTERY_LEVEL_REQUEST)


def disconnect() -> bytes:
    return _msg(Msg.DISCONNECT)


def lights_pattern(channels: list[tuple[int, int, int, int, int]]) -> bytes:
    """Up to 3 (channel, effect, start, end, cycles_per_10_sec) entries."""
    if not 1 <= len(channels) <= 3:
        raise ValueError("lights_pattern takes 1-3 channels")
    padded = list(channels) + [(0, 0, 0, 0, 0)] * (3 - len(channels))
    body = bytes([len(channels)])
    for ch, effect, start, end, cycles in padded:
        body += struct.pack("<BBBBB", ch, effect, start, end, cycles)
    return _msg(Msg.LIGHTS_PATTERN, body)


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def engine_color(color: str, effect: Effect = Effect.STEADY, cycles_per_10_sec: int = 0) -> bytes:
    """Set the engine RGB LEDs to a '#rrggbb' color.

    STEADY holds the color; THROB pulses between off and the color.
    """
    channels = []
    for light, value in zip((Light.RED, Light.GREEN, Light.BLUE), _hex_to_rgb(color)):
        level = round(value / 255 * MAX_LIGHT_INTENSITY)
        if effect == Effect.STEADY:
            channels.append((light, effect, level, level, 0))
        else:
            channels.append((light, effect, 0, level, cycles_per_10_sec))
    return lights_pattern(channels)


# --------------------------------------------------------------------------
# Decoding (car -> hub)
# --------------------------------------------------------------------------

# parsing_flags bits in POSITION_UPDATE. 0x40 is set while the car reads the
# piece's codes backwards: the piece is laid against the direction of travel
# (tests/fixtures/big_track/), or the car drives backwards round a track
# whose pieces all face the same way (tests/fixtures/groundshock_lanes_uturn.txt).
# Which of the two it is needs the track map: see track.py.
PARSEFLAG_NUM_BITS = 0x0F
PARSEFLAG_REVERSE_PARSING = 0x40


def decode(data: bytes) -> dict:
    """Decode one notification into a dict with a "type" key.

    Unknown or short messages come back as {"type": "unknown", ...} rather
    than raising, so a firmware surprise never kills the connection.
    """
    if len(data) < 2:
        return {"type": "unknown", "raw": data.hex()}
    msg_id = data[1]
    p = data[2:]
    try:
        if msg_id == Msg.POSITION_UPDATE:
            location_id, piece, offset, speed, flags = struct.unpack_from("<BBfHB", p)
            return {
                "type": "position",
                "location": location_id,
                "piece": piece,
                "offset": round(offset, 1),
                "speed": speed,
                "flags": flags,
            }
        if msg_id == Msg.TRANSITION_UPDATE:
            piece_idx, prev_idx, offset = struct.unpack_from("<BBf", p)
            out = {"type": "transition", "piece_idx": piece_idx, "prev_idx": prev_idx, "offset": round(offset, 1)}
            if len(p) >= 16:
                up, down, left_cm, right_cm = struct.unpack_from("<BBBB", p, 12)
                out.update(uphill=up, downhill=down, left_wheel_cm=left_cm, right_wheel_cm=right_cm)
            return out
        if msg_id == Msg.OFFSET_FROM_ROAD_CENTER_UPDATE:
            (offset,) = struct.unpack_from("<f", p)
            return {"type": "offset", "offset": round(offset, 1)}
        if msg_id == Msg.DELOCALIZED:
            return {"type": "delocalized"}
        if msg_id == Msg.INTERSECTION_UPDATE:
            return {"type": "intersection", "raw": p.hex()}
        if msg_id == Msg.BATTERY_LEVEL_RESPONSE:
            (mv,) = struct.unpack_from("<H", p)
            return {"type": "battery", "mv": mv}
        if msg_id == Msg.VERSION_RESPONSE:
            (version,) = struct.unpack_from("<H", p)
            return {"type": "version", "version": version}
        if msg_id == Msg.PING_RESPONSE:
            return {"type": "pong"}
        if msg_id == Msg.STATUS:
            on_track, on_charger, low, full = struct.unpack_from("<BBBB", p)
            return {
                "type": "vehicle_status",
                "on_track": bool(on_track),
                "on_charger": bool(on_charger),
                "low_battery": bool(low),
                "full_battery": bool(full),
            }
        if msg_id == Msg.LANE_CHANGE_RESULT:
            (offset,) = struct.unpack_from("<f", p)
            return {"type": "lane_result", "offset": round(offset, 1)}
        if msg_id == Msg.SPEED_ACK:
            speed, accel = struct.unpack_from("<HH", p)
            return {"type": "speed_ack", "speed": speed, "accel": accel}
        if msg_id == Msg.JOLT:
            return {"type": "jolt"}
    except struct.error:
        pass
    return {"type": "unknown", "id": msg_id, "raw": p.hex()}


def battery_percent(mv: int | None) -> int | None:
    """Rough LiPo estimate: 3.5 V empty, 4.2 V full."""
    if mv is None:
        return None
    return max(0, min(100, round((mv - 3500) / 7)))


# --------------------------------------------------------------------------
# Car-side encoders, used by the simulator and tests.
# --------------------------------------------------------------------------


def encode_position_update(location: int, piece: int, offset: float, speed: int, flags: int = 0) -> bytes:
    return _msg(Msg.POSITION_UPDATE, struct.pack("<BBfHBBBHH", location, piece, offset, speed, flags, 0, 0, 0, speed))


def encode_transition_update(offset: float, piece_idx: int = 0, prev_idx: int = 0,
                             left_wheel_cm: int = 0, right_wheel_cm: int = 0) -> bytes:
    """Wheel distances (cm) are how far each wheel went on the piece just left."""
    left, right = (max(0, min(255, round(v))) for v in (left_wheel_cm, right_wheel_cm))
    return _msg(Msg.TRANSITION_UPDATE, struct.pack("<BBfBBHbBBBBB", piece_idx, prev_idx, offset, 0, 0, 0, 0, 0, 0, 0, left, right))


def encode_battery_response(mv: int) -> bytes:
    return _msg(Msg.BATTERY_LEVEL_RESPONSE, struct.pack("<H", mv))


def encode_version_response(version: int) -> bytes:
    return _msg(Msg.VERSION_RESPONSE, struct.pack("<H", version))


def encode_delocalized() -> bytes:
    return _msg(Msg.DELOCALIZED)


def encode_status(on_track: bool, on_charger: bool = False, low_battery: bool = False, full_battery: bool = False) -> bytes:
    return _msg(Msg.STATUS, bytes([on_track, on_charger, low_battery, full_battery]))
