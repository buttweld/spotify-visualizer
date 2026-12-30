"""TV schedule settings and power policy, independent of CEC and KMS I/O."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, time as wall_time
from pathlib import Path
import threading
from zoneinfo import ZoneInfo

from .state import Mode
from .settings import read_config
from .spotify.settings import SpotifySettings, AlarmSettings, parse_settings

DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


@dataclass(frozen=True)
class Schedule:
    on: wall_time
    off: wall_time
    days: tuple = tuple(range(7))


@dataclass(frozen=True)
class TVSettings:
    idle_timeout: float = 1800
    timezone: str = 'Europe/Berlin'
    schedule: tuple = ()
    spotify: SpotifySettings = SpotifySettings()
    alarm: AlarmSettings = AlarmSettings()


def load_settings(path):
    data = read_config(path)
    if not isinstance(data, dict) or not isinstance(data.get('tv', {}), dict):
        raise ValueError('tv must be an object')
    tv = data.get('tv', {})
    minutes = tv.get('idle_timeout_minutes', 30)
    if type(minutes) not in (int, float) or not 0 <= minutes <= 10080:
        raise ValueError('tv.idle_timeout_minutes must be 0–10080 (0 disables)')
    timezone = tv.get('timezone', 'Europe/Berlin')
    ZoneInfo(timezone)
    slots = tv.get('schedule', [])
    if not isinstance(slots, list):
        raise ValueError('tv.schedule must be a list')
    schedule = []
    for slot in slots:
        if not isinstance(slot, dict) or type(slot.get('enabled', True)) is not bool:
            raise ValueError('Each tv.schedule entry must be an object with a boolean enabled flag')
        if not slot.get('enabled', True):
            continue
        times = []
        for field in ('on', 'off'):
            value = slot.get(field)
            if not isinstance(value, str) or len(value) != 5 or value[2] != ':':
                raise ValueError(f'tv.schedule.{field} must be HH:MM')
            times.append(wall_time.fromisoformat(value))
        days = slot.get('days', list(DAYS))
        if not isinstance(days, list) or not days or any(day not in DAYS for day in days):
            raise ValueError('Schedule days must contain mon, tue, wed, thu, fri, sat or sun')
        if times[0] == times[1]:
            raise ValueError('Schedule on and off times must differ')
        schedule.append(Schedule(*times, tuple(DAYS.index(day) for day in days)))
    spotify, alarm = parse_settings(data)
    return TVSettings(float(minutes)*60, timezone, tuple(schedule), spotify, alarm)


def describe_settings(settings, now):
    """Explain why a configured timetable will (or will not) run next."""
    local = now.astimezone(ZoneInfo(settings.timezone))
    prefix = f'local time {local:%Y-%m-%d %H:%M:%S %Z}; inactivity {settings.idle_timeout/60:g} min; '
    if not settings.schedule:
        return prefix + 'no enabled schedules (set enabled=true to activate a window)'
    active = schedule_window(settings, now)
    if active:
        return prefix + f'schedule active until {active[1]:%Y-%m-%d %H:%M %Z}'
    upcoming = []
    for offset in range(8):
        date = local.date()+timedelta(days=offset)
        for slot in settings.schedule:
            if date.weekday() in slot.days:
                start = datetime.combine(date, slot.on, local.tzinfo)
                if start > local:
                    end = datetime.combine(date+timedelta(days=int(slot.off < slot.on)), slot.off, local.tzinfo)
                    upcoming.append((start, end))
    start, end = min(upcoming)
    return prefix + f'next schedule on {start:%Y-%m-%d %H:%M %Z}, off {end:%Y-%m-%d %H:%M %Z}'


class SettingsWorker:
    """Reload local TV settings even while departures API polling is paused."""
    def __init__(self, path):
        self.path = path
        self.stop = threading.Event()
        self.guard = threading.Lock()
        self.settings = TVSettings()
        self.thread = None
        self.ready = threading.Event()

    def snapshot(self):
        with self.guard:
            return self.settings

    def start(self):
        self.thread = threading.Thread(target=self._run, name='tv-settings', daemon=True)
        self.thread.start()

    def _run(self):
        previous_error = None
        logged = None
        while not self.stop.is_set():
            try:
                settings = load_settings(self.path)
                with self.guard:
                    self.settings = settings
                if logged != (settings, False) or previous_error is not None:
                    print(f'TV settings: loaded {Path(self.path).resolve()}; '
                          f'{describe_settings(settings, datetime.now(timezone.utc))}', flush=True)
                    logged = (settings, False)
                previous_error = None
            except FileNotFoundError:
                with self.guard:
                    self.settings = TVSettings()
                if logged != (self.settings, True):
                    print(f'TV settings: {Path(self.path).resolve()} not found; using defaults; '
                          f'{describe_settings(self.settings, datetime.now(timezone.utc))}', flush=True)
                    logged = (self.settings, True)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                if str(exc) != previous_error:
                    print(f'TV settings: {exc}; keeping previous settings.', flush=True)
                    previous_error = str(exc)
            self.ready.set()
            self.stop.wait(5)

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=1)


def schedule_window(settings, now):
    """Union overlapping windows, including windows crossing local midnight."""
    local = now.astimezone(ZoneInfo(settings.timezone))
    windows = []
    for day_offset in (-1, 0):
        date = local.date() + timedelta(days=day_offset)
        for slot in settings.schedule:
            if date.weekday() not in slot.days:
                continue
            start = datetime.combine(date, slot.on, local.tzinfo)
            end_date = date + timedelta(days=int(slot.off < slot.on))
            end = datetime.combine(end_date, slot.off, local.tzinfo)
            if start <= local < end:
                windows.append((start, end))
    return (min(w[0] for w in windows), max(w[1] for w in windows)) if windows else None


class TVPower:
    def __init__(self, now):
        self.tv_on = None
        self.selected = None
        self.physical = None
        self.last_source = None
        self.last_input = now
        self.playing = False
        self.wake_until = 0
        self.actions = []
        self.window = None
        self.scheduled = False
        self.started_windows = set()
        self._visibility = False
        self.manual_hdmi_off = False
        self.startup_on = True

    @property
    def tv_selected(self):
        return self.tv_on is True and self.selected is True

    @property
    def visible(self):
        return not self.manual_hdmi_off and (self.startup_on or self.wake_until > 0 or self.tv_selected)

    def toggle_hdmi(self, now):
        """Test HDMI suspend/resume without turning off the CEC remote's TV."""
        self.user_input(now)
        self.manual_hdmi_off = not self.manual_hdmi_off
        if self.manual_hdmi_off:
            self.wake_until = 0
        return self.manual_hdmi_off

    def event(self, event, now):
        kind, value = event
        if kind == 'physical':
            if value is None:
                self.selected = False
                self.startup_on = False
            else:
                self.physical = value  # retain the last address through TV standby/HPD loss
        elif kind == 'power':
            was_on = self.tv_on
            self.tv_on = value == 0
            if value in (1, 3):
                self.selected = False
                self.startup_on = False
                if value == 3:
                    self.wake_until = 0
            elif value == 0 and was_on is not True:
                self.resume_source(now)
        elif kind == 'route':
            # Ignore a routing ancestor: it doesn't identify which child is active.
            if self.physical is not None and value != 0xffff:
                prefix = f'{value:04x}'.rstrip('0')
                if value != self.physical and prefix and f'{self.physical:04x}'.startswith(prefix):
                    return
                was_selected = self.selected
                self.last_source = value
                self.selected = value == self.physical
                self.startup_on = False
                if self.selected:
                    self.tv_on = True
                    self.wake_until = 0
                    if was_selected is not True:
                        self.manual_hdmi_off = False
                        self.last_input = now
        elif kind == 'selection':
            if value != self.physical:
                self.wake_until = 0
            else:
                self.manual_hdmi_off = False
        elif kind == 'source_on':
            self.tv_on = True
            self.resume_source(now)
        elif kind == 'standby':
            self.startup_on = False
            self.tv_on = False
            self.selected = False
            self.wake_until = 0

    def resume_source(self, now):
        """TCL can power back on without announcing the same source again."""
        self.last_input = now
        if self.physical is not None and self.last_source == self.physical:
            self.selected = True
            self.manual_hdmi_off = False
            self.startup_on = False
            self.wake_until = 0

    def user_input(self, now):
        self.last_input = now
        if self.tv_on is True:
            self.selected = True
            self.last_source = self.physical

    def wake(self, now, reason):
        self.manual_hdmi_off = False
        if self.tv_on is True and self.selected is True:
            self.last_input = now
            return
        self.wake_until = now + 60
        self.last_input = now
        self.actions.append(('wake', reason))

    def standby(self, reason):
        self.startup_on = False
        self.tv_on = False
        self.selected = False
        self.wake_until = 0
        self.scheduled = False
        self.actions.append(('standby', reason))

    def tick(self, now, wall_now, mode, playing, settings, egg=False):
        self.actions = []
        started = playing and not self.playing
        self.playing = playing
        if self.wake_until and now >= self.wake_until:
            self.wake_until = 0
        window = schedule_window(settings, wall_now)
        token = window[0].isoformat() if window else None
        new_window = window and token not in self.started_windows and (self.window is None or window[0] > self.window[1])
        if token:
            self.started_windows.add(token)
            oldest = (wall_now.astimezone(ZoneInfo(settings.timezone)).date()-timedelta(days=7)).isoformat()
            self.started_windows = {item for item in self.started_windows if item[:10] >= oldest}
        if new_window:
            self.scheduled = True
            if not playing or settings.alarm.enabled:
                self.actions.append(('departures', 'schedule'))
                self.wake(now, 'schedule')
        if not window and self.scheduled:
            # Never power down another input or interrupt Spotify playback.
            if (self.visible or self.tv_selected) and not playing:
                self.standby('schedule ended')
            elif not playing:
                self.scheduled = False
        self.window = window
        if started:
            if not self.visible or self.tv_on is not True:
                # Alarm audio may arrive before the TV reports that its
                # scheduled wake completed. Keep the requested timetable.
                if not (window and settings.alarm.enabled and self.scheduled):
                    self.actions.append(('spectrum', 'Spotify started'))
                self.wake(now, 'Spotify started')
            self.last_input = now
        if playing or egg:
            self.last_input = now
        if ((self.visible or self.tv_selected) and settings.idle_timeout > 0 and not playing and not egg
                and mode in (Mode.IDLE, Mode.PHOTOS, Mode.DEPARTURES, Mode.ALBUMS)
                and now-self.last_input >= settings.idle_timeout):
            self.standby('inactivity')
        if self.visible and not self._visibility:
            self.last_input = now
        self._visibility = self.visible
        return tuple(self.actions)
