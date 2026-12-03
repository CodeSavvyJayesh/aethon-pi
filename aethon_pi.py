#!/usr/bin/env python3
"""
AETHON Pi – voice assistant for Raspberry Pi.

Flow:
  mic (USB) -> wake word ("hey jarvis" for now) -> chime -> live conversation
  with Gemini Live (native audio) -> answer plays on the Bluetooth speaker ->
  follow-up questions work without the wake word -> after a few quiet seconds
  it goes back to sleep.

Config lives in ~/.config/aethon/aethon.env (never inside this folder, never
in git). See aethon.env.example.

Useful flags:
  --list-devices   show audio devices
  --test-speaker   play a chime on the speaker
  --test-mic       record 4 s and play it back
  --test-gemini    ask Gemini by text, hear the answer (no mic)
  --spotify-status show Spotify devices / current song
  --play "song"    test Spotify playback
  --no-wake        skip the wake word, press Enter to talk (debugging)
  DIAG=1           env var: print mic / server stats every 2 s
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import sounddevice as sd

log = logging.getLogger("aethon")

# ── config ────────────────────────────────────────────────────────────────
ENV_FILE = Path(os.environ.get("AETHON_ENV", Path.home() / ".config/aethon/aethon.env"))


def load_env(path: Path) -> None:
    """Tiny .env reader: KEY=VALUE lines, # comments. Real env vars win."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


load_env(ENV_FILE)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_f(name: str, default: float) -> float:
    try:
        return float(env(name, str(default)))
    except ValueError:
        return default


API_KEY = env("GEMINI_API_KEY")
MODELS = [m.strip() for m in env(
    "AETHON_MODELS",
    "gemini-2.5-flash-native-audio-latest,gemini-2.5-flash-native-audio-preview-09-2025,gemini-3.1-flash-live-preview",
).split(",") if m.strip()]
VOICE = env("AETHON_VOICE", "Charon")               # Charon = male (Aethon), Aoede = female (Zyra)
from persona import persona_for  # noqa: E402
NAME = env("AETHON_NAME", "") or persona_for(VOICE)[0]   # Charon -> Aethon, Aoede -> Zyra (same as the app)
OWNER = env("AETHON_OWNER", "Sir")
TZ = env("AETHON_TZ", "Asia/Kolkata")
USE_SEARCH = env("AETHON_SEARCH", "1") == "1"

WAKE_MODEL = env("WAKE_MODEL", "hey_jarvis")        # name of a built-in model OR path to a .onnx
WAKE_THRESHOLD = env_f("WAKE_THRESHOLD", 0.5)
# stricter score needed to interrupt Aethon while it is talking, so its own
# voice coming out of the speaker does not cut the answer short
BARGE_THRESHOLD = env_f("BARGE_THRESHOLD", 0.85)
# When music is playing, the speaker drowns the wake word, so accept a lower
# score while the room is loud. Raise it if the music itself wakes Aethon.
WAKE_THRESHOLD_LOUD = env_f("WAKE_THRESHOLD_LOUD", 0.35)
LOUD_ROOM_RMS = env_f("LOUD_ROOM_RMS", 900.0)
FAST = env("AETHON_FAST", "1") == "1"                # no "thinking" = faster answers
FOLLOWUP_SECS = env_f("FOLLOWUP_SECS", 7.0)          # quiet time before going back to sleep
# Jab Aethon ne confirmation maanga hai (call/message), tab itni der tak
# session khula rakho - chahe FOLLOWUP_SECS kitna bhi chhota ho.
CONFIRM_WAIT_SECS = env_f("CONFIRM_WAIT_SECS", 25.0)
# Ek sawaal, ek jawab. Jawab khatam -> turant chup; dobara baat karne ke liye
# "Hey Jarvis". Pehle ye vyavhar sirf music par tha, ab har kaam par.
# 0 = purana tareeka (FOLLOWUP_SECS tak bina wake word ke sunta rehta hai).
ONE_SHOT = env("ONE_SHOT", "1") == "1"
MAX_SESSION_SECS = env_f("MAX_SESSION_SECS", 600.0)
SILENCE_MS = int(env_f("END_OF_SPEECH_MS", 450))   # how long a pause means "I am done"
SPEECH_RMS = env_f("SPEECH_RMS", 700.0)             # mic loudness that counts as "user is talking"
# Only upload mic audio around speech. Cuts WiFi traffic a lot, which on a Pi 4
# also frees the antenna for Bluetooth. 0 = always upload (old behaviour).
MIC_GATE = env_f("MIC_GATE", 500.0)
SEND_TAIL = env_f("MIC_SEND_TAIL", 1.6)              # keep uploading this long after you stop

# Presence radar (HLK-LD2450 over USB-TTL). Koi kamre me aaye to Aethon
# khud se namaste bolta hai — bina "Hey Jarvis" kahe. Sensor na ho to sab
# waisa hi chalta hai, bas ye feature chup rehta hai.
GREET_ON_ENTRY = env("GREET_ON_ENTRY", "1") == "1"

MIC_DEVICE = env("MIC_DEVICE") or None               # None = system default
SPK_DEVICE = env("SPEAKER_DEVICE") or None
VOLUME = env_f("VOLUME", 1.0)
# Bluetooth needs a cushion: how much audio to hold before playing, and how
# much the sound card may buffer. Bigger = smoother but a touch slower.
PREROLL_MS = env_f("AUDIO_PREROLL_MS", 250)
OUT_LATENCY = env_f("AUDIO_LATENCY", 0.35)
BT_MAC = env("BT_SPEAKER_MAC").upper()

LOG_TRANSCRIPTS = env("LOG_TRANSCRIPTS", "0") == "1"
DIAG = env("DIAG", "0") == "1"

MIC_RATE = 16000        # what Gemini + openWakeWord want
FRAME = 1280            # 80 ms at 16 kHz (openWakeWord frame size)
GEM_RATE = 24000        # Gemini audio output rate

# Anything here makes Aethon stop talking at once and go back to sleep.
BYE_RE = re.compile(
    r"\b(bye|goodbye|good ?night|stop|stop it|stop talking|stop listening|quiet|shut up|"
    r"that'?s all|that is all|thank you|thanks|go to sleep|sleep now|enough|"
    r"bas|bas kar|bas karo|bus karo|band karo|band kar|chup|chup ho ja|chup kar|"
    r"so jao|so ja|khatam|rehne do|chalo bye|thik hai bas)\b", re.I)
BYE_LOOSE = re.compile(r"(baskaro|baskar|bandkaro|bandkar|chupho|chupkar|sojao|soja|"
                       r"stoptalking|shutup|goodnight|thatsall|बस|चुप|बंद करो|सो जाओ)", re.I)


