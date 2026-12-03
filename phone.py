"""
Phone control for the AETHON speaker – calls, SMS and WhatsApp through the
user's own Android phone over wireless ADB (same idea as the desktop app).

Rules this file follows:
  * no phone number is ever hard-coded, stored or logged in full
  * the contact list is never saved or uploaded – one name is looked up in
    the phone at the moment it is needed, and forgotten after the session
  * only the phone's ADB address (ip:port) is saved, in ~/.config/aethon/phone.json
  * a call is reported as started only when Android says the line is off-hook
  * a message is reported as sent only when the send button was pressed and
    the text left the input box
  * emergency / service numbers are refused – dial those by hand
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

log = logging.getLogger("aethon.phone")

CONF = Path(os.environ.get("AETHON_PHONE_CONF", Path.home() / ".config/aethon/phone.json"))
COUNTRY_CODE = os.environ.get("DEFAULT_COUNTRY_CODE", "").strip().lstrip("+")

# numbers the speaker must never dial on its own
EMERGENCY = {
    "100", "101", "102", "103", "104", "108", "112", "1091", "1098", "1930",
    "911", "999", "000", "110", "119", "120", "122", "15", "17", "18",
}


class PhoneError(Exception):
    """Something the user should hear about in plain words."""


# the Send button in the chat screen, across WhatsApp versions
WA_SEND_IDS = ("com.whatsapp:id/send", "com.whatsapp.w4b:id/send", "send",
               "send_btn", "conversation_entry_send", "media_send")


# ── helpers ────────────────────────────────────────────────────────────────
def mask(number: str) -> str:
    d = re.sub(r"\D", "", number or "")
    return f"…{d[-2:]}" if len(d) >= 2 else "…"


def digits(number: str) -> str:
    n = (number or "").strip()
    plus = n.startswith("+")
    d = re.sub(r"\D", "", n)
    return ("+" + d) if plus else d


def check_dialable(number: str) -> str:
    n = digits(number)
    bare = n.lstrip("+")
    if not bare:
        raise PhoneError("That is not a phone number.")
    if bare in EMERGENCY or len(bare) <= 5:
        raise PhoneError("Emergency and service numbers must be dialled by hand on the phone.")
    return n


def intl(number: str) -> str:
    """Digits with country code, for WhatsApp links."""
    n = digits(number)
    if n.startswith("+"):
        return n[1:]
    if n.startswith("00"):
        return n[2:]
    if len(n) == 11 and n.startswith("0") and COUNTRY_CODE:
        return COUNTRY_CODE + n[1:]
    if len(n) == 10 and COUNTRY_CODE:
        return COUNTRY_CODE + n
    if len(n) > 10:
        return n
    raise PhoneError("This contact's number has no country code. Set DEFAULT_COUNTRY_CODE in the settings.")


def load_conf() -> dict:
    try:
        return json.loads(CONF.read_text())
    except Exception:  # noqa: BLE001
        return {}


def save_conf(data: dict) -> None:
    CONF.parent.mkdir(parents=True, exist_ok=True)
    CONF.write_text(json.dumps(data))
    os.chmod(CONF, 0o600)


def configured() -> bool:
    return bool(load_conf().get("address")) and shutil.which("adb") is not None


# ── network helpers (used to say WHY the phone is unreachable) ─────────────
def tcp_open(host: str, port: int, timeout: float = 0.6) -> bool:
    """Is something listening on that port? Cheaper and surer than ping."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
            sk.settimeout(timeout)
            return sk.connect_ex((host, port)) == 0
    except OSError:
        return False


def host_up(host: str, timeout: float = 1.0) -> bool:
    """
    Is the phone on the network at all?

    Android drops pings when the screen is off, so a failed ping means little
    on its own — we also knock on a couple of ports before giving up.
    """
    try:
        rc = subprocess.run(["ping", "-c", "1", "-W", str(int(max(1, timeout))), host],
                            capture_output=True, timeout=timeout + 2).returncode
        if rc == 0:
            return True
    except Exception:                                        # noqa: BLE001
        pass
    return any(tcp_open(host, p, 0.4) for p in (5555, 5037, 80, 443, 62078))


