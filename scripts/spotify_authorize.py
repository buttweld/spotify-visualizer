#!/usr/bin/env python3
"""Authorize Spotify playback for the alarm without a client secret."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from visualizer.config import USER_CONFIG, SPOTIFY_TOKEN
from visualizer.spotify.auth import authorize
from visualizer.spotify.transport import SpotifyError
from visualizer.tv import load_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=USER_CONFIG)
    parser.add_argument('--token', type=Path, default=SPOTIFY_TOKEN)
    args = parser.parse_args()
    try:
        authorize(load_settings(args.config).spotify, args.token)
    except (OSError, ValueError, KeyError, SpotifyError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
