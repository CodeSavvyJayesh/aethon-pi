"""Tests for the three bugs found in the code audit. Real source, not copies."""
import io, re, sys, types

ok = fail = 0
def check(label, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  PASS  {label}")
    else:
        fail += 1; print(f"  FAIL  {label}  (got {got!r}, want {want!r})")

# ── 1. Wake.hit must honour a threshold of 0.0 ──
print("\n1. Wake threshold of 0.0 is not swallowed")
src = io.open('aethon_pi.py', encoding='utf-8').read()
m = re.search(r'    def hit\(self.*?\n(?=    def )', src, re.S)
assert m, "Wake.hit not found"

class FakeModel:
    def __init__(self, score): self.score = score
    def predict(self, frame): return {"w": self.score}

CLOCK = {"t": 1000.0}
ns = {'time': types.SimpleNamespace(monotonic=lambda: CLOCK["t"]),
      'WAKE_THRESHOLD': 0.50,
      'log': types.SimpleNamespace(info=lambda *a: None),
      'np': types.SimpleNamespace(ndarray=object)}
exec(compile("class W:\n" + m.group(0), 'aethon_pi.py', 'exec'), ns)
W = ns['W']

def wake(score, threshold):
    w = W.__new__(W); w.model = FakeModel(score); w._last = 0.0
    return w.hit(None, threshold)

check("score 0.2 with threshold 0.0 fires", wake(0.2, 0.0), True)
check("score 0.2 with threshold None uses 0.50 -> silent", wake(0.2, None), False)
check("score 0.9 with threshold None fires", wake(0.9, None), True)
check("score 0.2 with threshold 0.85 stays silent", wake(0.2, 0.85), False)

# ── 2. A 403 must not always blame Premium ──
print("\n2. Spotify 403 reports the real reason")
msrc = io.open('music.py', encoding='utf-8').read()
m = re.search(r'    def _call\(self.*?\n(?=    # devices)', msrc, re.S)
assert m, "_call not found"

class MusicError(Exception): pass
class FakeResp:
    def __init__(self, code, payload=None):
        self.status_code = code; self._p = payload; self.content = b"{}"
    def json(self):
        if self._p is None: raise ValueError("no json")
        return self._p

def run_call(resp):
    ns2 = {'MusicError': MusicError, 'API': '', 'requests': None}
    ns2['requests'] = types.SimpleNamespace(request=lambda *a, **k: resp)
    exec(compile("class S:\n    def _token(self): return 't'\n" + m.group(0),
                 'music.py', 'exec'), ns2)
    try:
        ns2['S']()._call("GET", "/me/player")
        return "no error"
    except MusicError as e:
        return str(e)

msg = run_call(FakeResp(403, {"error": {"reason": "PREMIUM_REQUIRED"}}))
check("real premium problem still says Premium", "Premium" in msg, True)

msg = run_call(FakeResp(403, {"error": {"reason": "NO_ACTIVE_DEVICE"}}))
check("other reason is surfaced", "NO_ACTIVE_DEVICE" in msg, True)
check("...and does not blame Premium", "Premium" in msg, False)

msg = run_call(FakeResp(403, None))
check("unparseable body still gives a usable message", "refused" in msg, True)
check("...and does not blame Premium", "Premium" in msg, False)

# ── 3. the tool-response send is guarded ──
print("\n3. Slow tool + closed session no longer explodes")
blk = re.search(r'            if responses:\n(.*?)\n            if quiet', src, re.S).group(1)
check("send is wrapped in try", "try:" in blk, True)
check("failure is caught", "except Exception" in blk, True)
check("and logged rather than raised", "session already closed" in blk, True)

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
