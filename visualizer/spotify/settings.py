"""Spotify account options and reusable, validated alarm presets."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from urllib.parse import urlparse

REDIRECT_URI = 'http://127.0.0.1:8888/callback'
SCOPES = 'user-read-playback-state user-modify-playback-state'


def duration(value, name):
    if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or not 0 <= value <= 10080):
        raise ValueError(f'{name} must be 0–10080 minutes or null')
    return value


@dataclass(frozen=True)
class SpotifySettings:
    client_id: str = ''
    redirect_uri: str = REDIRECT_URI
    device_name: str = ''
    device_id: str = ''


@dataclass(frozen=True)
class AlarmSettings:
    enabled: bool = False
    preset: str = 'Resume'
    max_playback_minutes: float = None


@dataclass(frozen=True)
class Preset:
    name: str
    uri: str = None
    shuffle: bool = None
    repeat: str = None
    volume_percent: int = None
    max_playback_minutes: float = None
    position_ms: int = None
    offset: int = None


def parse_settings(data):
    spotify, alarm = data.get('spotify', {}), data.get('alarm', {})
    if not isinstance(spotify, dict) or not isinstance(alarm, dict):
        raise ValueError('spotify and alarm must be objects')
    values = {}
    for key, default in SpotifySettings().__dict__.items():
        value = spotify.get(key, default)
        if not isinstance(value, str):
            raise ValueError(f'spotify.{key} must be text')
        values[key] = value.strip()
    redirect = urlparse(values['redirect_uri'])
    if (redirect.scheme != 'http' or redirect.hostname != '127.0.0.1' or not redirect.port
            or redirect.path != '/callback' or redirect.query or redirect.fragment or redirect.username):
        raise ValueError('spotify.redirect_uri must be http://127.0.0.1:PORT/callback')
    enabled, preset = alarm.get('enabled', False), alarm.get('preset', 'Resume')
    if type(enabled) is not bool or not isinstance(preset, str) or not preset.strip():
        raise ValueError('alarm needs a boolean enabled and a nonempty preset name')
    return SpotifySettings(**values), AlarmSettings(enabled, preset.strip(), duration(alarm.get('max_playback_minutes'), 'alarm.max_playback_minutes'))


def load_preset(path, name):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or not isinstance(data.get('presets'), list):
        raise ValueError('presets.json must contain a presets list')
    entries = [p for p in data['presets'] if isinstance(p, dict) and p.get('name') == name]
    if len(entries) != 1:
        raise ValueError(f'Preset {name!r} must exist exactly once in presets.json')
    item = entries[0]
    uri = item.get('uri')
    if uri is not None and (not isinstance(uri,str) or not re.fullmatch(r'spotify:(track|album|playlist|artist):[A-Za-z0-9]+',uri)):
        raise ValueError(f'Preset {name!r}: use a Spotify track/album/playlist/artist URI, or null to resume')
    shuffle, repeat, volume = item.get('shuffle'), item.get('repeat'), item.get('volume_percent')
    if shuffle is not None and type(shuffle) is not bool:
        raise ValueError('Preset shuffle must be true, false or null')
    if repeat is not None and repeat not in ('off','track','context'):
        raise ValueError('Preset repeat must be off, track, context or null')
    if volume is not None and (type(volume) is not int or not 0 <= volume <= 100):
        raise ValueError('Preset volume_percent must be 0–100 or null')
    position, offset = item.get('position_ms'), item.get('offset')
    if any(v is not None and (type(v) is not int or v < 0) for v in (position, offset)):
        raise ValueError('Preset position_ms and offset must be nonnegative integers')
    if offset is not None and (uri is None or uri.split(':')[1] not in ('album','playlist')):
        raise ValueError('Preset offset is only supported for albums and playlists')
    return Preset(name, uri, shuffle, repeat, volume,
                  duration(item.get('max_playback_minutes'), 'preset.max_playback_minutes'), position, offset)