def wants_stop(text: str) -> bool:
    return bool(BYE_RE.search(text or "") or BYE_LOOSE.search(re.sub(r"\s+", "", text or "")))


# ── resampling helper ─────────────────────────────────────────────────────
def resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or x.size == 0:
        return x
    from scipy.signal import resample_poly
    g = math.gcd(src, dst)
    y = resample_poly(x.astype(np.float32), dst // g, src // g)
    return np.clip(y, -32768, 32767).astype(np.int16)


# ── speaker ───────────────────────────────────────────────────────────────
class Player:
    """
    Always-open output stream. It keeps writing silence when idle, which also
    stops most Bluetooth speakers from going to sleep and chopping the first
    half second of every answer.
    """

    TAIL = 0.6  # seconds after the last sample during which we still count as "speaking"

    # A turn stays "open" from the first audio chunk until the server says the
    # turn is done. Without this, a WiFi hiccup longer than TAIL empties the
    # buffer mid-answer, busy() goes False, the mic reopens, and Aethon hears
    # itself through the speaker and cuts its own sentence short. The buffer is
    # not a reliable signal for "is it still talking" — the turn is.
    GATE_MAX = 45.0   # safety valve: never stay gated longer than this on a lost turn_complete

    def __init__(self) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._last_sound = 0.0
        self._turn_open = False
        self._turn_since = 0.0
        self._stream: sd.OutputStream | None = None
        self._priming = False          # holding audio back until we have a cushion
        self._prime_at = 0.0
        self._xruns = 0
        self.rate = GEM_RATE
        self.open()

    def _need_bytes(self) -> int:
        return int(self.rate * PREROLL_MS / 1000) * 2

    def open(self) -> None:
        self.close()
        for rate in (GEM_RATE, 48000, 44100):
            try:
                s = sd.OutputStream(samplerate=rate, channels=1, dtype="int16",
                                    device=SPK_DEVICE, callback=self._cb,
                                    blocksize=0, latency=OUT_LATENCY)
                s.start()
                self._stream, self.rate = s, rate
                log.info("speaker open @ %d Hz", rate)
                return
            except Exception as e:  # noqa: BLE001
                log.debug("speaker @%d failed: %s", rate, e)
        log.error("could not open the speaker – check SPEAKER_DEVICE / Bluetooth")

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._stream = None

    def _cb(self, outdata, frames, _t, status) -> None:
        if status and getattr(status, "output_underflow", False):
            self._xruns += 1
            if self._xruns in (5, 25, 100) or self._xruns % 250 == 0:
                log.warning("audio underruns: %d (Bluetooth or CPU hiccups)", self._xruns)
        need = frames * 2
        with self._lock:
            # wait until a cushion of audio has arrived, so the speaker never
            # runs dry mid-sentence
            if self._priming:
                if len(self._buf) >= self._need_bytes() or (time.monotonic() - self._prime_at) > 1.2:
                    self._priming = False
                else:
                    outdata[:] = 0
                    return
            n = min(need, len(self._buf))
            chunk = bytes(self._buf[:n])
            del self._buf[:n]
        out = outdata[:, 0]
        if n:
            samples = np.frombuffer(chunk, dtype=np.int16)
            out[: samples.size] = samples
            out[samples.size:] = 0
            self._last_sound = time.monotonic()
        else:
            out[:] = 0

    def feed(self, pcm24k: bytes, instant: bool = False) -> None:
        x = np.frombuffer(pcm24k, dtype=np.int16)
        if VOLUME != 1.0:
            x = np.clip(x.astype(np.float32) * VOLUME, -32768, 32767).astype(np.int16)
        x = resample(x, GEM_RATE, self.rate)
        with self._lock:
            starting = len(self._buf) == 0
            self._buf.extend(x.tobytes())
            if starting and not instant:
                self._priming = True          # new answer – build the cushion first
                self._prime_at = time.monotonic()
            elif instant:
                self._priming = False
        self._last_sound = time.monotonic()

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self._priming = False
            self._turn_open = False      # barge-in / stop word – reopen the mic

    def turn_started(self) -> None:
        """First audio of an answer arrived – hold the mic shut until it ends."""
        with self._lock:
            if not self._turn_open:
                self._turn_open = True
                self._turn_since = time.monotonic()

    def turn_ended(self) -> None:
        """Server said the turn is done. Audio may still be draining; busy()
        keeps covering that through the buffer and TAIL."""
        with self._lock:
            self._turn_open = False

    def busy(self) -> bool:
        with self._lock:
            if self._turn_open and (time.monotonic() - self._turn_since) > self.GATE_MAX:
                # turn_complete never came. Let the mic back in rather than
                # going deaf forever; the buffer check below still protects
                # whatever audio is genuinely still playing.
                self._turn_open = False
                log.warning("speaking-gate held %.0fs with no turn_complete – releasing",
                            self.GATE_MAX)
            speaking = self._turn_open
            pending = len(self._buf) > 0 or self._priming
        return speaking or pending or (time.monotonic() - self._last_sound) < self.TAIL

    def alive(self) -> bool:
        return self._stream is not None and self._stream.active

    # little sounds so you know what state it is in
    def tone(self, freqs, dur=0.11, gap=0.03, level=0.25) -> None:
        parts = []
        for f in freqs:
            t = np.arange(int(GEM_RATE * dur)) / GEM_RATE
            env_ = np.minimum(1, np.minimum(t / 0.01, (dur - t) / 0.03))
            parts.append(np.sin(2 * np.pi * f * t) * env_ * level)
            parts.append(np.zeros(int(GEM_RATE * gap)))
        pcm = (np.concatenate(parts) * 32767).astype(np.int16).tobytes()
        self.feed(pcm, instant=True)          # chimes play immediately

    def chime_wake(self):  self.tone([660, 990])
    def chime_sleep(self): self.tone([880, 520], level=0.18)
    def chime_error(self): self.tone([300, 300], dur=0.18, level=0.3)


# ── microphone ────────────────────────────────────────────────────────────
class Mic:
    """Delivers 80 ms int16 frames at 16 kHz into an asyncio queue."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.q: asyncio.Queue[np.ndarray] = asyncio.Queue(maxsize=200)
        self._pending = np.zeros(0, dtype=np.int16)
        self.rate = MIC_RATE
        self._stream = None
        for rate in (MIC_RATE, 48000, 44100):
            try:
                blk = int(rate * FRAME / MIC_RATE)
                s = sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                   device=MIC_DEVICE, blocksize=blk, callback=self._cb)
                s.start()
                self._stream, self.rate = s, rate
                log.info("mic open @ %d Hz", rate)
                break
            except Exception as e:  # noqa: BLE001
                log.debug("mic @%d failed: %s", rate, e)
        if self._stream is None:
            raise RuntimeError("could not open the microphone – run --list-devices")

    def _cb(self, indata, _frames, _t, status) -> None:
        if status:
            log.debug("mic status: %s", status)
        x = indata[:, 0].copy()
        if self.rate != MIC_RATE:
            x = resample(x, self.rate, MIC_RATE)
        self.loop.call_soon_threadsafe(self._push, x)

    def _push(self, x: np.ndarray) -> None:
        buf = np.concatenate([self._pending, x])
        while buf.size >= FRAME:
            frame, buf = buf[:FRAME], buf[FRAME:]
            if self.q.full():
                try:
                    self.q.get_nowait()   # drop the oldest, stay real-time
                except asyncio.QueueEmpty:
                    pass
            self.q.put_nowait(frame)
        self._pending = buf

    def drain(self) -> None:
        while not self.q.empty():
            self.q.get_nowait()


def rms(frame: np.ndarray) -> float:
    return float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))


# ── wake word ─────────────────────────────────────────────────────────────
class Wake:
    def __init__(self) -> None:
        import openwakeword
        from openwakeword.model import Model

        is_path = WAKE_MODEL.endswith((".onnx", ".tflite"))
        if not is_path:
            try:
                openwakeword.utils.download_models(model_names=[WAKE_MODEL])
            except Exception as e:  # noqa: BLE001 – already downloaded / offline
                log.debug("wake model download skipped: %s", e)
        self.model = Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
        self._last = 0.0
        log.info("wake word ready: %s (threshold %.2f)", WAKE_MODEL, WAKE_THRESHOLD)

    def hit(self, frame: np.ndarray, threshold: float | None = None) -> bool:
        scores = self.model.predict(frame)
        score = max(scores.values()) if scores else 0.0
        now = time.monotonic()
        want = WAKE_THRESHOLD if threshold is None else threshold
        if score >= want and now - self._last > 1.5:
            self._last = now
            log.info("wake word (%.2f)", score)
            return True
        return False

    def reset(self) -> None:
        try:
            self.model.reset()
        except Exception:  # noqa: BLE001
            pass


# ── Bluetooth keeper ──────────────────────────────────────────────────────
def _run(cmd: list[str], timeout: float = 15) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:  # noqa: BLE001
        return ""


def bt_connected(mac: str) -> bool:
    return "Connected: yes" in _run(["bluetoothctl", "info", mac])


def bt_sink_name() -> str:
    for line in _run(["pactl", "list", "short", "sinks"]).splitlines():
        cols = line.split()
        if len(cols) > 1 and cols[1].startswith("bluez"):
            return cols[1]
    return ""


def bt_make_default_sink() -> bool:
    """Point audio at the Bluetooth speaker. True if the default had to change."""
    sink = bt_sink_name()
    if not sink:
        return False
    if _run(["pactl", "get-default-sink"]).strip() == sink:
        return False
    _run(["pactl", "set-default-sink", sink])
    log.info("audio output switched back to the Bluetooth speaker")
    return True


def bt_keeper(player: Player, stop: threading.Event) -> None:
    """Reconnect the speaker if it drops (switched off / out of range)."""
    if not BT_MAC:
        return
    was = bt_connected(BT_MAC)
    if was:
        bt_make_default_sink()
        player.open()
    while not stop.wait(10):
        now = bt_connected(BT_MAC)
        if not now:
            _run(["bluetoothctl", "connect", BT_MAC], timeout=20)
            now = bt_connected(BT_MAC)
            if now:
                log.info("bluetooth speaker reconnected")
        if now and (not was or not player.alive()):
            time.sleep(2)                 # give PipeWire a moment to create the sink
            bt_make_default_sink()
            player.open()
        elif now and bt_make_default_sink():
            # something else (e.g. a USB mic that also has an audio output)
            # grabbed the default output – move our stream back to the speaker
            player.open()
        was = now


# ── Gemini Live conversation ──────────────────────────────────────────────
def system_prompt(phone: bool = False, search: bool = False, music: bool = False,
                  camera: bool = False) -> str:
    """Same personality text as the desktop app (see persona.py)."""
    from persona import build_prompt
    return build_prompt(VOICE, TZ, phone=phone, search=search, music=music, camera=camera)


def live_config(search: bool, fast: bool = False, phone: bool = False, music: bool = False,
                camera: bool = False) -> dict:
    cfg = {
        "response_modalities": ["AUDIO"],
        "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": VOICE}}},
        "system_instruction": system_prompt(phone, search, music, camera),
        "input_audio_transcription": {},
        "output_audio_transcription": {},
        "realtime_input_config": {
            "automatic_activity_detection": {
                "prefix_padding_ms": 100,
                "silence_duration_ms": SILENCE_MS,
            }
        },
    }
    tools = []
    if search:
        tools.append({"google_search": {}})
    decls = []
    if phone:
        from phone_tools import PHONE_TOOLS
        decls += PHONE_TOOLS
    if music:
        from music_tools import MUSIC_TOOLS
        decls += MUSIC_TOOLS
    if camera:
        from camera_tools import CAMERA_TOOLS
        decls += CAMERA_TOOLS
    if decls:
        tools.append({"function_declarations": decls})
    if tools:
        cfg["tools"] = tools
    if fast:
        cfg["thinking_config"] = {"thinking_budget": 0}
    return cfg


def time_slot(when: datetime | None = None) -> str:
    """Din ka hissa. Cache isi se judta hai - shaam ki greeting raat ko na baje."""
    h = (when or datetime.now()).hour
    if 5 <= h < 12:
        return "morning"
    if 12 <= h < 17:
        return "afternoon"
    if 17 <= h < 21:
        return "evening"
    return "night"


# Waqt ke hisaab se pehla shabd. "night" ko bhi "Good night" hi rakha hai
# kyunki aapne yahi maanga tha - angrezi me ye aam taur pe alvida hota hai,
# swagat nahi. Badalna ho to bas yahan badal dena.
GREET_WORD = {
    "morning": "Good morning",
    "afternoon": "Good afternoon",
    "evening": "Good evening",
    "night": "Good night",
}

# Ghar ka naam env se - code chhede bina badal sakte ho.
GREET_HOUSE = env("GREET_HOUSE", "Doshi's")


def greeting_text() -> str:
    """Jo bilkul bolna hai, wahi."""
    return f"{GREET_WORD[time_slot()]}. Welcome to the {GREET_HOUSE} house."


def greeting_prompt() -> str:
    """
    Pehle model ko khula chhoda tha apne shabd chunne ke liye, par ab fixed
    line chahiye. Isliye saaf saaf keh dete hai: yahi bolo, aur kuch nahi.
    """
    return (
        "Say exactly the following line, word for word, in a warm and welcoming "
        f"voice. Add nothing before it and nothing after it.\n\n{greeting_text()}"
    )


def audio_parts(msg) -> bytes:
    """Audio bytes of a server message (ignores text / thought parts quietly)."""
    sc = msg.server_content
    turn = getattr(sc, "model_turn", None) if sc else None
    if not turn or not turn.parts:
        return b""
    out = b""
    for part in turn.parts:
        blob = getattr(part, "inline_data", None)
        if blob is not None and blob.data and (blob.mime_type or "").startswith("audio"):
            out += blob.data
    return out


class Brain:
    def __init__(self, player: Player, mic: Mic, wake: Wake | None) -> None:
        from google import genai
        from google.genai import types

        self.types = types
        self.client = genai.Client(api_key=API_KEY)
        self.player, self.mic, self.wake = player, mic, wake
        self.good: tuple[str, bool, bool] | None = None   # remember the combo that worked
        from phone_tools import PhoneTools
        from music_tools import MusicTools
        self.phone_on = PhoneTools.available()
        self.music_on = MusicTools.available()
        try:
            from camera_tools import CameraTools
            self.camera_on = CameraTools.available()
        except Exception as e:  # noqa: BLE001 - camera_tools missing/broken must never stop Aethon
            log.debug("camera layer unavailable: %s", e)
            self.camera_on = False
        # (slot, pcm) - agli greeting pehle se bani hui, bajane ke liye taiyaar
        self._ready: tuple[str, bytes] | None = None
        self._idle_cam = None            # idle look ka apna CameraTools
        log.info("phone control: %s", "ON" if self.phone_on else "off (not paired – see --phone-pair)")
        log.info("spotify: %s", "ON" if self.music_on else "off (not linked – see --spotify-login)")
        log.info("camera: %s", "ON" if self.camera_on else "off (no camera detected)")

    def attempts(self):
        if self.good:
            yield self.good          # the combo that worked before
            yield self.good          # one retry – servers hiccup (error 1011)
        for m in MODELS:
            for s in ([True, False] if USE_SEARCH else [False]):
                for f in ([True, False] if FAST else [False]):
                    if (m, s, f) != self.good:
                        yield (m, s, f)

    async def _collect_once(self, session) -> bytes:
        """Bolne ke bajaye audio jama karo - baad me bajane ke liye."""
        out = bytearray()
        async for msg in session.receive():
            out += audio_parts(msg)
            sc = getattr(msg, "server_content", None)
            if sc is None:
                continue
            if sc.turn_complete or getattr(sc, "generation_complete", None):
                break
        return bytes(out)

    async def prepare_greeting(self) -> None:
        """
        Agli greeting pehle se bana ke rakh lo.

        Maine naap ke dekha: connect 0.8s, phir model ko bolna shuru karne me
        1.6s. Dono milke 2.4s - itni der koi darwaze pe khada nahi rehta.
        Ye kaam pehle se kar lo, to jab koi aaye to sirf bajana bacha rahe.
        """
        slot = time_slot()
        text = greeting_prompt()
        for model, search, fast in self.attempts():
            try:
                async with self.client.aio.live.connect(
                    model=model, config=live_config(search=False, fast=fast)
                ) as session:
                    await session.send_client_content(
                        turns={"role": "user", "parts": [{"text": text}]},
                        turn_complete=True,
                    )
                    pcm = await self._collect_once(session)
                if pcm:
                    self._ready = (slot, pcm)
                    log.info("greeting ready for %s (%.1fs of audio)",
                             slot, len(pcm) / 2 / GEM_RATE)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("greeting prefetch failed on %s: %s", model, str(e)[:120])
        # chup chaap chhod do - jab koi aayega to live bana lenge

    async def _speak_once(self, session, t0: float | None = None) -> None:
        """Ek hi baat bolo aur chup ho jao. Mic kholte hi nahi."""
        first = True
        async for msg in session.receive():
            pcm = audio_parts(msg)
            if pcm:
                if first and t0 is not None:
                    first = False
                    log.info("greet timing: first audio %.2fs after trigger", time.monotonic() - t0)
                self.player.turn_started()
                self.player.feed(pcm)
            sc = getattr(msg, "server_content", None)
            if sc is None:
                continue
            ot = getattr(sc, "output_transcription", None)
            if ot and ot.text and LOG_TRANSCRIPTS:
                log.info("%s: %s", NAME.lower(), ot.text.strip())
            if sc.turn_complete or getattr(sc, "generation_complete", None):
                self.player.turn_ended()
                return

    async def greet(self) -> None:
        """
        Koi andar aaya — ek chhota sa namaste, fir wapas so jao.

        Tools yahan nahi chahiye (na phone, na gaana) — isse connect bhi
        jaldi hota hai, aur Aethon galti se kuch kar nahi baithta.
        """
        t0 = time.monotonic()

        ready = self._ready
        if ready and ready[0] == time_slot():
            self._ready = None
            # poori audio haath me hai, isliye cushion ki zaroorat nahi -
            # underrun ho hi nahi sakta. instant=True 250ms bachata hai.
            self.player.feed(ready[1], instant=True)
            log.info("greet timing: played from cache in %.2fs", time.monotonic() - t0)
            asyncio.create_task(self.prepare_greeting())     # agli baar ke liye
            return

        text = greeting_prompt()
        last_err = None
        for model, search, fast in self.attempts():
            try:
                async with self.client.aio.live.connect(
                    model=model, config=live_config(search=False, fast=fast)
                ) as session:
                    log.info("greet timing: connected in %.2fs (%s)", time.monotonic() - t0, model)
                    self.good = (model, search, fast)
                    await session.send_client_content(
                        turns={"role": "user", "parts": [{"text": text}]},
                        turn_complete=True,
                    )
                    await self._speak_once(session, t0)
                    log.info("greet timing: finished %.2fs after trigger", time.monotonic() - t0)
                    asyncio.create_task(self.prepare_greeting())
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("greet via %s failed: %s", model, str(e)[:140])
        if last_err:
            raise last_err

    async def look_and_say(self) -> None:
        """
        Kisi ne kuch nahi poochha, kamre me koi hai - khud ek tasveer lo aur
        ek chhoti baat shuru karo. greet() jaisa hi: ek hi baat, mic nahi
        khulta. Kuch bhi atke to chup-chaap wapas - ye feature kabhi bhi
        Aethon ko rokna nahi chahiye.
        """
        if not self.camera_on:
            return
        from camera_tools import CameraTools
        cam = self._idle_cam
        if cam is None:
            cam = self._idle_cam = CameraTools()
        t0 = time.monotonic()
        jpeg = await asyncio.get_running_loop().run_in_executor(None, cam.idle_look)
        if not jpeg:
            return
        log.info("idle look: %d KB", len(jpeg) // 1024)
        last_err = None
        for model, search, fast in self.attempts():
            try:
                async with self.client.aio.live.connect(
                    model=model, config=live_config(search=False, fast=fast)
                ) as session:
                    self.good = (model, search, fast)
                    await session.send_client_content(
                        turns=self.types.Content(role="user", parts=[
                            self.types.Part.from_bytes(
                                data=jpeg, mime_type="image/jpeg"),
                            self.types.Part(text=cam.IDLE_PROMPT),
                        ]),
                        turn_complete=True,
                    )
                    await self._speak_once(session)
                    log.info("idle look: done in %.1fs", time.monotonic() - t0)
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("idle look via %s failed: %s", model, str(e)[:140])
        if last_err:
            log.info("idle look chhoda: %s", str(last_err)[:90])

    async def converse(self) -> None:
        last_err = None
        self._tried = set()
        for model, search, fast in self.attempts():
            try:
                async with self.client.aio.live.connect(model=model, config=live_config(search, fast, self.phone_on, self.music_on, self.camera_on)) as session:
                    self.good = (model, search, fast)
                    log.info("live session: %s%s%s", model, " +search" if search else "", " fast" if fast else "")
                    await self._session(session)
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("model %s (search=%s fast=%s) failed: %s", model, search, fast, str(e)[:160])
                tried = getattr(self, "_tried", set())
                if self.good == (model, search, fast):
                    if (model, search, fast) in tried:
                        self.good = None          # failed twice – move on
                    tried.add((model, search, fast))
                    self._tried = tried
                await asyncio.sleep(0.4)
        log.error("no Gemini model worked: %s", last_err)
        self.player.chime_error()

    async def _session(self, session) -> None:
        types = self.types
        state = {"last": time.monotonic(), "bye": False, "stop_now": False, "start": time.monotonic()}
        diag = {"sent": 0, "skipped": 0, "peak": 0.0, "msgs": 0, "audio": 0, "kinds": set(),
                "last_audio": 0.0, "gaps": 0, "worst_gap": 0.0}
        tools = None
        if self.phone_on:
            from phone_tools import PhoneTools
            tools = PhoneTools()
        music = None
        if self.music_on:
            from music_tools import MusicTools
            music = MusicTools()
        camera = None
        if self.camera_on:
            from camera_tools import CameraTools
            camera = CameraTools()
        ducking = {"on": False}       # so the Spotify call happens once, off the audio path
        quiet = {"now": False}        # set when the action alone is the answer (pause)
        MUSIC_NAMES = {"play_music", "pause_music", "resume_music", "next_track",
                       "previous_track", "set_music_volume", "what_is_playing"}
        CAMERA_NAMES = {"look"}
        loop = asyncio.get_running_loop()
        running: set = set()

        async def handle_tools(tool_call):
            responses = []
            for fc in tool_call.function_calls or []:
                args = dict(fc.args or {})
                log.info("tool: %s", fc.name)
                state["last"] = time.monotonic()
                if fc.name in CAMERA_NAMES:
                    if camera is None:
                        result = {"status": "failed",
                                  "instruction": "There is no camera on the speaker."}
                    else:
                        result = await loop.run_in_executor(None, camera.run, fc.name, args)
                elif fc.name in MUSIC_NAMES:
                    if music is None:
                        result = {"status": "failed", "instruction": "Spotify is not linked on the speaker yet."}
                    else:
                        result = await loop.run_in_executor(None, music.run, fc.name, args)
                elif tools is None:
                    result = {"status": "failed", "instruction": "Phone control is not set up on the speaker."}
                else:
                    result = await loop.run_in_executor(None, tools.run, fc.name, args)
                log.info("tool %s -> %s", fc.name, result.get("status"))
                state["last"] = time.monotonic()
                responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
                if music is not None and music.hush:
                    # "pause the music" – the silence IS the answer. End the turn
                    # before the model can say anything about it.
                    music.hush = False
                    quiet["now"] = True
            if responses:
                try:
                    # Function call model ke APNE turn ka hissa hai. Us turn ke
                    # beech me turn_complete=False se user content daalne par
                    # server use AGLE turn ke liye rakh leta hai - abhi ke liye
                    # nahi. Isliye tasveer pahunchti thi par jawab ke waqt
                    # maujood nahi hoti thi, aur model andaze se bol deta tha.
                    #
                    # Ilaaj: pehle tool response (jisse model sirf "ek second"
                    # bolta hai), phir tasveer ko APNA POORA turn do. Tab wo
                    # usi tasveer par jawab banata hai.
                    await session.send_tool_response(function_responses=responses)
                    if camera is not None and camera.pending:
                        jpeg, camera.pending = camera.pending, None
                        try:
                            await session.send_client_content(
                                turns=types.Content(role="user", parts=[
                                    types.Part.from_bytes(
                                        data=jpeg, mime_type="image/jpeg"),
                                    types.Part(text=camera.DESCRIBE_PROMPT),
                                ]),
                                turn_complete=True,
                            )
                            camera.awaiting = True
                            log.info("camera: image sent as its own turn (%d KB)",
                                     len(jpeg) // 1024)
                        except Exception as e:  # noqa: BLE001
                            log.error("camera: image NOT sent (%s) - "
                                      "answer will be a guess", e)
                        state["last"] = time.monotonic()
                except Exception as e:  # noqa: BLE001
                    # Dheemi tool (WhatsApp 20s+ le leta hai) ke dauraan session
                    # band ho chuka hota hai. Ye background task hai, isliye
                    # exception kahin nahi jaata - sirf "Task exception was never
                    # retrieved" ka bhayanak traceback aata hai. Kaam ho chuka
                    # hai, bas model ko bata nahi paaye. Ek line kaafi hai.
                    log.info("tool result not delivered, session already closed (%s)",
                             type(e).__name__)
            if quiet["now"]:
                self.player.clear()
                state["bye"] = True
                state["stop_now"] = True

        async def sender():
            from collections import deque
            barge_frames = 0          # frames fed to the wake model since Aethon started talking
            preroll = deque(maxlen=8)  # ~0.6 s kept back so word starts are never clipped
            loud_until = 0.0
            while True:
                frame = await self.mic.q.get()
                if self.player.busy():
                    # half-duplex: do not let the model hear itself from the speaker.
                    # Saying the wake word while it talks cuts the answer short.
                    diag["skipped"] += 1
                    if self.wake:
                        if barge_frames == 0:
                            # the wake model still remembers the "Hey Jarvis" that
                            # started this session – wipe it, or it fires again
                            self.wake.reset()
                        barge_frames += 1
                        # ~1.3 s warm-up, then check every other frame (saves CPU
                        # on the Pi, which keeps the audio from stuttering)
                        if barge_frames > 16 and barge_frames % 2 == 0 and self.wake.hit(frame, BARGE_THRESHOLD):
                            log.info("interrupted by wake word")
                            self.player.clear()
                            state["last"] = time.monotonic()
                    continue
                barge_frames = 0
                level = rms(frame)
                diag["peak"] = max(diag["peak"], level)
                now = time.monotonic()
                if level > SPEECH_RMS:
                    state["last"] = now
                if MIC_GATE > 0:
                    if level > MIC_GATE:
                        loud_until = now + SEND_TAIL
                    if now > loud_until:
                        preroll.append(frame)       # quiet room: hold it, upload nothing
                        diag["skipped"] += 1
                        continue
                    while preroll:                  # speech began – send the run-up first
                        old_frame = preroll.popleft()
                        await session.send_realtime_input(
                            audio=types.Blob(data=old_frame.tobytes(), mime_type=f"audio/pcm;rate={MIC_RATE}")
                        )
                        diag["sent"] += 1
                await session.send_realtime_input(
                    audio=types.Blob(data=frame.tobytes(), mime_type=f"audio/pcm;rate={MIC_RATE}")
                )
                diag["sent"] += 1

        async def receiver():
            while True:
                async for msg in session.receive():
                    diag["msgs"] += 1
                    for k in ("setup_complete", "server_content", "tool_call", "go_away",
                              "usage_metadata", "session_resumption_update"):
                        if getattr(msg, k, None) is not None:
                            diag["kinds"].add(k)
                    if getattr(msg, "tool_call", None):
                        # run the phone action in the background so audio keeps flowing
                        t = asyncio.create_task(handle_tools(msg.tool_call))
                        running.add(t)
                        t.add_done_callback(running.discard)
                    pcm = audio_parts(msg)
                    if pcm:
                        now = time.monotonic()
                        gap = now - diag["last_audio"] if diag["last_audio"] else 0.0
                        diag["last_audio"] = now
                        if 0.9 < gap < 30:            # answer already started, then a hole
                            diag["gaps"] += 1
                            diag["worst_gap"] = max(diag["worst_gap"], gap)
                            if diag["gaps"] in (3, 10) or diag["gaps"] % 25 == 0:
                                log.warning("audio from Google is arriving late (%.1fs gap, %d so far) "
                                            "- usually WiFi/Bluetooth interference on the Pi",
                                            gap, diag["gaps"])
                        diag["audio"] += len(pcm)
                        if quiet["now"]:
                            continue          # action done, nothing to say
                        self.player.turn_started()
                        self.player.feed(pcm)
                        state["last"] = time.monotonic()
                        if tools:
                            tools.spoke()
                        if music and not ducking["on"]:
                            # off the event loop: an HTTP call here used to freeze
                            # the audio for a moment and break the voice
                            ducking["on"] = True
                            asyncio.create_task(asyncio.to_thread(music.duck))
                    sc = msg.server_content
                    if sc is None:
                        if getattr(msg, "go_away", None):
                            log.info("server asked to close the session")
                            return
                        continue
                    if sc.interrupted:
                        self.player.clear()          # also clears the turn flag
                    if getattr(sc, "generation_complete", None):
                        self.player.turn_ended()
                    it = getattr(sc, "input_transcription", None)
                    if it and it.text:
                        state["last"] = time.monotonic()
                        if wants_stop(it.text):
                            log.info("stop word heard – going quiet")
                            state["bye"] = True
                            state["stop_now"] = True
                            self.player.clear()          # cut the sentence mid-word
                        if tools:
                            tools.heard(it.text)
                        if LOG_TRANSCRIPTS:
                            log.info("you: %s", it.text.strip())
                    ot = getattr(sc, "output_transcription", None)
                    if ot and ot.text and LOG_TRANSCRIPTS:
                        log.info("%s: %s", NAME.lower(), ot.text.strip())
                    if sc.turn_complete:
                        self.player.turn_ended()
                        state["last"] = time.monotonic()
                        if tools and tools.call_started:
                            # the phone is ringing – stop listening so Aethon
                            # doesn't join the phone call from the speaker
                            log.info("call started - going quiet")
                            state["bye"] = True
                        if music and music.music_started:
                            # the song is on – go quiet, or Aethon starts
                            # answering the music and the room
                            log.info("music playing – going quiet, say the wake word to talk")
                            music.music_started = False
                            state["bye"] = True
                            state["stop_now"] = True
                        elif camera is not None and camera.awaiting:
                            # Ye "ek second" wala turn tha; asli jawab tasveer
                            # wale turn me aayega. Abhi session band mat karo.
                            camera.awaiting = False
                        elif ONE_SHOT and not running and not (
                                tools is not None and getattr(tools, "pending", None) is not None):
                            # Jawab poora hua aur koi tool abhi chal nahi raha.
                            # bye lagao, stop_now nahi - warna aakhri shabd kat
                            # jaayega. watchdog audio khatam hone ka intezaar
                            # karke 1 s baad session band karega.
                            state["bye"] = True

        async def watchdog():
            tick = 0
            while True:
                await asyncio.sleep(0.25)
                tick += 1
                if DIAG and tick % 8 == 0:
                    log.info("diag: mic sent=%d skipped=%d peak=%d | server msgs=%d audio=%dKB "
                             "late-chunks=%d worst=%.1fs %s",
                             diag["sent"], diag["skipped"], diag["peak"], diag["msgs"],
                             diag["audio"] // 1024, diag["gaps"], diag["worst_gap"], sorted(diag["kinds"]))
                if state["stop_now"]:
                    log.info("session end: stop word / action done")
                    return                      # user said stop – leave right away
                if self.player.busy():
                    state["last"] = time.monotonic()
                    continue
                if music and ducking["on"]:
                    ducking["on"] = False
                    asyncio.create_task(asyncio.to_thread(music.unduck))
                now = time.monotonic()
                # Ek sawaal poochha ja chuka hai ("Aai ko call karun?") aur jawab
                # ka intezaar hai. Yahan session band kar denge to user ko "haan"
                # kehne se pehle dobara "Hey Jarvis" bolna padega - bekaar.
                # Isliye confirmation ke dauraan session khula rehta hai. Ye check
                # bye se PEHLE hai, warna one-shot ise kaat dega.
                if tools is not None and getattr(tools, "pending", None) is not None:
                    if now - state["last"] < CONFIRM_WAIT_SECS:
                        if not state.get("held"):
                            state["held"] = True
                            log.info("confirmation pending - session held open %.0fs",
                                     CONFIRM_WAIT_SECS)
                        continue
                    log.info("session end: confirmation not answered in %.0fs",
                             CONFIRM_WAIT_SECS)
                    return
                if state["bye"] and now - state["last"] > 1.0:
                    log.info("session end: answer finished (one-shot)")
                    return
                if now - state["last"] > FOLLOWUP_SECS:
                    log.info("session end: %.0fs of silence", FOLLOWUP_SECS)
                    return
                if now - state["start"] > MAX_SESSION_SECS:
                    log.info("session end: max session length")
                    return

        tasks = [asyncio.create_task(c()) for c in (sender, receiver, watchdog)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.exception():
                    raise t.exception()
        finally:
            if music:
                try:
                    await asyncio.to_thread(music.unduck)
                except Exception:  # noqa: BLE001
                    pass
            if diag["gaps"]:
                log.info("this answer had %d late audio chunks (worst %.1fs)", diag["gaps"], diag["worst_gap"])
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


# ── main loops ────────────────────────────────────────────────────────────
def _radar_thread(loop, q, stop, room=None) -> None:
    """
    Serial padhna blocking hai, isliye apne thread me. Sirf "arrived" aage
    bhejte hai — "left" ka abhi koi kaam nahi, aur chup rehna hi behtar hai.
    """
    import presence
    w = presence.Watcher()
    here = False
    try:
        for f in presence.frames():
            if stop.is_set():
                return
            ev = w.feed(f)
            # Har badlav log karo - warna "greeting kyun nahi aayi" ka jawab
            # dhoondna andhere me teer chalana hai. Cooldown ya settle ki wajah
            # se event dabi ho to bhi ye line dikhegi.
            if w.present != here:
                here = w.present
                near = f"{w.last[0].cm:.0f}cm" if w.last else ""
                log.info("presence: %s %s", "someone is here" if here else "room empty", near)
            if room is not None:
                # idle look ko ye jaanna hai ki kamre me koi hai ya nahi.
                # Khaali kamre se baat karna bekaar hai.
                room["present"] = w.present
            if ev == "arrived":
                loop.call_soon_threadsafe(q.put_nowait, "arrived")
    except Exception as e:  # noqa: BLE001
        log.warning("presence radar stopped: %s", str(e)[:140])


async def wait_for_wake(mic: Mic, wake: Wake) -> None:
    loudness = 0.0                      # slow average of the room
    while True:
        frame = await mic.q.get()
        loudness = 0.97 * loudness + 0.03 * rms(frame)
        loud = loudness > LOUD_ROOM_RMS          # music is playing
        if wake.hit(frame, WAKE_THRESHOLD_LOUD if loud else None):
            if loud:
                log.info("woken through the music (room level %.0f)", loudness)
            return


async def wait_for_enter() -> None:
    await asyncio.get_running_loop().run_in_executor(None, input, "press Enter to talk… ")


async def main_loop(no_wake: bool) -> None:
    if not API_KEY:
        sys.exit(f"GEMINI_API_KEY missing – put it in {ENV_FILE}")

    loop = asyncio.get_running_loop()
    player = Player()
    stop = threading.Event()
    threading.Thread(target=bt_keeper, args=(player, stop), daemon=True).start()

    mic = Mic(loop)
    wake = None if no_wake else Wake()
    brain = Brain(player, mic, wake)

    radar_q = None
    room = {"present": False}
    if GREET_ON_ENTRY and wake:
        try:
            import presence
            radar_q = asyncio.Queue()
            threading.Thread(target=_radar_thread, args=(loop, radar_q, stop, room),
                             daemon=True).start()
            log.info("presence radar: ON (%s, zone %.0fcm)", presence.PORT, presence.MAX_CM)
            asyncio.create_task(brain.prepare_greeting())    # pehli greeting abhi bana lo
        except Exception as e:  # noqa: BLE001
            log.info("presence radar: off (%s)", str(e)[:90])
    idle_on = idle_night = idle_gap = None
    try:
        from camera_tools import CameraTools as _CT
        idle_on = _CT.idle_enabled()
        idle_night, idle_gap = _CT.idle_blocked_by_night, _CT.idle_after
    except Exception:  # noqa: BLE001 - camera layer missing: feature chup rahe
        idle_on, idle_night, idle_gap = False, (lambda: True), (lambda: 0.0)
    if idle_on and brain.camera_on:
        import camera_tools as _ct_mod
        log.info("idle look: ON (every %.0fs of quiet, quiet hours %s)",
                 idle_gap(), _ct_mod.IDLE_QUIET)
    log.info("%s is ready – say \"%s\"", NAME, WAKE_MODEL.replace("_", " "))
    # a rising three-note chime on start, so you know it is up without a laptop
    player.tone([523, 659, 784], dur=0.10, level=0.20)

    backoff = 1.0
    try:
        while True:
            by_radar = False
            by_idle = False
            if wake:
                jobs = {asyncio.create_task(wait_for_wake(mic, wake))}
                radar_job = asyncio.create_task(radar_q.get()) if radar_q else None
                if radar_job:
                    jobs.add(radar_job)
                # Idle look chalu ho to yahan utni der ka timeout lagta hai.
                # Na wake word aaya, na koi andar aaya - to timeout hoga aur
                # Aethon khud dekhega. Timeout None = sirf wake/radar ka intezaar.
                idle_wait = None
                if brain.camera_on and idle_on and not idle_night():
                    idle_wait = idle_gap()
                done, pending = await asyncio.wait(
                    jobs, timeout=idle_wait, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                by_radar = radar_job is not None and radar_job in done
                # done khaali = timeout hua, kisi ne kuch nahi kaha
                by_idle = not done and room.get("present", False)
                if not done and not by_idle:
                    continue        # kamra khaali - chup raho, dobara intezaar
            else:
                await wait_for_enter()

            t0 = time.monotonic()
            try:
                if by_idle:
                    # kamra chup hai aur koi maujood hai - khud dekho.
                    # chime nahi: ye baat-cheet ki shuruaat hai, sunne ka
                    # ishaara nahi.
                    log.info("room quiet for %.0fs - looking", idle_gap())
                    await brain.look_and_say()
                elif by_radar:
                    # koi andar aaya – namaste bolo aur wapas so jao.
                    # chime nahi: wo "main sun raha hoon" ka matlab deta hai.
                    log.info("someone walked in - greeting")
                    await brain.greet()
                else:
                    player.chime_wake()
                    mic.drain()             # connect while the chime plays
                    await brain.converse()
                backoff = 1.0
            except Exception as e:  # noqa: BLE001 – network drop etc.
                log.error("session error: %s", str(e)[:200])
                player.chime_error()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
            while player.busy():
                await asyncio.sleep(0.1)
            player.chime_sleep()
            log.info("back to sleep (%.0fs session)", time.monotonic() - t0)
            await asyncio.sleep(0.4)
            mic.drain()
            if radar_q:
                # baat ke dauraan jo "aaya" aaya, wo basi hai - wo to pehle
                # se yahin tha. Warna session khatam hote hi dobara greet.
                while not radar_q.empty():
                    radar_q.get_nowait()
            if wake:
                wake.reset()
    finally:
        stop.set()
        player.close()


# ── test helpers ──────────────────────────────────────────────────────────
def test_speaker() -> None:
    p = Player()
    p.chime_wake()
    time.sleep(0.6)
    p.chime_sleep()
    time.sleep(0.8)
    p.close()
    print("Did you hear two chimes? If not, check Bluetooth (./bt_speaker.sh status).")


def test_mic() -> None:
    secs = 4
    print(f"Recording {secs} seconds – say something…")
    x = sd.rec(int(secs * MIC_RATE), samplerate=MIC_RATE, channels=1, dtype="int16", device=MIC_DEVICE)
    sd.wait()
    level = rms(x[:, 0])
    print(f"average loudness: {level:.0f}  (silence ~50-300, talking ~800+)")
    print("Playing it back on the speaker…")
    p = Player()
    p.feed(resample(x[:, 0], MIC_RATE, GEM_RATE).tobytes())
    time.sleep(secs + 1.0)
    p.close()


async def _test_gemini() -> None:
    if not API_KEY:
        sys.exit(f"GEMINI_API_KEY missing – put it in {ENV_FILE}")
    from google import genai
    client = genai.Client(api_key=API_KEY)
    player = Player()
    for model in MODELS:
        print(f"\n--- {model} ---")
        try:
            async with client.aio.live.connect(model=model, config=live_config(False)) as session:
                print("connected, asking a question by text…")
                await session.send_client_content(
                    turns={"role": "user", "parts": [{"text": "Say exactly: Hello Sir, Aethon is online."}]},
                    turn_complete=True,
                )
                got, words = 0, []
                async def read():
                    nonlocal got
                    async for msg in session.receive():
                        pcm = audio_parts(msg)
                        if pcm:
                            got += len(pcm)
                            player.feed(pcm)
                        sc = msg.server_content
                        if sc and sc.output_transcription and sc.output_transcription.text:
                            words.append(sc.output_transcription.text)
                        if sc and sc.turn_complete:
                            return
                await asyncio.wait_for(read(), timeout=20)
                print(f"audio received: {got // 1024} KB   text: {''.join(words).strip()!r}")
                while player.busy():
                    await asyncio.sleep(0.1)
                print("RESULT: OK – you should have heard it on the speaker")
                player.close()
                return
        except asyncio.TimeoutError:
            print("RESULT: connected but NO answer in 20 s (quota or model problem)")
        except Exception as e:  # noqa: BLE001
            print("RESULT: FAILED:", str(e)[:300])
    player.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="AETHON Pi voice assistant")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--test-speaker", action="store_true")
    ap.add_argument("--test-mic", action="store_true")
    ap.add_argument("--test-gemini", action="store_true", help="text question -> spoken answer, no mic")
    ap.add_argument("--phone-pair", nargs=2, metavar=("IP:PORT", "CODE"), help="pair with the phone (Wireless debugging > Pair with code)")
    ap.add_argument("--phone-connect", metavar="IP:PORT", help="connect to the phone (Wireless debugging main screen)")
    ap.add_argument("--phone-status", action="store_true")
    ap.add_argument("--spotify-login", nargs=2, metavar=("CLIENT_ID", "CLIENT_SECRET"),
                    help="one-time Spotify login (needs an SSH tunnel, see README)")
    ap.add_argument("--spotify-status", action="store_true", help="show Spotify devices and what is playing")
    ap.add_argument("--play", metavar="QUERY", help="test: play something on Spotify")
    ap.add_argument("--phone-find", metavar="NAME", help="test a contact lookup (numbers are masked)")
    ap.add_argument("--no-wake", action="store_true", help="press Enter instead of the wake word")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    # the SDK can log request details at debug level – keep it quiet
    for noisy in ("google_genai", "httpx", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("google_genai.types").setLevel(logging.ERROR)

    if a.list_devices:
        print(sd.query_devices())
        return
    if a.test_speaker:
        test_speaker()
        return
    if a.test_mic:
        test_mic()
        return
    if a.spotify_login or a.spotify_status or a.play:
        from music import MusicError, Spotify, login
        try:
            if a.spotify_login:
                login(*a.spotify_login)
            if a.spotify_status:
                sp = Spotify()
                for d in sp.devices():
                    print(f"  device: {d.get('name')}  active={d.get('is_active')}  volume={d.get('volume_percent')}")
                print("  now playing:", sp.now_playing())
            if a.play:
                print(Spotify().play(a.play))
        except MusicError as e:
            print("SPOTIFY:", e)
        return
    if a.phone_pair or a.phone_connect or a.phone_status or a.phone_find:
        from phone import Phone, PhoneError, mask
        ph = Phone()
        try:
            if a.phone_pair:
                print(ph.pair(*a.phone_pair))
                print("Paired. Now run --phone-connect with the IP:PORT shown on the Wireless debugging main screen.")
            if a.phone_connect:
                ph.connect(a.phone_connect)
                print("Connected and saved:", ph.address)
            if a.phone_status:
                print(ph.status())
            if a.phone_find:
                for c in ph.find_contacts(a.phone_find):
                    print(f"  {c['name']}  (number ends {mask(c['number'])})")
        except PhoneError as e:
            print("PHONE:", e)
        return
    if a.test_gemini:
        asyncio.run(_test_gemini())
        return
    try:
        asyncio.run(main_loop(a.no_wake))
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
