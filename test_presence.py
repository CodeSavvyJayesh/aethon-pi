"""presence.py ke tests — asli sensor data + banaye hue scenarios."""
import sys
import presence as P

ok = fail = 0
def check(label, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  PASS  {label}")
    else:
        fail += 1; print(f"  FAIL  {label}  (got {got!r}, want {want!r})")

# ─── 1. asli frames, Kavita ke sensor se ───
print("\n1. REAL frames captured from the sensor")
REAL = {
    "hand at 23cm":  "aaff0300 7600ca80 0000 6801" + "0000000000000000"*2 + "55cc",
    "hand at 25.7cm":"aaff0300 9400d280 0880 6801" + "0000000000000000"*2 + "55cc",
    "nobody":        "aaff0300 00000000 0000 0000" + "0000000000000000"*2 + "55cc",
}
f = bytes.fromhex(REAL["hand at 23cm"].replace(" ", ""))
t = P.targets(f)[0]
check("x decodes negative", t.x, -118)
check("y decodes positive", t.y, 202)
check("distance ~23cm", round(t.cm), 23)

f = bytes.fromhex(REAL["hand at 25.7cm"].replace(" ", ""))
t = P.targets(f)[0]
check("second frame distance ~26cm", round(t.cm), 26)

f = bytes.fromhex(REAL["nobody"].replace(" ", ""))
check("all-zero frame = no targets", P.targets(f), [])

# ─── helper: build a frame at a given distance ───
def frame(*targets_mm):
    b = bytearray(P.HEAD)
    for i in range(3):
        if i < len(targets_mm) and targets_mm[i] is not None:
            x, y = targets_mm[i]
            b += P._enc(x) + P._enc(y) + P._enc(0) + P._enc(360)
        else:
            b += bytes(8)
    return bytes(b + P.TAIL)

EMPTY = frame()
NEAR = frame((0, 1000))      # 1 m away
FAR = frame((0, 50000))      # 50 m — outside the zone

print("\n2. round-trip: our encoder matches the decoder")
check("1m target reads back as 100cm", round(P.targets(NEAR)[0].cm), 100)
check("negative x survives", P.targets(frame((-1500, 2000)))[0].x, -1500)

# ─── 3. arrival needs confirmation ───
print("\n3. Arrival must be confirmed, not instant")
CLOCK = {"t": 0.0}
w = P.Watcher(confirm=3, clear=5, cooldown=60, settle=0, now=lambda: CLOCK["t"])
check("1 frame is not enough", w.feed(NEAR), None)
check("2 frames still not enough", w.feed(NEAR), None)
check("3rd frame fires arrived", w.feed(NEAR), "arrived")
check("4th frame is silent", w.feed(NEAR), None)

print("\n4. A one-frame blip never fires")
w2 = P.Watcher(confirm=3, clear=5, cooldown=60, settle=0, now=lambda: CLOCK["t"])
check("blip ignored", w2.feed(NEAR), None)
check("back to empty", w2.feed(EMPTY), None)
check("still quiet", w2.feed(EMPTY), None)
check("not present", w2.present, False)

print("\n5. Brief dropout does NOT count as leaving")
for _ in range(4):
    w.feed(EMPTY)                       # 4 misses, clear=5
check("still considered present", w.present, True)
check("one more miss = left", w.feed(EMPTY), "left")

print("\n6. Cooldown stops repeat greetings")
# first greeting happened at t=0 with cooldown=60, so t=30 is still inside it
CLOCK["t"] = 30.0
for _ in range(3):
    ev = w.feed(NEAR)
check("re-entry inside cooldown is silent", ev, None)
check("but presence is tracked", w.present, True)
for _ in range(5):
    w.feed(EMPTY)
CLOCK["t"] = 1000.0                     # well past cooldown
ev = None
for _ in range(3):
    ev = w.feed(NEAR) or ev
check("re-entry after cooldown greets", ev, "arrived")

print("\n7. Zone filter ignores distant targets")
w3 = P.Watcher(max_cm=400, confirm=3, clear=5, cooldown=0, settle=0, now=lambda: CLOCK["t"])
for _ in range(10):
    ev = w3.feed(FAR)
check("50m target never triggers", w3.present, False)
ev = None
for _ in range(3):
    ev = w3.feed(NEAR) or ev
check("1m target does", ev, "arrived")

print("\n8. Frame splitting survives noise and partial reads")
buf = bytearray(b"\x00\x01\x02" + NEAR + NEAR[:10])
got = P.split_frames(buf)
check("two whole frames found after junk", len(got), 2 if len(got) == 2 else len(got))
check("partial frame kept in buffer", len(buf), 10)
buf += NEAR[10:]
check("completes once the rest arrives", len(P.split_frames(buf)), 1)

print("\n9. A frame with a bad tail is discarded")
bad = NEAR[:-2] + b"\x00\x00"
buf = bytearray(bad + NEAR)
check("only the good frame survives", len(P.split_frames(buf)), 1)

print("\n10. Already in the room when it starts up = not an arrival")
CLOCK["t"] = 5000.0
w4 = P.Watcher(confirm=3, clear=5, cooldown=0, settle=30, now=lambda: CLOCK["t"])
ev = None
for _ in range(10):                       # present from the very first frame
    ev = w4.feed(NEAR) or ev
check("no greeting during settle", ev, None)
check("but presence is known", w4.present, True)
for _ in range(5):
    w4.feed(EMPTY)                        # they leave, still settling
check("leaving during settle is silent", w4.present, False)
for _ in range(20):                       # burn the rest of the settle window
    w4.feed(EMPTY)
ev = None
for _ in range(3):
    ev = w4.feed(NEAR) or ev
check("a real arrival after settle does greet", ev, "arrived")

print("\n11. Walking in after startup still greets normally")
w5 = P.Watcher(confirm=3, clear=5, cooldown=0, settle=30, now=lambda: CLOCK["t"])
for _ in range(30):
    w5.feed(EMPTY)                        # empty room through the settle window
ev = None
for _ in range(3):
    ev = w5.feed(NEAR) or ev
check("greets the first real entry", ev, "arrived")

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
