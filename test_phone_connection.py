import sys, types, subprocess, os
sys.path.insert(0, os.path.expanduser("~/mnt/aethon-pi"))
import phone

ok = fail = 0
def t(label, got, want):
    global ok, fail
    if got == want: ok += 1; print(f"  ok   {label}")
    else: fail += 1; print(f"  FAIL {label}: got {got!r} want {want!r}")

print("[same WiFi check — the thing the user actually asked]")
t("phone .42 vs speaker .18 -> same",   phone.same_network("192.168.1.42", ["192.168.1.18"]), True)
t("phone on 192.168.1 vs speaker 192.168.0 -> different",
                                        phone.same_network("192.168.1.42", ["192.168.0.18"]), False)
t("guest network 10.x vs 192.168.x -> different",
                                        phone.same_network("10.0.0.5", ["192.168.1.18"]), False)
t("speaker on wifi+ethernet, one matches",
                                        phone.same_network("192.168.1.42", ["10.1.1.9","192.168.1.7"]), True)
t("no phone ip -> can't tell",          phone.same_network("", ["192.168.1.7"]), None)
t("no speaker ip -> can't tell",        phone.same_network("192.168.1.42", []), None)

print("\n[avahi mDNS parsing — the Pi's way of finding the moved port]")
sample = (
 "+;wlan0;IPv4;adb-ABC123;_adb-tls-connect._tcp;local\n"
 "=;wlan0;IPv4;adb-ABC123;_adb-tls-connect._tcp;local;phone.local;192.168.1.42;37559;\n"
 "=;wlan0;IPv4;adb-XYZ;_adb-tls-connect._tcp;local;other.local;192.168.1.77;41003;\n")
real = subprocess.run
phone.subprocess.run = lambda *a, **k: types.SimpleNamespace(stdout=sample, returncode=0)
phone.shutil.which = lambda n: "/usr/bin/avahi-browse" if n == "avahi-browse" else None
t("finds both advertised phones", phone.avahi_adb_addresses(),
  ["192.168.1.42:37559", "192.168.1.77:41003"])
phone.shutil.which = lambda n: None
t("no avahi installed -> empty", phone.avahi_adb_addresses(), [])
phone.subprocess.run = real

print("\n[port knocking — finds a moved wireless-debugging port]")
import socket, threading
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(8)
port = srv.getsockname()[1]
threading.Thread(target=lambda: [srv.accept() for _ in range(200)], daemon=True).start()
t("open port is detected",      phone.tcp_open("127.0.0.1", port), True)
found = phone.scan_adb_port("127.0.0.1", lo=port-3, hi=port+3, workers=8, budget=10)
t("scan locates it",            found, f"127.0.0.1:{port}")
t("scan of a dead range -> ''", phone.scan_adb_port("127.0.0.1", lo=1, hi=3, workers=4, budget=3), "")
t("no host -> ''",              phone.scan_adb_port("", budget=1), "")
srv.close()

print("\n[diagnose() picks the ONE real cause]")
def probe(addr, reachable, portopen, state, mine=("192.168.1.18",)):
    p = phone.Phone.__new__(phone.Phone)
    p.adb = "adb"; p.address = addr
    p._device_state = lambda: state
    phone.shutil.which = lambda n: "/usr/bin/adb"
    phone.local_ipv4s = lambda: list(mine)
    phone.host_up = lambda h, timeout=1.0: reachable
    phone.tcp_open = lambda h, pt, to=0.6: portopen
    return p.diagnose()["problem"]

t("never paired",      "never been paired" in probe("", True, True, ""), True)
t("waiting for Allow", "tap Allow" in probe("192.168.1.42:37559", True, True, "unauthorized"), True)
t("different network", "different\nnetworks" in probe("192.168.1.42:37559", False, False, "", mine=("192.168.0.9",)).replace(" ", "\n").replace("\n\n","\n") or "different" in probe("192.168.1.42:37559", False, False, "", mine=("192.168.0.9",)), True)
t("phone left wifi",   "left the WiFi" in probe("192.168.1.42:37559", False, False, ""), True)
t("PORT CHANGED",      "port has changed" in probe("192.168.1.42:37559", True, False, ""), True)
t("adb says offline",  "calls it offline" in probe("192.168.1.42:37559", True, True, "offline"), True)
t("pairing lost",      "not paired any more" in probe("192.168.1.42:37559", True, True, ""), True)

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
