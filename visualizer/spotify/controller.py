"""Background Spotify alarms and remote commands with persistent deadlines."""
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import queue
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..settings import write_json
from ..tv import schedule_window
from .api import Spotify, PLAYBACK_BUTTONS, matches_preset
from .settings import load_preset
from .transport import SpotifyError, log


def schedule_key(settings):
    """Stable identity for the configured schedule, independent of list order."""
    slots = sorted({(slot.on.isoformat(), slot.off.isoformat(), tuple(sorted(set(slot.days))))
                    for slot in settings.schedule})
    return json.dumps([settings.timezone, slots], separators=(',', ':'))


class SpotifyController:
    def __init__(self, settings_worker, presets, token, state, device_name,
                 client_factory=Spotify, wall_clock=None, clock=time.monotonic):
        self.settings_worker = settings_worker
        self.presets, self.token, self.path = Path(presets), Path(token), Path(state)
        self.device_name, self.client_factory = device_name, client_factory
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self.clock = clock
        self.stop = threading.Event()
        self.thread = None
        self.client = None
        self.client_settings = None
        self.records = None
        self.max_deadlines = {}
        self.retry_at = {'alarm': 0, 'remote': 0}
        self.operation_end = None
        self.operation_max = None
        self.commands = queue.Queue(maxsize=8)
        self.observed_settings = None
        self.observed_decision = None

    def command(self, button):
        if button not in PLAYBACK_BUTTONS:
            return
        try:
            self.commands.put_nowait((self.clock(), button))
            log('remote', 'button queued', button=button)
        except queue.Full:
            print('Spotify remote: command queue full; command discarded.', flush=True)

    def start(self):
        log('alarm', 'worker starting', presets_file=str(self.presets.resolve()),
            token_file=str(self.token.resolve()), journal=str(self.path.resolve()))
        self.thread = threading.Thread(target=self._run, name='spotify', daemon=True)
        self.thread.start()

    # Spotify's I/O checks this guard between requests, including during startup.
    def is_set(self):
        return self.cancellation_reason() is not None

    def cancellation_reason(self):
        if self.stop.is_set():
            return 'worker shutdown'
        if self.operation_end is not None and self.wall_clock().timestamp() >= self.operation_end:
            return 'schedule window ended'
        if self.operation_max is not None and self.clock() >= self.operation_max:
            return 'maximum playback duration reached'
        return None

    def wait(self, seconds):
        return self.stop.wait(seconds)

    def _load(self):
        if self.records is not None:
            return
        try:
            data = json.loads(self.path.read_text())
            if data.get('version') != 1 or not isinstance(data.get('runs'), list):
                raise ValueError('invalid alarm journal')
            for run in data['runs']:
                if (not isinstance(run, dict) or not isinstance(run.get('id'), str)
                        or run.get('status') not in ('starting','play_requested','playing','stopped')
                        or not isinstance(run.get('window_end'), (int,float))
                        or not isinstance(run.get('window_start'), (int,float))
                        or not isinstance(run.get('device_id'), str)
                        or not isinstance(run.get('preset'), str)
                        or 'schedule_key' in run and not isinstance(run['schedule_key'], str)
                        or any(value is not None and (type(value) not in (int,float) or not math.isfinite(value))
                               for value in (run.get('started_at'), run.get('max_deadline'),
                                             run.get('window_start'), run.get('window_end')))):
                    raise ValueError('invalid alarm run')
            self.records = data['runs'][-20:]
            log('alarm', 'journal loaded', runs=len(self.records),
                unfinished=[dict(preset=r['preset'], status=r['status'], window_end=r['window_end'])
                            for r in self.records if r['status'] != 'stopped'])
        except FileNotFoundError:
            self.records = []
            log('alarm', 'no previous alarm journal')
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise SpotifyError('Alarm journal unreadable; check .cache/spotify-alarm.json before enabling alarms.', 60) from exc

    def _save(self):
        self.records = self.records[-20:]
        write_json(self.path, {'version': 1, 'runs': self.records})

    def _mark(self, run, status):
        run['status'] = status
        self._save()

    def _client(self, settings):
        if not settings.client_id:
            raise SpotifyError('Set spotify.client_id and run scripts/spotify_authorize.py before enabling alarms.', 60)
        if self.client is None or settings != self.client_settings:
            log('device', 'creating API client', by='id' if settings.device_id else 'name',
                target=settings.device_id or settings.device_name or self.device_name)
            self.client = self.client_factory(settings, self.token, self.device_name, stop=self)
            self.client_settings = settings
        return self.client

    def _limit(self, run, now):
        limit = run.get('max_deadline')
        if limit is not None and run['id'] not in self.max_deadlines:
            self.max_deadlines[run['id']] = self.clock()+max(0, limit-now)
        return self.max_deadlines.get(run['id'])

    def step(self, settings, now=None):
        """Reconcile one schedule/deadline. All file and HTTP work stays here."""
        wall = now or self.wall_clock()
        if settings != self.observed_settings:
            log('alarm', 'settings loaded', enabled=settings.alarm.enabled, preset=settings.alarm.preset,
                max_playback_minutes=settings.alarm.max_playback_minutes, timezone=settings.timezone,
                enabled_windows=len(settings.schedule), client_configured=bool(settings.spotify.client_id),
                target=settings.spotify.device_id or settings.spotify.device_name or self.device_name,
                local_time=wall.astimezone(ZoneInfo(settings.timezone)).isoformat())
            self.observed_settings = settings
        self._load()
        self.operation_end = self.operation_max = None
        timestamp = wall.timestamp()
        window = schedule_window(settings, wall) if settings.alarm.enabled else None
        plan = schedule_key(settings)
        run = None
        ignored = 0
        if window:
            start, end = window[0].timestamp(), window[1].timestamp()
            # Match both the schedule identity and its continuous window.
            overlapping = [r for r in self.records if start <= r['window_end'] and end > r['window_start']]
            candidates = [r for r in overlapping if r.get('schedule_key') == plan or
                          'schedule_key' not in r and r['window_start'] == start and r['window_end'] == end]
            ignored = len(overlapping)-len(candidates)
            if candidates:
                run = min(candidates, key=lambda r: r['window_start'])
                changed = 'schedule_key' not in run
                run['schedule_key'] = plan
                if end > run['window_end']:
                    run['window_end'] = end
                    changed = True
                if changed:
                    self._save()
        decision = (window, run['id'] if run else None, run['status'] if run else None, settings.alarm.enabled, plan)
        if decision != self.observed_decision:
            if not settings.alarm.enabled:
                reason = 'disabled; remote playback controls remain available'
            elif not window:
                reason = 'waiting for an enabled schedule window'
            elif run and run['status'] == 'playing':
                reason = 'journal already records playback; not restarting or polling it'
            elif run and run['status'] == 'stopped':
                reason = 'this window already finished; waiting for the next window'
            else:
                reason = 'window eligible for playback'
            log('alarm', 'schedule decision', reason=reason,
                window_start=window[0].isoformat() if window else None,
                window_end=window[1].isoformat() if window else None,
                saved_status=run['status'] if run else None, ignored_previous_schedule_runs=ignored)
            self.observed_decision = decision
        for previous in self.records:
            if previous['status'] == 'stopped':
                continue
            limit = self._limit(previous, timestamp)
            expired = (previous is not run or timestamp >= previous['window_end'] or
                       limit is not None and self.clock() >= limit)
            if expired:
                reason = ('alarm disabled' if not settings.alarm.enabled else
                          'maximum duration reached' if limit is not None and self.clock() >= limit else
                          'schedule ended or changed')
                log('alarm', 'stopping owned run', preset=previous['preset'], device=previous['device_id'],
                    saved_status=previous['status'], reason=reason)
                self.operation_end = self.operation_max = None
                if previous['status'] != 'starting':
                    self._client(settings.spotify).stop_playback(previous['device_id'])
                self._mark(previous, 'stopped')
                log('alarm', 'stopped', preset=previous['preset'], reason=reason)
        if not window or run is not None and run['status'] in ('stopped', 'playing'):
            return  # No polling or preset reads after confirmation/completion.
        client = self._client(settings.spotify)
        preset = load_preset(self.presets, settings.alarm.preset)
        log('alarm', 'preset validated', preset=preset.name, uri=preset.uri or 'resume',
            saved_status=run['status'] if run else None)
        if run is None:
            device = client.find_device()
            run = dict(id=window[0].isoformat()+'/'+uuid4().hex, schedule_key=plan,
                       window_start=window[0].timestamp(), window_end=window[1].timestamp(),
                       device_id=device['id'], preset=preset.name, status='starting', started_at=None, max_deadline=None)
            self.records.append(run)
            self._save()  # Persist ownership before touching playback.
        else:
            device = {'id': run['device_id']}
        self.operation_end = run['window_end']
        self.operation_max = self._limit(run, timestamp)
        if run['status'] == 'play_requested':
            log('alarm', 'reconciling an unconfirmed play request', device=run['device_id'])
            playback = client.playback() or {}
            if matches_preset(playback, run['device_id'], preset):
                client.finish_preset(run['device_id'], preset, playback)
                self._mark(run, 'playing')
                log('alarm', 'existing playback confirmed; no second play request', device=run['device_id'])
                return
        minutes = settings.alarm.max_playback_minutes
        if minutes is None:
            minutes = preset.max_playback_minutes
        operation_start = self.clock()

        def before_play():
            if run['started_at'] is None:
                # Retries and restarts retain the original playback budget.
                run['started_at'] = timestamp+(self.clock()-operation_start)
                if minutes:
                    run['max_deadline'] = run['started_at']+minutes*60
                    self.max_deadlines[run['id']] = self.clock()+minutes*60
            self.operation_max = self._limit(run, timestamp)
            self._mark(run, 'play_requested')
            log('alarm', 'play request journaled', preset=run['preset'],
                window_end=run['window_end'], max_deadline=run['max_deadline'])

        client.start(device, preset, before_play=before_play)
        self._mark(run, 'playing')
        deadline = min(run['window_end'], run.get('max_deadline') or run['window_end'])
        log('alarm', 'playing', preset=run['preset'],
            stops_by=datetime.fromtimestamp(deadline, ZoneInfo(settings.timezone)).isoformat())

    def remote_step(self, settings):
        while not self.stop.is_set():
            try:
                pressed_at, button = self.commands.get_nowait()
            except queue.Empty:
                return
            if self.clock()-pressed_at <= 5:
                self.operation_end = self.operation_max = None
                self._client(settings.spotify).control(button)
                log('remote', 'button completed', button=button)
                return
            log('remote', 'expired button discarded', button=button, age_seconds=round(self.clock()-pressed_at, 1))

    def _run(self):
        while not self.stop.is_set():
            if self.settings_worker.ready.is_set():
                settings = self.settings_worker.snapshot()
                # Remote commands also work without an enabled alarm, and a
                # malformed preset cannot disable ordinary playback controls.
                for kind, action in (('remote', self.remote_step), ('alarm', self.step)):
                    if self.stop.is_set() or self.clock() < self.retry_at[kind]:
                        continue
                    try:
                        action(settings)
                    except (SpotifyError, OSError, ValueError, TypeError, KeyError) as exc:
                        # Never print tokens, headers, callback codes or API bodies.
                        message = str(exc) if isinstance(exc, (SpotifyError, ValueError)) else type(exc).__name__
                        delay = getattr(exc, 'retry_after', 15)
                        log(kind, 'operation failed; retry scheduled', error=message,
                            retry_in_seconds=delay, shared_api_backoff=isinstance(exc, SpotifyError))
                        retry = self.clock()+delay
                        self.retry_at[kind] = retry
                        if isinstance(exc, SpotifyError):
                            # Share HTTP/auth backoff, including Retry-After.
                            self.retry_at['remote'] = self.retry_at['alarm'] = retry
            self.stop.wait(.25)

    def close(self):
        log('alarm', 'worker stopping; playback ownership remains in journal')
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=1)
