"""
Tests the REAL patched Player class out of aethon_pi.py by extracting the class
source and running it against stubs. No sounddevice needed.
"""
import io, re, sys, threading, types
import numpy as np

src = io.open('aethon_pi.py', encoding='utf-8').read()
m = re.search(r'^class Player.*?(?=^class |\Z)', src, re.M | re.S)
assert m, "Player class not found"
cls_src = m.group(0)
assert 'turn_started' in cls_src, "patch missing from extracted class!"

# ── controllable clock ──
CLOCK = {'t': 1000.0}
fake_time = types.SimpleNamespace(monotonic=lambda: CLOCK['t'])
def advance(s): CLOCK['t'] += s

class FakeLog:
    def __init__(self): self.warnings = []
    def warning(self, *a): self.warnings.append(a[0] % a[1:] if len(a) > 1 else a[0])
    def info(self, *a): pass
    def debug(self, *a): pass
    def error(self, *a): pass

class BoomStream:
    def __init__(self, *a, **k): raise RuntimeError("no audio device in test")

ns = {
    'threading': threading, 'np': np, 'time': fake_time, 'log': FakeLog(),
    'sd': types.SimpleNamespace(OutputStream=BoomStream),
    'GEM_RATE': 24000, 'PREROLL_MS': 120, 'SPK_DEVICE': None,
    'OUT_LATENCY': 'high', 'VOLUME': 1.0,
    'resample': lambda x, a, b: x,
}
exec(compile(cls_src, 'aethon_pi.py:Player', 'exec'), ns)
Player = ns['Player']

ok = fail = 0
def check(label, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  PASS  {label}")
    else:
        fail += 1; print(f"  FAIL  {label}  (got {got!r}, want {want!r})")

def drain(p):
    """Simulate the speaker having played everything in the buffer.
    The real _cb() also clears _priming once the cushion is filled or 1.2s
    passes, so a faithful drain must do the same."""
    with p._lock:
        p._buf.clear()
        p._priming = False

SPEECH = (np.zeros(2400, dtype=np.int16)).tobytes()   # 0.1s @24k

print("\n1. THE BUG: WiFi gap mid-answer longer than TAIL")
p = Player()
p.turn_started(); p.feed(SPEECH)
check("talking right after audio arrives", p.busy(), True)
drain(p); advance(1.5)                 # buffer empty, 1.5s > TAIL(0.6)
check("still counts as talking during a 1.5s network hole", p.busy(), True)
advance(10.0)
check("still talking after a 10s hole", p.busy(), True)

print("\n2. Turn genuinely ends")
p.turn_ended()
check("buffer empty + turn done -> mic may open", p.busy(), False)

print("\n3. Audio still draining after turn_complete")
p = Player(); p.turn_started(); p.feed(SPEECH); p.turn_ended()
check("turn done but buffer non-empty -> still busy", p.busy(), True)
drain(p)
check("drained but inside TAIL -> still busy", p.busy(), True)
advance(1.0)
check("drained and past TAIL -> free", p.busy(), False)

print("\n4. Barge-in (wake word / stop word) must reopen the mic")
p = Player(); p.turn_started(); p.feed(SPEECH)
check("talking", p.busy(), True)
p.clear(); advance(1.0)
check("clear() releases the gate", p.busy(), False)

print("\n5. interrupted -> clear() path")
p = Player(); p.turn_started(); p.feed(SPEECH)
p.clear(); advance(1.0)
check("server interrupt releases gate", p.busy(), False)

print("\n6. Safety valve: turn_complete never arrives")
p = Player(); p.turn_started(); p.feed(SPEECH); drain(p)
advance(30.0)
check("still gated at 30s", p.busy(), True)
advance(20.0)                           # 50s total > GATE_MAX 45
check("released after GATE_MAX", p.busy(), False)
check("warned about it", any('releasing' in w for w in ns['log'].warnings), True)

print("\n7. No regression: idle player is not busy")
p = Player(); advance(5.0)
check("idle", p.busy(), False)

print("\n8. No regression: chime/tone path still plays")
p = Player(); p.tone([660, 990])
check("chime makes it busy", p.busy(), True)
drain(p); advance(1.0)
check("chime finishes, no stuck gate", p.busy(), False)

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
