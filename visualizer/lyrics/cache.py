"""Unbounded, atomic, versioned LRCLIB response cache."""
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import tempfile
import os
import time

from .api import valid_record
from .lrc import parse_lrc


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".lyrics-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


class DelaySettings:
    """Calibration belongs to the Spotify song, independently of LRCLIB data."""
    def __init__(self, directory):
        self.directory = Path(directory) / "delays"

    def path(self, track_id):
        key = hashlib.sha256(track_id.encode("utf-8")).hexdigest()
        return self.directory / f"{key}.json"

    def get(self, track_id, default):
        try:
            saved = json.loads(self.path(track_id).read_text(encoding="utf-8"))
            if (isinstance(saved, dict) and saved.get("version") == 1
                    and saved.get("track_id") == track_id and type(saved.get("delay_ms")) is int):
                return saved["delay_ms"]
            raise ValueError("Invalid delay setting")
        except FileNotFoundError:
            return default
        except (OSError, ValueError, TypeError):
            print(f"Lyrics: saved delay unavailable ({track_id}); using configured default.", flush=True)
            return default

    def save(self, track_id, delay_ms):
        atomic_json(self.path(track_id), {"version": 1, "track_id": track_id, "delay_ms": delay_ms})


class LyricsCache:
    def __init__(self, directory, client):
        self.directory, self.client = Path(directory), client

    def path(self, track):
        signature = json.dumps(asdict(track), ensure_ascii=False, sort_keys=True)
        key = hashlib.sha256(signature.encode("utf-8")).hexdigest()
        return self.directory / f"{key}.json"

    def get(self, track):
        path = self.path(track)
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            record = saved["record"]
            if (saved["version"] == 1 and saved["track"] == asdict(track)
                    and (record is None or valid_record(record))):
                lyrics = parse_lrc(record.get("syncedLyrics")) if record and not record["instrumental"] else parse_lrc(None)
                if lyrics.times or time.time() - float(saved["saved_at"]) < 86400:
                    print(f"Lyrics: cache hit ({track.id}); {len(lyrics.times)} timed entries; "
                          f"file {path.resolve()}", flush=True)
                    return lyrics
        except (OSError, ValueError, KeyError, TypeError):
            pass
        print(f"Lyrics: querying LRCLIB ({track.id}).", flush=True)
        record = self.client.get(track)
        lyrics = parse_lrc(record.get("syncedLyrics")) if record and not record["instrumental"] else parse_lrc(None)
        if record is None:
            status = "no matching record (404)"
        elif record["instrumental"]:
            status = "instrumental"
        elif lyrics.times:
            status = f"{len(lyrics.times)} timed entries"
        else:
            status = "no synced lyrics"
        print(f"Lyrics: LRCLIB result ({track.id}): {status}.", flush=True)
        try:
            atomic_json(path, {"version": 1, "track": asdict(track), "saved_at": time.time(),
                               "record": record})
            print(f"Lyrics: cached response at {path.resolve()}", flush=True)
        except OSError:
            print("Lyrics: cache write failed; using fetched lyrics in memory.", flush=True)
        return lyrics
