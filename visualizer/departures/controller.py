"""Background AVV refreshes; no network or disk work in the display/audio loop."""
from dataclasses import dataclass
from datetime import datetime
import re
import threading

from . import api
from .settings import load_stops


def line_key(value):
    return ''.join(value.upper().split())


def transport_kind(departure):
    line = line_key(departure['line'])
    product = line_key(departure.get('product', ''))
    mot = departure.get('mot', '')
    if re.match(r'^(RE|RB|IRE|MEX)\d', line) or product in ('RE', 'RB', 'IRE', 'MEX') or mot == '13':
        return 'regional_train'
    if mot == '1' or re.match(r'^S\d', line):
        return 'suburban_train'
    return {'2': 'metro', '3': 'train', '4': 'tram', '5': 'bus', '6': 'bus',
            '7': 'bus', '8': 'cable_car', '9': 'ferry', '10': 'cable_car',
            '0': 'train', '14': 'train', '15': 'train', '16': 'train'}.get(mot, 'unknown')


def matching_departures(stop, departures, now):
    lines = {line_key(line) for line in stop.lines}
    selected = []
    for departure in departures:
        if departure.get('cancelled') or departure['when'] < now:
            continue
        if lines and line_key(departure['line']) not in lines:
            continue
        kind = transport_kind(departure)
        if stop.transport and kind not in stop.transport and not (
                'train' in stop.transport and kind in ('regional_train', 'suburban_train')):
            continue
        selected.append(departure)
    return sorted(selected, key=lambda d: d['when'])[:stop.entries]


@dataclass(frozen=True)
class Board:
    stop: object
    departures: tuple = ()
    status: str = 'Loading departures…'


class Departures:
    def __init__(self, path, refresh=30, default_entries=4, base=api.DEFAULT_BASE, request_limit=100):
        self.path = path
        self.refresh = max(1, float(refresh))
        self.default_entries = default_entries
        self.base = base
        self.request_limit = max(1, min(1000, int(request_limit)))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._active = threading.Event()
        self._lock = threading.Lock()
        self._boards = ()
        self._error = f'Configure stops in {path}'
        self._updated_at = None
        self._ids = {}
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name='departures', daemon=True)
        self._thread.start()

    def set_active(self, active):
        """Poll only while the board is visible; refresh immediately on return."""
        with self._lock:
            if bool(active) == self._active.is_set():
                return
            if active:
                self._active.set()
            else:
                self._active.clear()
            self._wake.set()

    def request_refresh(self):
        """Wake the single worker; repeated presses coalesce into one request."""
        with self._lock:
            if self._active.is_set():
                self._wake.set()

    def snapshot(self):
        with self._lock:
            return self._boards, self._error, self._updated_at

    def refresh_once(self):
        if self._stop.is_set() or not self._active.is_set():
            return
        try:
            stops = load_stops(self.path, self.default_entries)
        except ValueError as exc:
            with self._lock:
                self._error = str(exc)
            return
        previous, _, _ = self.snapshot()
        old = {board.stop: board for board in previous}
        with self._lock:
            self._boards = tuple(old.get(stop, Board(stop)) for stop in stops)
            self._error = '' if stops else f'Add stops to {self.path}'
        self._ids = {name: sid for name, sid in self._ids.items() if any(s.name == name for s in stops)}
        refreshed = False
        for index, stop in enumerate(stops):
            if self._stop.is_set() or not self._active.is_set():
                return
            try:
                if stop.name not in self._ids:
                    query = stop.name if 'augsburg' in stop.name.casefold() else f'Augsburg {stop.name}'
                    self._ids[stop.name] = api.find_stop(self.base, query)[0]
                if self._stop.is_set() or not self._active.is_set():
                    return
                # Fetch more than the displayed count: apply line/mode filters first.
                rows = api.get_departures(self.base, self._ids[stop.name], max(self.request_limit, stop.entries))
                rows = matching_departures(stop, rows, datetime.now(api.TIMEZONE))
                board = Board(stop, tuple(rows), '')
                refreshed = True
            except (RuntimeError, ValueError, TypeError, KeyError) as exc:
                cached = old.get(stop, Board(stop))
                board = Board(stop, cached.departures, 'Offline — saved times' if cached.departures else 'Departures unavailable')
                print(f'AVV {stop.name}: {exc}', flush=True)
            with self._lock:
                boards = list(self._boards)
                boards[index] = board
                self._boards = tuple(boards)

        if refreshed:
            with self._lock:
                self._updated_at = datetime.now(api.TIMEZONE)

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                if self._stop.is_set():
                    break
                self._wake.clear()
                active = self._active.is_set()
            if active:
                self.refresh_once()
            self._wake.wait(self.refresh if active else None)

    def close(self):
        with self._lock:
            self._stop.set()
            self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
