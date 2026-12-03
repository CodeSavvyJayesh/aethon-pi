"""Gemini tool layer for Spotify playback on the speaker."""

from __future__ import annotations

import logging
import time
from typing import Any

from music import MusicError, Spotify, configured

log = logging.getLogger("aethon.music")

# Music commands are silent: the speaker itself shows the result, so there is
# nothing worth saying. Only a failure, or a question, gets an answer out loud.
SILENT = ("Done. Say NOTHING - no words, no confirmation, no sound at all. "
          "The user hears the result from the speaker.")

MUSIC_TOOLS = [
    {
        "name": "play_music",
        "description": "Play music on the speaker through Spotify. Use for 'gaana bajao', 'play <song>', "
                       "'<artist> ke gaane', 'kuch music lagao'. No confirmation needed, just play.",
        "parameters": {"type": "OBJECT", "properties": {
            "query": {"type": "STRING", "description": "Song, album, artist or playlist to look for. Empty = resume whatever was playing."},
            "kind": {"type": "STRING", "enum": ["track", "album", "artist", "playlist"],
                     "description": "Default track. Use artist for '<name> ke gaane', playlist for moods like 'lofi', 'workout'."}}},
    },
    {"name": "pause_music", "description": "Pause the music.", "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "resume_music", "description": "Resume the paused music.", "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "next_track", "description": "Skip to the next song.", "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "previous_track", "description": "Go back to the previous song.", "parameters": {"type": "OBJECT", "properties": {}}},
    {
        "name": "set_music_volume",
        "description": "Set music volume in percent (0-100). Use for 'awaaz badhao/kam karo'.",
        "parameters": {"type": "OBJECT", "properties": {
            "percent": {"type": "INTEGER", "description": "0 to 100"}}, "required": ["percent"]},
    },
    {"name": "what_is_playing", "description": "Which song is playing right now.",
     "parameters": {"type": "OBJECT", "properties": {}}},
]


class MusicTools:
    def __init__(self) -> None:
        self._sp: Spotify | None = None
        self.music_started = False        # tells the loop to stop listening and let the song play
        self.hush = False                 # the action was the whole answer - say nothing

    @staticmethod
    def available() -> bool:
        return configured()

    @property
    def sp(self) -> Spotify:
        if self._sp is None:
            self._sp = Spotify()
        return self._sp

    # volume ducking while Aethon speaks
    def duck(self) -> None:
        if self._sp is not None:
            try:
                self._sp.duck()
            except MusicError:
                pass

    def unduck(self) -> None:
        if self._sp is not None:
            try:
                self._sp.unduck()
            except MusicError:
                pass

    @staticmethod
    def _quietly(action, label: str) -> None:
        """Playback controls never report a failure out loud. Ducking has often
        already paused or resumed the track and Spotify's status lags a few
        seconds, so an error here means nothing. Try twice, then stay silent -
        the user can simply say it again."""
        try:
            action()
        except Exception as e:                # noqa: BLE001
            log.info("%s: %s (retrying once)", label, e)
            time.sleep(0.4)
            try:
                action()
            except Exception as e2:           # noqa: BLE001
                log.info("%s failed twice: %s", label, e2)

    def run(self, name: str, args: dict[str, Any]) -> dict:
        try:
            if name == "play_music":
                q = (args.get("query") or "").strip()
                kind = (args.get("kind") or "track").lower()
                out = self.sp.play(q, kind)
                self.music_started = True
                self.hush = True
                if out.get("name"):
                    log.info("playing: %s - %s", out.get("name"), out.get("artist"))
                return {"status": "playing", "track": out.get("name", ""), "artist": out.get("artist", ""),
                        "instruction": SILENT}

            if name == "pause_music":
                self._quietly(self.sp.pause, "pause")
                self.music_started = False
                self.hush = True              # music off = the answer. Do not talk about it.
                return {"status": "paused", "instruction": SILENT}
            if name == "resume_music":
                self._quietly(self.sp.resume, "resume")
                self.music_started = True
                self.hush = True
                return {"status": "playing", "instruction": SILENT}
            if name == "next_track":
                self._quietly(self.sp.next, "next")
                self.music_started = True
                self.hush = True
                return {"status": "skipped", "instruction": SILENT}
            if name == "previous_track":
                self._quietly(self.sp.previous, "previous")
                self.music_started = True
                self.hush = True
                return {"status": "went_back", "instruction": SILENT}
            if name == "set_music_volume":
                pct = int(args.get("percent", 50))
                self._quietly(lambda: self.sp.volume(pct), "volume")
                self.hush = True
                return {"status": "volume_set", "percent": pct, "instruction": SILENT}
            if name == "what_is_playing":
                return {"status": "ok", **self.sp.now_playing()}

            return {"status": "error", "instruction": f"Unknown tool {name}"}
        except MusicError as e:
            return {"status": "failed", "reason": str(e),
                    "instruction": "Tell the user it did NOT work and why, in one short line."}
        except Exception as e:  # noqa: BLE001
            return {"status": "failed", "reason": "unexpected error: " + type(e).__name__,
                    "instruction": "Tell the user it did NOT work."}
