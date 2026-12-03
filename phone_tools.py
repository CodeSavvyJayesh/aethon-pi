"""
Gemini tool layer for the phone: declarations, dispatch, and a hard
"the user really said yes" gate in code (not just in the prompt).

Flow for a call:
  find_contact("Aai")            -> matches with ids + last 2 digits only
  call_contact(contact_id="c1")  -> needs_confirmation  (Aethon asks "Aai ko call karun, Sir?")
  user: "haan"                   -> heard through input transcription
  call_contact(contact_id="c1", confirm=true) -> call really started on the phone
"""

from __future__ import annotations

import re
import time
from typing import Any

from phone import Phone, PhoneError, check_dialable, configured, digits, mask

YES = re.compile(r"\b(haan|haa|han|ha|hanji|haanji|yes|yeah|yep|yup|ok|okay|sure|kar do|karo|kardo|"
                 r"bhej do|bhejo|bhejdo|laga do|lagao|lagado|call karo|confirm|confirmed|go ahead|do it|"
                 r"theek hai|thik hai|thik h|chalo|bilkul|zaroor|please|send it|send karo)\b", re.I)
NO = re.compile(r"\b(nahi|nahin|nai|no|nope|mat|cancel|ruko|ruk jao|stop|wait|rehne do|chhodo|"
                r"abhi nahi|rehne de)\b", re.I)

# Live transcription arrives in fragments ("Ye", "s,", "con", "firm"), so the
# same words are checked again with every space removed.
YES_LOOSE = re.compile(r"(haan|haa|yes|yeah|yep|yup|okay|sure|kardo|karo|bhejdo|bhejo|lagado|lagao|"
                       r"confirm|goahead|doit|theekhai|thikhai|bilkul|zaroor|sendit|हाँ|हां|हा|जी|ठीक|करो|भेजो|भेज दो)", re.I)
NO_LOOSE = re.compile(r"(nahi|nahin|nope|cancel|rukjao|ruko|rehnedo|rehnede|abhinahi|नहीं|नही|मत|रहने दो|कैंसल)", re.I)


def said_yes(text: str) -> bool:
    flat = re.sub(r"\s+", "", text or "")
    return bool(YES.search(text or "") or YES_LOOSE.search(flat))


def said_no(text: str) -> bool:
    flat = re.sub(r"\s+", "", text or "")
    return bool(NO.search(text or "") or NO_LOOSE.search(flat))


# Words that carry no meaning of their own in an answer like "haan kar do".
# If nothing but these is left, the user only said yes - they did not ask for
# something new, so it counts as the answer to the question just asked.
FILLER = re.compile(r"\b(haan|haanji|haa|han|hanji|ji|yes|yeah|yep|yup|ya|ok|okay|okey|k|sure|"
                    r"confirm|confirmed|bilkul|zaroor|theek|thik|hai|h|chalo|kar|karo|kardo|do|"
                    r"bhej|bhejo|bhejdo|laga|lagao|lagado|send|it|go|ahead|doit|please|abhi|now|"
                    r"sir|aethon|jarvis|thanks|thank|you)\b", re.I)
FILLER_DEV = re.compile(r"(हाँ|हां|हा|जी|ठीक|है|करो|कर|दो|भेजो|भेज|लगाओ|अभी|चलो|सर|प्लीज)")


def only_filler(text: str) -> bool:
    """Nothing of substance in it - just "ok", "sir", "thank you" and the like."""
    rest = FILLER_DEV.sub(" ", FILLER.sub(" ", text or ""))
    return re.sub(r"[^a-zऀ-ॿ]+", "", rest.lower()) == ""


def only_yes(text: str) -> bool:
    """True when the whole utterance is just an agreement - "haan", "yes confirm",
    "haan kar do" - and not a fresh request like "Aai ko call karo"."""
    if not text or not said_yes(text) or said_no(text):
        return False
    return only_filler(text)


