#!/usr/bin/python3
"""Standalone LIBRESPOT_ONEVENT hook; install in /usr/local/bin."""
import json
import os
import socket
import sys
import time

DEFAULT_SOCKET = "/run/spotify-vis/lyrics.sock"
FIELDS = ("PLAYER_EVENT", "TRACK_ID", "ITEM_TYPE", "NAME", "ARTISTS", "ALBUM",
          "DURATION_MS", "POSITION_MS")
EVENTS = {"track_changed", "playing", "paused", "seeked", "position_correction",
          "position_changed", "loading", "stopped", "end_of_track", "unavailable",
          "session_disconnected", "session_connected"}


def forward_event(environ=None, path=None):
    """Best-effort datagram only; this must never hold up librespot's hooks."""
    env = os.environ if environ is None else environ
    if env.get("PLAYER_EVENT") not in EVENTS:
        return False
    event = {key: env[key] for key in FIELDS if key in env}
    event["at"] = time.monotonic()
    data = json.dumps(event, ensure_ascii=False).encode("utf-8")
    if len(data) > 60000:
        print("Lyrics hook: event too large to forward.", file=sys.stderr, flush=True)
        return False
    destination = str(path or env.get("SPOTIFY_VIS_LYRICS_SOCKET", DEFAULT_SOCKET))
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.settimeout(.05)
            client.sendto(data, destination)
        if env.get("PLAYER_EVENT") == "track_changed":
            print(f"Lyrics hook: forwarded track_changed to {destination}", file=sys.stderr, flush=True)
        return True
    except OSError as exc:
        print(f"Lyrics hook: cannot deliver {env.get('PLAYER_EVENT')} to {destination}: {exc}",
              file=sys.stderr, flush=True)
        return False


if __name__ == "__main__":
    forward_event()
