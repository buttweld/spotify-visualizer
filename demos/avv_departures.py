#!/usr/bin/env python3
"""AVV Augsburg EFA departure board — no API key or third-party packages.

Examples (WSL / Python 3.9+):
    python3 avv_departures.py
    python3 avv_departures.py --stop 'Augsburg Rathausplatz' --limit 12
    python3 avv_departures.py --watch 60 --tram-only
    python3 avv_departures.py --debug

Uses a public-facing EFA endpoint. Not an officially guaranteed API;
availability and response formats may change.
"""

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from visualizer.departures.api import DEFAULT_BASE, TIMEZONE, find_stop, get_departures


def display(stop, departures, tram_only=False):
    now = datetime.now(TIMEZONE)
    print(f"\nAVV departures — {stop} | {now:%d.%m.%Y %H:%M:%S} (Europe/Berlin)")
    print(f"{'Line':<7} {'Destination':<32} {'Departs':<8} {'In':>7} {'Delay':>7}  Status")
    print("-" * 83)
    if tram_only:
        departures = [d for d in departures if d["mot"] == "4"]
    departures.sort(key=lambda d: d["when"])
    if not departures:
        print("No matching departures returned. Try without --tram-only or use --debug.")
    for d in departures:
        minutes = (d["when"] - now).total_seconds() / 60
        countdown = "now" if -1 <= minutes < 1 else f"{max(0, int(minutes + 0.999))} min"
        delay = f"{d['delay_min']:+d} min" if d["delay_min"] is not None else "-"
        status = "RT" if d["realtime"] else "scheduled"
        print(f"{d['line']:<7.7} {d['direction']:<32.32} {d['when']:%H:%M:%S} {countdown:>7} {delay:>7}  {status}")
    print("RT = estimated departure time; scheduled = no real-time estimate available")


def main():
    p = argparse.ArgumentParser(description="Augsburg AVV EFA departures; no API key required")
    p.add_argument("--stop", default="Augsburg Rathausplatz", help="Stop name (default: Augsburg Rathausplatz)")
    p.add_argument("--stop-id", help="Use an EFA stop ID directly, skipping stop search")
    p.add_argument("--base", default=DEFAULT_BASE, help="EFA base URL")
    p.add_argument("--limit", type=int, default=12, help="Maximum departures requested (default: 12)")
    p.add_argument("--watch", type=int, metavar="SECONDS", help="Refresh repeatedly (minimum: 30 s)")
    p.add_argument("--tram-only", action="store_true", help="Only EFA mode 4 (tram)")
    p.add_argument("--debug", action="store_true", help="Print request URLs and response structure")
    args = p.parse_args()
    if args.limit < 1 or args.limit > 100:
        p.error("--limit must be between 1 and 100")
    if args.watch is not None and args.watch < 30:
        p.error("--watch must be at least 30 seconds")
    try:
        sid, name = (args.stop_id, args.stop) if args.stop_id else find_stop(args.base, args.stop, args.debug)
        print(f"Stop: {name} (EFA ID: {sid})")
        while True:
            try:
                departures = get_departures(args.base, sid, args.limit, args.debug)
                display(name, departures, args.tram_only)
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                if args.debug:
                    print("Alternative EFA base: https://efa.avv-augsburg.de/avv/", file=sys.stderr)
                if args.watch is None:
                    return 1
            if args.watch is None:
                return 0
            time.sleep(args.watch)
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        print("Try: --stop Rathausplatz --debug", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