def local_ipv4s() -> list[str]:
    """Every IPv4 this speaker has, so we can compare networks."""
    found: list[str] = []
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True,
                             timeout=5).stdout
        found = [x for x in out.split() if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", x)]
    except Exception:                                        # noqa: BLE001
        pass
    if not found:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
                sk.connect(("8.8.8.8", 80))
                found = [sk.getsockname()[0]]
        except OSError:
            pass
    return found


def same_network(phone_ip: str, mine: list[str] | None = None) -> bool | None:
    """
    True / False / None(=can't tell). Plain /24 comparison — that is what a
    home WiFi actually is, and it answers "are we on the same WiFi?".
    """
    if not phone_ip:
        return None
    mine = mine if mine is not None else local_ipv4s()
    if not mine:
        return None
    head = phone_ip.rsplit(".", 1)[0]
    return any(ip.rsplit(".", 1)[0] == head for ip in mine)


def avahi_adb_addresses() -> list[str]:
    """
    Wireless-debugging endpoints seen over mDNS, via avahi.

    Needed because Debian's packaged adb is usually built WITHOUT mDNS, so
    `adb mdns services` comes back empty on a Pi even when the phone is
    sitting right there advertising itself.
    """
    if not shutil.which("avahi-browse"):
        return []
    try:
        out = subprocess.run(["avahi-browse", "-rpt", "_adb-tls-connect._tcp"],
                             capture_output=True, text=True, timeout=12).stdout
    except Exception:                                        # noqa: BLE001
        return []
    hits = []
    for line in out.splitlines():
        if not line.startswith("="):
            continue
        f = line.split(";")
        if len(f) >= 9 and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", f[7]) and f[8].isdigit():
            hits.append(f"{f[7]}:{f[8]}")
    return hits


def scan_adb_port(host: str, lo: int = 30000, hi: int = 61000,
                  workers: int = 500, budget: float = 30.0) -> str:
    """
    Last resort: find the wireless-debugging port by knocking.

    Android picks a fresh random port every time Wireless debugging is
    toggled, so a saved address goes stale constantly. When mDNS is not
    available this is the only way back in without the user reading the
    port off the phone again.
    """
    if not host:
        return ""
    deadline = time.time() + budget
    hit = ""

    def knock(port: int):
        nonlocal hit
        if hit or time.time() > deadline:
            return
        if tcp_open(host, port, 0.25):
            hit = f"{host}:{port}"

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pool.map(knock, range(lo, hi + 1))
    except Exception:                                        # noqa: BLE001
        return hit
    return hit


# ── ADB ────────────────────────────────────────────────────────────────────
class Phone:
    def __init__(self) -> None:
        self.adb = shutil.which("adb") or "adb"
        self.address = load_conf().get("address", "")

    # low level
    def _run(self, args: list[str], timeout: float = 15) -> str:
        try:
            p = subprocess.run([self.adb, *args], capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise PhoneError("adb is not installed on the speaker (sudo apt install adb).")
        except subprocess.TimeoutExpired:
            raise PhoneError("The phone did not answer in time.")
        return (p.stdout or "") + (p.stderr or "")

    def shell(self, cmd: str, timeout: float = 15) -> str:
        """Run one shell command on the phone. cmd must already be quoted."""
        return self._run(["-s", self.address, "shell", cmd], timeout)

    # connection
    def pair(self, host_port: str, code: str) -> str:
        out = self._run(["pair", host_port, code], timeout=30)
        if "Successfully paired" not in out:
            raise PhoneError("Pairing failed: " + out.strip()[:160])
        return out.strip()

    def connect(self, address: str) -> None:
        if ":" not in address:
            address += ":5555"
        out = self._run(["connect", address], timeout=15)
        if "connected to" not in out:
            raise PhoneError("Could not connect: " + out.strip()[:160])
        self.address = address
        save_conf({"address": address})

    def _online(self) -> bool:
        if not self.address:
            return False
        for line in self._run(["devices"]).splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == self.address:
                return parts[1] == "device"
        return False

    def _device_state(self) -> str:
        """What adb thinks of our address: device / offline / unauthorized / ''."""
        if not self.address:
            return ""
        for line in self._run(["devices"]).splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == self.address:
                return parts[1]
        return ""

    def _discover(self, deep: bool = False) -> str:
        """
        The phone's CURRENT wireless-debugging address.

        Android picks a new random port every time Wireless debugging is
        toggled (and after most reboots), so the saved one goes stale often.
        Three ways to find the new one, cheapest first.
        """
        host = self.address.split(":")[0] if self.address else ""

        # 1. adb's own mDNS — only works if adb was built with it
        out = self._run(["mdns", "services"], timeout=10)
        found = re.findall(r"_adb-tls-connect\._tcp\.?\s+(\d+\.\d+\.\d+\.\d+:\d+)", out)

        # 2. avahi — the usual answer on a Pi, where adb has no mDNS
        if not found:
            found = avahi_adb_addresses()

        if host:
            same = [a for a in found if a.startswith(host + ":")]
            if same:
                return same[0]
        if len(found) == 1:
            return found[0]
        if found:
            return found[0]

        # 3. knock on the ports of the IP we already know
        if deep and host and host_up(host):
            log.info("scanning %s for the wireless-debugging port…", host)
            return scan_adb_port(host)
        return ""

    def diagnose(self) -> dict:
        """
        Why is the phone unreachable? Checks instead of guesses, so the user
        is told the ONE thing that is actually wrong.
        """
        d: dict = {"address": self.address, "adb": bool(shutil.which("adb"))}
        if not d["adb"]:
            d["problem"] = "adb is not installed on the speaker (sudo apt install adb)."
            return d

        state = self._device_state()
        d["state"] = state
        if state == "unauthorized":
            d["problem"] = ("Your phone is connected but still waiting for permission. "
                            "Unlock it — there is an 'Allow wireless debugging' box — tap Allow.")
            return d

        if not self.address:
            d["problem"] = ("This speaker has never been paired with your phone. On the phone open "
                            "Developer options > Wireless debugging > Pair device with pairing code, "
                            "and give me that port and the 6-digit code.")
            return d

        host, _, port = self.address.partition(":")
        mine = local_ipv4s()
        d["speakerIps"] = mine
        d["phoneIp"] = host
        same = same_network(host, mine)
        d["sameNetwork"] = same
        d["phoneReachable"] = host_up(host)
        d["portOpen"] = tcp_open(host, int(port or 5555), 1.0) if port.isdigit() else False

        if not d["phoneReachable"]:
            if same is False:
                d["problem"] = (f"Your phone was last seen at {host}, but this speaker is on "
                                f"{', '.join(mine) or 'another network'}. They are on different "
                                "networks — put both on the same WiFi (and not a guest network).")
            else:
                d["problem"] = (f"I can't reach your phone at {host}. Either it left the WiFi, or the "
                                "router has client isolation on, or the phone changed its IP address.")
            return d

        if not d["portOpen"]:
            d["problem"] = ("Your phone is on the network, but the wireless-debugging port has changed — "
                            "Android picks a new one every time you toggle that switch. Open Wireless "
                            "debugging on the phone and read me the 'IP address & Port' shown there.")
            return d

        if state == "offline":
            d["problem"] = ("The phone is answering but adb calls it offline. Toggle Wireless debugging "
                            "off and on, then pair again.")
            return d

        d["problem"] = ("The port is open but the phone refused the connection — this speaker is probably "
                        "not paired any more. Pair it again from Wireless debugging > Pair device with "
                        "pairing code.")
        return d

    def ensure(self) -> None:
        if self._online():
            return

        # saved address — maybe it just needed a nudge
        if self.address:
            self._run(["connect", self.address], timeout=10)
            if self._online():
                return

        # port probably moved; go find it (deep = knock on ports too)
        for deep in (False, True):
            fresh = self._discover(deep=deep)
            if fresh and fresh != self.address:
                self._run(["connect", fresh], timeout=10)
                was, self.address = self.address, fresh
                if self._online():
                    log.info("phone moved to %s", fresh)
                    save_conf({"address": fresh})
                    return
                self.address = was

        # nothing worked — now say WHY, not just "check your WiFi"
        raise PhoneError(self.diagnose().get(
            "problem", "I can't reach your phone right now."))

    def status(self) -> dict:
        try:
            self.ensure()
        except PhoneError as e:
            out = {"connected": False, "problem": str(e)}
            try:
                out["detail"] = self.diagnose()
            except Exception:                                # noqa: BLE001
                pass
            return out
        model = self.shell("getprop ro.product.model").strip()
        return {"connected": True, "phone": model, "in_call": self.in_call()}

    # contacts – looked up live, never stored
    def find_contacts(self, name: str, limit: int = 5) -> list[dict]:
        self.ensure()
        clean = re.sub(r"[^\w\s.]", "", name, flags=re.UNICODE).strip()
        if not clean:
            return []
        rows = self._query(f"display_name LIKE '%{clean}%'")
        if not rows:
            # spoken spelling differs from the saved one – fuzzy match on names only
            everyone = self._query(None)
            names = {r["name"] for r in everyone}
            close = set(difflib.get_close_matches(clean.lower(), [n.lower() for n in names], n=limit, cutoff=0.6))
            rows = [r for r in everyone if r["name"].lower() in close]
        seen, out = set(), []
        for r in rows:
            key = (r["name"], digits(r["number"])[-10:])
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        exact = [r for r in out if r["name"].lower() == clean.lower()]
        return (exact or out)[:limit]

    def _query(self, where: str | None) -> list[dict]:
        cmd = ("content query --uri content://com.android.contacts/data/phones "
               "--projection display_name:data1")
        if where:
            cmd += " --where " + shlex.quote(where)
        out = self.shell(cmd, timeout=20)
        rows = []
        for line in out.splitlines():
            m = re.search(r"display_name=(.*?), data1=(.*)$", line)
            if m and m.group(2).strip() and m.group(2).strip() != "NULL":
                rows.append({"name": m.group(1).strip(), "number": m.group(2).strip()})
        return rows

    # calls
    def in_call(self) -> bool:
        out = self.shell("dumpsys telephony.registry", timeout=10)
        return any(s in out for s in ("mCallState=2", "mCallState=1"))

    def call(self, number: str) -> None:
        self.ensure()
        n = check_dialable(number)
        if self.in_call():
            raise PhoneError("The phone is already on a call.")
        self.shell("input keyevent KEYCODE_WAKEUP")
        self.shell("am start -a android.intent.action.CALL -d " + shlex.quote("tel:" + n))
        for _ in range(16):                     # up to ~8 s
            time.sleep(0.5)
            if "mCallState=2" in self.shell("dumpsys telephony.registry", timeout=10):
                log.info("call started to %s", mask(n))
                return
        raise PhoneError("The phone did not start the call. It may be locked or asking for permission – check the phone screen.")

    def end_call(self) -> None:
        self.ensure()
        self.shell("input keyevent KEYCODE_ENDCALL")

    # screen – wake it and push a swipe-only lock screen out of the way
    def _wake(self) -> None:
        self.shell("input keyevent KEYCODE_WAKEUP")
        time.sleep(0.4)
        try:
            out = self.shell("dumpsys window | grep -iE 'lockscreen|keyguard' | head -20", timeout=12)
        except PhoneError:
            return
        if re.search(r"(mDreamingLockscreen=true|mShowingLockscreen=true|"
                     r"isStatusBarKeyguard=true|KeyguardOccluded=false.*showing=true)", out):
            self.shell("input swipe 540 1600 540 400")     # no PIN: this opens the phone
            time.sleep(0.8)

    def _locked(self) -> bool:
        try:
            out = self.shell("dumpsys window | grep -iE 'lockscreen' | head -10", timeout=12)
        except PhoneError:
            return False
        return "mDreamingLockscreen=true" in out or "mShowingLockscreen=true" in out

    # messages – open the composer with the text, press the real Send button
    def send_whatsapp(self, number: str, text: str) -> None:
        self.ensure()
        n = check_dialable(number)
        self._wake()
        if self._locked():
            raise PhoneError("The phone is locked. Unlock it once and say it again.")
        quoted = urllib.parse.quote(text)
        # whatsapp:// goes straight into the chat; the web links are fallbacks
        urls = ["whatsapp://send?phone=" + intl(n) + "&text=" + quoted,
                "https://wa.me/" + intl(n) + "?text=" + quoted,
                "https://api.whatsapp.com/send?phone=" + intl(n) + "&text=" + quoted]
        opened = False
        for url in urls:
            for pkg in ("com.whatsapp", "com.whatsapp.w4b"):
                out = self.shell(f"am start -a android.intent.action.VIEW -d {shlex.quote(url)} -p {pkg}")
                if "Error" not in out and "does not exist" not in out and "not found" not in out.lower():
                    opened = True
                    break
            if opened:
                time.sleep(1.5)
                if self._chat_is_open():
                    break
                opened = False
        if not opened:
            raise PhoneError("I couldn't open WhatsApp on the phone. Is WhatsApp installed and the phone unlocked?")
        self._tap_continue()
        self._press_send(text, ids=WA_SEND_IDS)
        log.info("whatsapp sent to %s", mask(n))

    def _chat_is_open(self) -> bool:
        """The chat screen is up when there is a text box or a Send button."""
        root = self._ui()
        if root is None:
            return False
        if self._find_send(root, WA_SEND_IDS) is not None:
            return True
        return any("EditText" in nd.get("class", "") for nd in root.iter("node"))

    def _tap_continue(self) -> None:
        """wa.me sometimes lands on a 'Continue to chat' screen first."""
        root = self._ui()
        if root is None or self._find_send(root, WA_SEND_IDS) is not None:
            return
        for nd in root.iter("node"):
            label = (nd.get("text", "") + " " + nd.get("content-desc", "")).strip().lower()
            if nd.get("clickable") == "true" and re.search(r"\b(continue|continue to chat|chat|ok)\b", label):
                xy = self._center(nd.get("bounds", ""))
                if xy:
                    self.shell(f"input tap {xy[0]} {xy[1]}")
                    time.sleep(1.5)
                return

    def send_sms(self, number: str, text: str) -> None:
        self.ensure()
        n = check_dialable(number)
        self._wake()
        self.shell("am start -a android.intent.action.SENDTO -d " + shlex.quote("sms:" + n)
                   + " --es sms_body " + shlex.quote(text) + " --ez exit_on_sent true")
        self._press_send(text, ids=("send_message_button_icon", "send_message_button", "send_button", "send"))
        log.info("sms sent to %s", mask(n))

    def _ui(self) -> ET.Element | None:
        self.shell("uiautomator dump /sdcard/aethon_ui.xml", timeout=20)
        xml = self._run(["-s", self.address, "exec-out", "cat", "/sdcard/aethon_ui.xml"], timeout=10)
        start = xml.find("<?xml")
        if start < 0:
            return None
        try:
            return ET.fromstring(xml[start:xml.rfind(">") + 1])
        except ET.ParseError:
            return None

    @staticmethod
    def _center(bounds: str) -> tuple[int, int] | None:
        m = re.findall(r"\d+", bounds or "")
        if len(m) != 4:
            return None
        x1, y1, x2, y2 = map(int, m)
        return (x1 + x2) // 2, (y1 + y2) // 2

    def _find_send(self, root: ET.Element, ids: tuple[str, ...]) -> ET.Element | None:
        nodes = list(root.iter("node"))
        for want in ids:
            for nd in nodes:
                rid = nd.get("resource-id", "")
                if rid == want or rid.endswith("/" + want) or rid.endswith(":id/" + want):
                    return nd
        for nd in nodes:
            desc = (nd.get("content-desc", "") + " " + nd.get("text", "")).strip().lower()
            if nd.get("clickable") == "true" and re.match(r"^(send\b|भेज)", desc):
                return nd
        return None

    def _text_box(self, root: ET.Element) -> ET.Element | None:
        for nd in root.iter("node"):
            if "EditText" in nd.get("class", ""):
                return nd
        return None

    def _text_still_there(self, root: ET.Element, text: str) -> bool:
        probe = text.strip()[:20]
        for nd in root.iter("node"):
            if "EditText" in nd.get("class", "") and probe and probe in nd.get("text", ""):
                return True
        return False

    def _press_send(self, text: str, ids: tuple[str, ...]) -> None:
        root = None
        for _ in range(12):                     # wait for the chat screen, up to ~12 s
            time.sleep(1.0)
            root = self._ui()
            if root is not None and self._find_send(root, ids) is not None:
                break
        if root is None:
            raise PhoneError("I couldn't read the phone screen. Unlock the phone and try again.")
        btn = self._find_send(root, ids)
        if btn is not None:
            xy = self._center(btn.get("bounds", ""))
            if not xy:
                raise PhoneError("Couldn't press Send on the phone.")
            self.shell(f"input tap {xy[0]} {xy[1]}")
        else:
            # no button in the dump (some WhatsApp builds hide it): the text box
            # is focused with the message already in it, so Enter sends it
            box = self._text_box(root)
            if box is None:
                raise PhoneError("WhatsApp did not open the chat. Unlock the phone and try again.")
            xy = self._center(box.get("bounds", ""))
            if xy:
                self.shell(f"input tap {xy[0]} {xy[1]}")
                time.sleep(0.4)
            self.shell("input keyevent KEYCODE_ENTER")
        time.sleep(1.5)
        after = self._ui()
        if after is not None and self._text_still_there(after, text):
            self.shell("input keyevent KEYCODE_ENTER")     # one more try
            time.sleep(1.5)
            after = self._ui()
            if after is not None and self._text_still_there(after, text):
                raise PhoneError("The message is typed on the phone but it would not send. Please check the phone.")
        self.shell("input keyevent KEYCODE_HOME")


# ── quick check from the command line ──────────────────────────────────────
def _diag(argv: list[str]) -> int:
    """python3 phone.py --diag            – is the phone reachable and open?
       python3 phone.py --wa <name> <msg> – try one WhatsApp message end to end"""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    p = Phone()
    try:
        p.ensure()
    except PhoneError as e:
        print("phone: NOT reachable\n")
        print("  ->", e, "\n")
        d = p.diagnose()
        same = d.get("sameNetwork")
        print("  adb installed  :", "yes" if d.get("adb") else "NO")
        print("  saved address  :", d.get("address") or "(never paired)")
        print("  speaker IP     :", ", ".join(d.get("speakerIps") or []) or "unknown")
        print("  phone IP       :", d.get("phoneIp") or "unknown")
        print("  same WiFi?     :", "yes" if same else ("NO - different network" if same is False else "can't tell"))
        print("  phone on net?  :", "yes" if d.get("phoneReachable") else "no")
        print("  debug port open:", "yes" if d.get("portOpen") else "no")
        print("  adb says       :", d.get("state") or "(not listed)")
        seen = avahi_adb_addresses()
        print("  seen over mDNS :", ", ".join(seen) if seen else
              "nothing (install avahi-utils, or adb has no mDNS support)")
        return 1
    print("phone:", p.shell("getprop ro.product.model").strip(), "at", p.address)
    p._wake()
    print("locked:", p._locked())
    wa = p.shell("pm list packages | grep -i whatsapp").strip()
    print("whatsapp:", wa or "NOT INSTALLED")
    if len(argv) >= 3 and argv[0] == "--wa":
        who, msg = argv[1], " ".join(argv[2:])
        found = p.find_contacts(who)
        if not found:
            print("no contact called", who)
            return 1
        c = found[0]
        print("sending to", c["name"], mask(c["number"]))
        try:
            p.send_whatsapp(c["number"], msg)
            print("SENT")
        except PhoneError as e:
            print("FAILED:", e)
            root = p._ui()
            if root is not None:
                print("screen has:", ", ".join(sorted({nd.get("resource-id", "").split("/")[-1]
                                                       for nd in root.iter("node")
                                                       if nd.get("resource-id")})[:25]))
            return 1
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_diag(sys.argv[1:]))
