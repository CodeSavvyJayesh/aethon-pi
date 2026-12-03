"""
CAMERA — Pi camera ke liye Gemini tool layer.

Do kaam karta hai:

  1. `look` tool — tum poochho "saamne kya hai?", model camera chalata hai.
  2. idle look  — kamre me koi hai par der se baat nahi hui, to Aethon khud
                  ek baar dekhta hai aur ek chhoti si baat karta hai.

Image Gemini ko function response me nahi jaati (wahan sirf text ja sakta
hai). Capture ke baad JPEG `pending` me rakh dete hai; aethon_pi.py use
send_realtime_input(video=...) se bhejta hai. Isliye capture aur bhejna
alag-alag hai.

Camera na ho, ya rpicam-jpeg install na ho, to available() False deta hai
aur baaki sab waise ka waisa chalta hai — music/phone jaisa hi pattern.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("aethon.camera")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_f(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_i(name: str, default: int) -> int:
    return int(_env_f(name, default))


# ASPECT RATIO SABSE ZAROORI HAI. IMX219 ke modes:
#   3280x2464  4:3  poora FOV, bina binning  - dheema, andhere me shor
#   1640x1232  4:3  poora FOV, 2x2 binned    - TEZ + andhere me behtar  <-- ye
#   1920x1080 16:9  CROPPED                  - FOV aadha, kinare kat jaate hai
#    640x480   4:3  cropped
# 16:9 maangne par libcamera cropped mode chunta hai aur camera sirf beech ki
# patti dekhti hai. Isliye 4:3 hi rakhna hai.
#
# Gemini image ko tiles me todta hai; 1640px se upar jaane se pehchan behtar
# nahi hoti, bas upload aur kharcha badhta hai. Isliye "sabse zyada pixel"
# nahi - "sabse zyada kaam ka" mode.
WIDTH = _env_i("CAMERA_WIDTH", 1640)
HEIGHT = _env_i("CAMERA_HEIGHT", 1232)
QUALITY = _env_i("CAMERA_QUALITY", 88)
# AE/AWB ko jamne ka waqt. Kam karoge to andhere me kaali ya dhundhli photo.
WARMUP_MS = _env_i("CAMERA_WARMUP_MS", 1200)
TIMEOUT = _env_f("CAMERA_TIMEOUT", 12.0)
# Aakhri tasveer disk par rakho - tab pata chalta hai ki camera ne SACH MUCH
# kya dekha, model ne kya bola uske bajaye. Debugging me ye sab kuch hai.
KEEP_LAST = _env("CAMERA_KEEP_LAST", "1") == "1"
LAST_PATH = Path(_env("CAMERA_LAST_PATH") or (Path.home() / "aethon-last-look.jpg"))

# ── idle look ─────────────────────────────────────────────────────────────
# Itni der tak na koi "Hey Jarvis" bola, na koi andar aaya - aur kamre me koi
# maujood hai - to Aethon khud ek baar dekhta hai aur baat shuru karta hai.
#
# SAAVDHAAN: ye seedha paisa hai. 120s par, agar tum kamre me ho, to ghante me
# ~30 images aur din bhar me sainkdon. 600-900 zyada samajhdari hai. Jo bhi
# rakho, raat ke liye IDLE_LOOK_QUIET zaroor chalu rehne do.
IDLE_LOOK = _env("IDLE_LOOK", "0") == "1"
IDLE_AFTER = _env_f("IDLE_LOOK_AFTER", 120.0)
IDLE_QUIET = _env("IDLE_LOOK_QUIET", "22-8")          # raat ko bilkul chup


CAMERA_TOOLS = [
    {
        "name": "look",
        "description": (
            "Look through the speaker's camera at the room in front of it. "
            "Use when the user asks what you can see, what is in front of you, "
            "to read something they are holding up, how they look, how many "
            "people are in the room, or anything that needs eyes. "
            "Hindi/Hinglish: 'saamne kya hai', 'dekho', 'ye kya hai', "
            "'main kaisa lag raha hoon', 'kitne log hain'. "
            "A FRESH picture is taken each time and reaches you before this "
            "call returns. Always describe the NEWEST picture only — never an "
            "earlier one, and never guess."
        ),
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]


def _quiet_now(spec: str, when: datetime | None = None) -> bool:
    """'22-8' = raat 10 se subah 8 tak chup. Galat spec = kabhi chup nahi."""
    try:
        a, b = (int(p) for p in spec.split("-", 1))
    except (ValueError, AttributeError):
        return False
    h = (when or datetime.now()).hour
    return (h >= a or h < b) if a > b else (a <= h < b)


class CameraError(RuntimeError):
    pass


class CameraTools:
    """Capture rakhta hai; bhejta aethon_pi.py hai."""

    def __init__(self) -> None:
        self.pending: bytes | None = None     # bheja jaane wala JPEG
        self.awaiting = False                 # "ek second" turn gaya, asli
                                              # jawab tasveer wale turn me aayega
        self._last_look = 0.0
        self._fails = 0

    # ── availability ──────────────────────────────────────────────────────
    @staticmethod
    def available() -> bool:
        """rpicam-jpeg hai aur koi camera detect hui?"""
        if not shutil.which("rpicam-jpeg"):
            log.debug("rpicam-jpeg nahi mila")
            return False
        try:
            out = subprocess.run(
                ["rpicam-hello", "--list-cameras"],
                capture_output=True, text=True, timeout=8,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.debug("list-cameras fail: %s", e)
            return False
        # "No cameras available" ya khaali list = camera nahi
        return "Available cameras" in (out.stdout or "")

    # ── capture ───────────────────────────────────────────────────────────
    def capture(self) -> bytes:
        """Ek JPEG lo. Fail hone par CameraError."""
        with tempfile.TemporaryDirectory(prefix="aethon-cam-") as d:
            path = Path(d) / "look.jpg"
            cmd = [
                "rpicam-jpeg",
                "-o", str(path),
                "-t", str(WARMUP_MS),
                "--width", str(WIDTH),
                "--height", str(HEIGHT),   # 4:3 - poora FOV, cropped mode nahi
                "-q", str(QUALITY),
                "-n",                      # koi preview window nahi
                # Haath me pakdi cheez hil rahi hoti hai. "sport" chhota shutter
                # chunta hai (gain badhakar), isliye blur ki jagah thoda grain
                # aata hai - pehchan ke liye grain blur se kahin behtar hai.
                "--exposure", "sport",
                "--denoise", "cdn_fast",   # hq dheema hai, off par shor
                "--metering", "centre",    # saamne pakdi cheez par exposure
                "--awb", "auto",
            ]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                raise CameraError("camera ne jawab nahi diya") from None
            except OSError as e:
                raise CameraError(f"camera chal nahi payi: {e}") from e

            if r.returncode != 0 or not path.exists():
                tail = (r.stderr or "").strip().splitlines()
                raise CameraError(tail[-1] if tail else "capture fail")

            data = path.read_bytes()

        if not data:
            raise CameraError("khaali image aayi")
        if KEEP_LAST:
            try:
                LAST_PATH.write_bytes(data)
            except OSError as e:          # disk full / permission - rukna nahi
                log.debug("last-look save fail: %s", e)
        log.info("camera: %d KB, %dx%d", len(data) // 1024, WIDTH, HEIGHT)
        return data

    # ── idle look ─────────────────────────────────────────────────────────
    @staticmethod
    def idle_enabled() -> bool:
        return IDLE_LOOK

    @staticmethod
    def idle_after() -> float:
        return IDLE_AFTER

    @staticmethod
    def idle_blocked_by_night() -> bool:
        return _quiet_now(IDLE_QUIET)

    def idle_look(self) -> bytes | None:
        """Idle look ke liye capture. Fail chup-chaap nigal jaata hai."""
        try:
            data = self.capture()
        except CameraError as e:
            log.info("idle look chhoda: %s", e)
            return None
        self._last_look = time.monotonic()
        return data

    # Idle look ke saath ye text jaata hai. "kuch mat bolo" wali ijazat sabse
    # zaroori line hai - uske bina model har baar kuch na kuch bolega, aur
    # wahi cheez device ko do hafte me unplug karwati hai.
    IDLE_PROMPT = (
        "This image is the camera's view at this exact moment. Nobody asked you "
        "to look - you looked on your own because the room has been quiet. "
        "Say ONE short line about what you can ACTUALLY SEE in this image "
        "(start with whatever is largest and closest), and then ONE short, "
        "natural line to start a conversation about it. Two spoken sentences, "
        "no more. "
        "Only what is really in the image - never guess, never invent. "
        "Ignore everything said earlier in this conversation. "
        "If the image is dark, empty, or there is nothing worth saying, say "
        "NOTHING AT ALL - stay completely silent. "
        "Never ask a generic question like 'how is your day'. "
        "Never mention the camera, the picture, or that you looked."
    )

    # ── tool dispatch ─────────────────────────────────────────────────────
    def run(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != "look":
            return {"status": "failed", "instruction": f"Unknown camera tool {name}."}
        try:
            self.pending = self.capture()
        except CameraError as e:
            self.pending = None
            self._fails += 1
            log.warning("look fail (%d): %s", self._fails, e)
            return {
                "status": "failed",
                "instruction": "The camera did not work just now. Say so in one "
                               "short line. Do not describe anything.",
            }
        self._fails = 0
        self._last_look = time.monotonic()
        return {
            "status": "ok",
            "instruction": "The picture arrives in the VERY NEXT message. Right "
                           "now say at most two words, like 'ek second' - and "
                           "nothing else. Do NOT describe anything yet; you "
                           "have not seen the picture.",
        }

    # Tasveer ke saath jaane wala text. Isme "sirf yahi tasveer" bar-bar kehna
    # zaroori hai - warna model pichli tasveer ya baat-cheet se bol deta hai.
    DESCRIBE_PROMPT = (
        "This image is the camera's view at this exact moment. "
        "Describe ONLY what is in THIS image. Ignore everything said earlier "
        "in this conversation and every earlier image - the scene has changed. "
        "Start with whatever is largest and closest to the camera. "
        "Two short spoken sentences. Only what you can actually see - never "
        "guess, never add things that are not there, and never mention the "
        "camera or the picture."
    )
