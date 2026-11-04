"""Sequential LRCLIB metadata lookups with bounded requests and backoff."""
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import time

import requests


class LookupError(Exception):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


def retry_seconds(value, default=30):
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = date.timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return default
    return max(0, seconds) if math.isfinite(seconds) else default


def valid_record(record):
    return (isinstance(record, dict)
            and isinstance(record.get("instrumental"), bool)
            and (record.get("syncedLyrics") is None or isinstance(record["syncedLyrics"], str)))


class Lrclib:
    def __init__(self, timeout=5, retry=30, session=None):
        self.timeout, self.retry = timeout, retry
        self.session = session or requests.Session()
        self.next_request = 0.0

    def get(self, track):
        now = time.monotonic()
        if now < self.next_request:
            raise LookupError("Waiting for LRCLIB backoff", self.next_request - now)
        params = {"track_name": track.title, "artist_name": track.artist,
                  "album_name": track.album}
        if 1000 <= track.duration_ms <= 3600000:
            params["duration"] = track.duration_ms / 1000
        try:
            response = self.session.get(
                "https://lrclib.net/api/get", params=params,
                headers={"User-Agent": "SpotifyVisualizer/1.0 (https://github.com/buttweld/spotify-visualizer)"},
                timeout=(self.timeout, self.timeout))
            if response.status_code in (429, 503):
                wait = max(.3, retry_seconds(response.headers.get("Retry-After"), self.retry))
                self.next_request = time.monotonic() + wait
                raise LookupError(f"LRCLIB HTTP {response.status_code}; backing off", wait)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            record = response.json()
            if not valid_record(record):
                raise LookupError("LRCLIB returned an invalid lyrics record", self.retry)
            return record
        except (requests.RequestException, ValueError) as exc:
            raise LookupError("LRCLIB request failed", self.retry) from exc
        finally:
            self.next_request = max(self.next_request, time.monotonic() + .3)

    def close(self):
        self.session.close()
