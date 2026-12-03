"""
PRESENCE — HLK-LD2450 24 GHz radar se "koi aaya / koi gaya".

Sensor har 100 ms pe ek 30-byte frame bhejta rehta hai, chahe kamre me koi ho
ya na ho. Isliye frames ginna bekaar hai — unke andar kya likha hai, wo dekhna
padta hai.

Frame (30 bytes):
    AA FF 03 00 | target1 (8) | target2 (8) | target3 (8) | 55 CC

Har target 8 bytes:
    x (2)  y (2)  speed (2)  resolution (2)      -- sab little-endian

SAAVDHAAN: ye two's complement NAHI hai. 16-bit word ka sabse upar wala bit
SIGN hai (1 = positive). Galti ki to har position ulti aayegi. Ye asli sensor
ke data se verify kiya gaya hai, datasheet se guess nahi.

Khaali target = x aur y dono 0.

Speed ko presence ke liye use NAHI karte — usme kabhi-kabhi bakwaas spikes
aate hai (-112 cm/s jab haath halka hil raha tha). Aane-jaane ka faisla sirf
position se hota hai, jo saaf rehti hai.
"""

from __future__ import annotations

import math
import os
import time
from typing import Iterator, NamedTuple

try:
    import serial
except ImportError:                                      # pragma: no cover
    serial = None

HEAD = b"\xaa\xff\x03\x00"
TAIL = b"\x55\xcc"
FRAME = 30

PORT = os.environ.get("RADAR_PORT", "/dev/ttyUSB0")
BAUD = int(os.environ.get("RADAR_BAUD", "256000"))

# Itni door tak hi dhyaan dena. Iske baad wale targets ignore — pankha,
# parde, bagal wala kamra. 24 GHz patli deewar ke aar-paar dekh leta hai.
MAX_CM = float(os.environ.get("RADAR_MAX_CM", "400"))

# Kitne lagataar frames chahiye faisla lene ke liye. 10 Hz pe:
CONFIRM = int(os.environ.get("RADAR_CONFIRM", "3"))      # 0.3 s — aaya
CLEAR = int(os.environ.get("RADAR_CLEAR", "25"))         # 2.5 s — chala gaya

# Ek baar greet karne ke baad itni der dobara nahi.
COOLDOWN = float(os.environ.get("RADAR_COOLDOWN", "180"))

# Shuru ke itne frames chup. Service restart hone pe agar banda pehle se
# saamne baitha hai, to wo "aaya" nahi hai - wo pehle se yahin tha.
# Iske bina har restart pe greeting bajegi (aur systemd crash pe bhi restart
# karta hai). 3 s = 30 frames.
SETTLE = int(os.environ.get("RADAR_SETTLE", "30"))


class Target(NamedTuple):
    x: int        # mm, left/right
    y: int        # mm, sensor se aage
    speed: int    # cm/s (shor ho sakta hai)
    cm: float     # seedhi doori


def _val(lo: int, hi: int) -> int:
    """Top bit = sign (1 = positive). Two's complement nahi."""
    v = lo | (hi << 8)
    return (v & 0x7FFF) if (v & 0x8000) else -v


def _enc(v: int) -> bytes:
    """_val ka ulta — sirf tests ke liye."""
    w = (0x8000 | v) if v >= 0 else -v
    return bytes((w & 0xFF, (w >> 8) & 0xFF))


def targets(frame: bytes) -> list[Target]:
    """Frame me jitne asli target hai."""
    out = []
    for i in range(3):
        b = frame[4 + i * 8: 12 + i * 8]
        x, y = _val(b[0], b[1]), _val(b[2], b[3])
        if x == 0 and y == 0:
            continue
        out.append(Target(x, y, _val(b[4], b[5]), math.hypot(x, y) / 10.0))
    return out


def split_frames(buf: bytearray) -> list[bytes]:
    """Buffer se poore frames nikaalo; adhoora hissa buf me chhod do."""
    found = []
    while True:
        i = buf.find(HEAD)
        if i < 0:
            del buf[:max(0, len(buf) - 3)]      # kachra hatao, HEAD ka tukda rakho
            return found
        if len(buf) < i + FRAME:
            del buf[:i]                          # adhoora frame — aage ka intezaar
            return found
        f = bytes(buf[i:i + FRAME])
        del buf[:i + FRAME]
        if f[-2:] == TAIL:
            found.append(f)
        # TAIL galat = beech me shor tha; frame chhod do aur aage dekho


class Watcher:
    """
    Frames andar, do hi baatein bahar: "arrived" aur "left".

    Hysteresis isliye hai ki radar ek-do frame ke liye target kho deta hai
    aur wapas pa leta hai. Bina iske Aethon ek hi insaan ko baar baar
    namaste bolta rahega.
    """

    def __init__(self, max_cm=MAX_CM, confirm=CONFIRM, clear=CLEAR,
                 cooldown=COOLDOWN, settle=SETTLE, now=time.monotonic):
        self.max_cm = max_cm
        self.confirm = confirm
        self.clear = clear
        self.cooldown = cooldown
        self._settle = settle
        self._now = now
        self.present = False
        self._hits = 0
        self._misses = 0
        self._last_greet = -1e9
        self.last: list[Target] = []

    def feed(self, frame: bytes) -> str | None:
        """Ek frame do; 'arrived', 'left', ya None milega."""
        settling = self._settle > 0
        if settling:
            self._settle -= 1
        near = [t for t in targets(frame) if t.cm <= self.max_cm]
        self.last = near

        if near:
            self._hits += 1
            self._misses = 0
        else:
            self._misses += 1
            self._hits = 0

        if not self.present and self._hits >= self.confirm:
            self.present = True
            t = self._now()
            if settling:
                return None                  # boot pe pehle se maujood tha
            if t - self._last_greet >= self.cooldown:
                self._last_greet = t
                return "arrived"
            return None                      # hai to sahi, par abhi abhi greet kiya tha

        if self.present and self._misses >= self.clear:
            self.present = False
            return None if settling else "left"

        return None


def frames(port=PORT, baud=BAUD) -> Iterator[bytes]:
    """Sensor se frames, hamesha ke liye."""
    if serial is None:
        raise RuntimeError("pyserial nahi hai — pip install pyserial")
    sp = serial.Serial(port, baud, timeout=1)
    buf = bytearray()
    try:
        while True:
            chunk = sp.read(64)
            if chunk:
                buf += chunk
                for f in split_frames(buf):
                    yield f
    finally:
        sp.close()


def _watch() -> int:
    """python3 presence.py --watch  — aankhon se dekhne ke liye"""
    w = Watcher()
    print(f"port {PORT} @ {BAUD}, zone {w.max_cm:.0f}cm — Ctrl+C se band\n")
    last_line = 0.0
    try:
        for f in frames():
            ev = w.feed(f)
            if ev:
                stamp = time.strftime("%H:%M:%S")
                who = w.last[0] if w.last else None
                extra = f"  ({who.cm:.0f}cm)" if who else ""
                print(f"\n*** {stamp}  {ev.upper()}{extra}\n")
            now = time.monotonic()
            if now - last_line > 0.25:                 # aankh ke liye 4 Hz kaafi
                last_line = now
                if w.last:
                    t = w.last[0]
                    bar = "#" * min(40, int(t.cm / 10))
                    print(f"\r{len(w.last)} target  {t.cm:5.0f}cm  {bar:<40}", end="")
                else:
                    print(f"\r{'-- khaali --':<60}", end="")
    except KeyboardInterrupt:
        print("\nband.")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_watch())
