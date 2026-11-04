"""Monotonic playback state for librespot event fields."""
from dataclasses import dataclass
import math

EVENTS = {"track_changed", "playing", "paused", "seeked", "position_correction",
          "position_changed", "loading", "stopped", "end_of_track", "unavailable",
          "session_disconnected", "session_connected"}


@dataclass(frozen=True)
class Track:
    id: str
    title: str
    artist: str
    album: str
    duration_ms: int


class Playback:
    def __init__(self):
        self.track = None
        self.generation = 0
        self.anchor = 0.0
        self.position_ms = 0
        self.playing = False
        self.positioned = False
        self.last_event = 0.0
        self.loading_id = None
        self.playback_id = None

    def clear(self):
        self.track = None
        self.playing = False
        self.positioned = False
        self.position_ms = 0
        self.loading_id = None
        self.playback_id = None
        self.generation += 1

    def apply(self, event, now):
        """Validate before mutating; return True when metadata needs a lookup."""
        if not isinstance(event, dict):
            return False
        kind = event.get("PLAYER_EVENT")
        if not isinstance(kind, str) or kind not in EVENTS:
            return False
        try:
            at = float(event["at"])
            if not math.isfinite(at) or at < self.last_event or at > now + 1:
                return False
            if kind == "track_changed":
                values = [event.get(key, "") for key in ("TRACK_ID", "NAME", "ARTISTS", "ALBUM")]
                if not all(isinstance(value, str) for value in values):
                    return False
                track_id, title, artists, album = values
                duration = int(event.get("DURATION_MS", 0))
                artist = next((a.strip() for a in artists.splitlines() if a.strip()), "")
                item_type = event.get("ITEM_TYPE", "Track")
                if not isinstance(item_type, str):
                    return False
                loading_id = self.loading_id
                self.clear()
                if (item_type.lower() == "track"
                        and track_id and title.strip() and artist and duration > 0):
                    self.track = Track(track_id, title.strip(), artist, album.strip(), duration)
                    # Metadata may describe a different Spotify ID from the
                    # one requested by the player (e.g. another album version).
                    self.playback_id = loading_id
                self.anchor = at
                self.last_event = at
                return self.track is not None
            if kind in ("session_connected", "session_disconnected", "loading"):
                self.clear()
                if kind == "loading":
                    track_id = event.get("TRACK_ID")
                    if isinstance(track_id, str) and track_id:
                        self.loading_id = track_id
            elif self.track:
                track_id = event.get("TRACK_ID")
                valid_id = isinstance(track_id, str) and bool(track_id)
                # Gapless playback can omit Loading. Ordered librespot hooks
                # then identify the runtime ID with the first Playing/Paused.
                bind = (valid_id and self.playback_id is None and kind in ("playing", "paused"))
                if valid_id and (track_id in (self.track.id, self.playback_id) or bind):
                    if kind in ("stopped", "end_of_track", "unavailable"):
                        self.clear()
                    else:
                        position = int(event["POSITION_MS"])
                        if bind:
                            self.playback_id = track_id
                        self.position_ms = min(self.track.duration_ms, max(0, position))
                        self.positioned = True
                        self.anchor = at
                        if kind in ("playing", "paused"):
                            self.playing = kind == "playing"
            self.last_event = at
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            return False
        return False

    def position(self, now):
        elapsed = max(0, now - self.anchor) * 1000 if self.playing else 0
        duration = self.track.duration_ms if self.track else 0
        return min(duration, self.position_ms + elapsed)