PHONE_TOOLS = [
    {
        "name": "find_contact",
        "description": "Look up a person in the user's phone contacts by name. Always use this before calling "
                       "or messaging someone by name. Returns matches with an id and the last 2 digits only.",
        "parameters": {"type": "OBJECT", "properties": {
            "name": {"type": "STRING", "description": "Name as the user said it, e.g. 'Aai', 'Rahul'"}},
            "required": ["name"]},
    },
    {
        "name": "call_contact",
        "description": "Start a normal phone call on the user's phone. First call WITHOUT confirm to get "
                       "needs_confirmation, ask the user out loud, and only after they say yes call again "
                       "with confirm=true. Use contact_id from find_contact, or number if the user dictated digits.",
        "parameters": {"type": "OBJECT", "properties": {
            "contact_id": {"type": "STRING"},
            "number": {"type": "STRING", "description": "Only when the user spoke the digits themselves"},
            "confirm": {"type": "BOOLEAN"}}},
    },
    {
        "name": "send_message",
        "description": "Send a WhatsApp or SMS message from the user's phone. First call WITHOUT confirm, read "
                       "the message back and ask the user; only after they say yes call again with confirm=true "
                       "and exactly the same text.",
        "parameters": {"type": "OBJECT", "properties": {
            "contact_id": {"type": "STRING"},
            "number": {"type": "STRING"},
            "text": {"type": "STRING", "description": "The exact message to send"},
            "app": {"type": "STRING", "enum": ["whatsapp", "sms"], "description": "Default whatsapp"},
            "confirm": {"type": "BOOLEAN"}},
            "required": ["text"]},
    },
    {
        "name": "end_call",
        "description": "Hang up the current phone call.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "phone_status",
        "description": "Check whether the user's phone is connected and whether it is on a call.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]


class PhoneTools:
    """One per conversation – contact ids and pending confirmations die with it."""

    def __init__(self) -> None:
        self.phone = Phone()
        self.contacts: dict[str, dict] = {}   # id -> {"name", "number"} (memory only)
        self.pending: dict | None = None
        self.heard_since: str = ""            # what the user said after the question was asked
        self.call_started = False
        self.recent: list[tuple[float, str]] = []   # user speech fragments, last few seconds
        self.last_yes: float = 0.0                  # when the user last plainly agreed

    @staticmethod
    def available() -> bool:
        return configured()

    # called by the conversation loop with every bit of Aethon's speech
    def spoke(self) -> None:
        if self.pending is not None:
            self.pending["asked"] = True
        # Aethon is talking, so the user's next words are a fresh sentence -
        # but an answer they already gave still stands.
        self.recent = []

    # called by the conversation loop with every bit of user speech. Live
    # transcription arrives in pieces, so the last few seconds are kept together
    # and judged as one sentence.
    def heard(self, text: str) -> None:
        if self.pending is not None and self.pending.get("asked"):
            self.heard_since += " " + text
        now = time.monotonic()
        self.recent = [(t, x) for t, x in self.recent if now - t <= 12]
        self.recent.append((now, text or ""))
        tail = " ".join(x for _, x in self.recent).strip()
        if only_yes(tail):
            self.last_yes = now               # a plain "haan" - remember it
        elif tail and (said_no(tail) or not only_filler(tail)):
            self.last_yes = 0.0               # a new sentence: the old yes is spent

    def _answered_yes_already(self) -> bool:
        """The model asked the question itself and the user already agreed, so
        Aethon must not ask a second time."""
        return bool(self.last_yes) and (time.monotonic() - self.last_yes) <= 90

    def _target(self, args: dict) -> tuple[str, str]:
        cid = (args.get("contact_id") or "").strip()
        if cid:
            c = self.contacts.get(cid)
            if not c:
                raise PhoneError("Unknown contact – look the person up again with find_contact.")
            check_dialable(c["number"])
            return c["name"], c["number"]
        num = digits(args.get("number") or "")
        if num:
            return "that number", check_dialable(num)
        raise PhoneError("Tell me who – a contact name or a number.")

    def _gate(self, kind: str, name: str, number: str, text: str, confirm: bool) -> dict | None:
        """None = go ahead. Otherwise a reply telling the model to ask / wait."""
        key = (kind, digits(number), text)
        same = self.pending is not None and self.pending["key"] == key
        asked = same and self.pending.get("asked")
        if asked and said_no(self.heard_since):
            self.pending = None
            self.last_yes = 0.0
            return {"status": "cancelled", "instruction": "The user said no. Say it's cancelled, nothing was done."}

        # ONE question only. The user's spoken yes is what authorises it - either
        # the answer to the question this gate asked for, or the answer to the
        # question the model already asked on its own before calling the tool.
        yes_now = bool(asked and said_yes(self.heard_since) and not said_no(self.heard_since))
        if not yes_now and self._answered_yes_already():
            yes_now = True

        if not yes_now:
            if not same:
                self.pending = {"key": key, "at": time.monotonic(), "asked": False}
                self.heard_since = ""
            what = f"call {name}" if kind == "call" else f"send this {kind} to {name}: \"{text}\""
            return {"status": "needs_confirmation",
                    "instruction": f"Ask ONE short question out loud: should you {what} (number ending "
                                   f"{mask(number)})? Ask it only once, never twice. Then stop talking and "
                                   "wait. When the user says yes, call this tool again with confirm=true "
                                   "and do not ask anything else."}
        if same and time.monotonic() - self.pending["at"] > 90:
            self.pending = None
            self.last_yes = 0.0
            return {"status": "expired", "instruction": "Too much time passed. Ask the user again."}
        self.pending = None
        self.heard_since = ""
        self.last_yes = 0.0                   # that yes is used up, it can't authorise anything else
        self.recent = []
        return None

    def run(self, name: str, args: dict[str, Any]) -> dict:
        try:
            if name == "find_contact":
                found = self.phone.find_contacts(args.get("name", ""))
                out = []
                for c in found:
                    cid = f"c{len(self.contacts) + 1}"
                    self.contacts[cid] = c
                    out.append({"id": cid, "name": c["name"], "number_ends_with": mask(c["number"])})
                if not out:
                    return {"status": "not_found", "instruction": "No contact with that name. Ask the user to repeat the name."}
                return {"status": "ok", "matches": out,
                        "instruction": "If more than one match, ask which one." if len(out) > 1 else ""}

            if name == "call_contact":
                who, number = self._target(args)
                wait = self._gate("call", who, number, "", bool(args.get("confirm")))
                if wait:
                    return wait
                self.phone.call(number)
                self.call_started = True
                return {"status": "call_started",
                        "instruction": f"The phone is now calling {who}. Tell the user in one short line to pick up the phone."}

            if name == "send_message":
                who, number = self._target(args)
                text = (args.get("text") or "").strip()
                if not text:
                    return {"status": "error", "instruction": "Ask the user what the message should say."}
                app = (args.get("app") or "whatsapp").lower()
                app = "sms" if app == "sms" else "whatsapp"
                wait = self._gate(app, who, number, text, bool(args.get("confirm")))
                if wait:
                    return wait
                if app == "sms":
                    self.phone.send_sms(number, text)
                else:
                    self.phone.send_whatsapp(number, text)
                return {"status": "sent", "instruction": f"Tell the user the {app} message to {who} was sent."}

            if name == "end_call":
                self.phone.end_call()
                return {"status": "ok"}

            if name == "phone_status":
                return self.phone.status()

            return {"status": "error", "instruction": f"Unknown tool {name}"}
        except PhoneError as e:
            return {"status": "failed", "reason": str(e),
                    "instruction": "Tell the user it did NOT happen and why, in one short line."}
        except Exception as e:  # noqa: BLE001
            return {"status": "failed", "reason": "unexpected error: " + type(e).__name__,
                    "instruction": "Tell the user it did NOT happen."}
