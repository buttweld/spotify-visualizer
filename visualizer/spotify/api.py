"""Bounded Spotify player requests, always targeting the configured Pi."""
import time

import requests

from .auth import Tokens
from .settings import Preset
from .transport import PlaybackRestricted, SpotifyError, log, request, response_json, retry_after

API = 'https://api.spotify.com/v1'
PLAYBACK_BUTTONS = frozenset(('play', 'pause', 'stop', 'rewind', 'fast-forward'))


def matches_preset(state, target, preset):
    """A playing old song is not confirmation that a new preset loaded."""
    state = state or {}
    if (state.get('device') or {}).get('id') != target or not state.get('is_playing'):
        return False
    if not preset.uri:
        return True
    if preset.uri.startswith('spotify:track:'):
        item = state.get('item') or {}
        return preset.uri in (item.get('uri'), (item.get('linked_from') or {}).get('uri'))
    return (state.get('context') or {}).get('uri') == preset.uri


class Spotify:
    def __init__(self, settings, token_path, default_device_name, stop=None, session=None):
        self.settings = settings
        self.default_device_name = default_device_name
        self.session = session or requests.Session()
        self.tokens = Tokens(settings, token_path, self.session)
        self.stop = stop
        self.last_devices = None
        self.last_playback = object()

    def check(self):
        if self.stop is not None and self.stop.is_set():
            reason = self.stop.cancellation_reason() if callable(getattr(self.stop, 'cancellation_reason', None)) else 'worker shutdown or alarm deadline'
            raise SpotifyError(f'Spotify operation cancelled: {reason}.')

    def request(self, method, path, **kwargs):
        self.check()
        target = (kwargs.get('params') or {}).get('device_id')
        if target is None:
            target = next(iter((kwargs.get('json') or {}).get('device_ids', [])), None)
        for attempt in range(2):
            token = self.tokens.access_token(force=bool(attempt))
            self.check()  # Refresh may have taken us past the alarm deadline.
            saved = self.tokens.value if isinstance(self.tokens.value, dict) else {}
            with request(self.session, method, API+path, label=f'{method} {path}',
                         secrets=(token, saved.get('refresh_token')),
                         metadata={'attempt': attempt+1, 'device': target},
                         headers={'Authorization': 'Bearer '+token}, **kwargs) as (response, fields):
                if response.status_code == 401 and attempt == 0:
                    log('auth', 'API rejected access token; refreshing once')
                    continue
                if response.status_code == 429:
                    raise SpotifyError('Spotify rate limit reached; respecting Retry-After.', retry_after(response))
                if response.status_code == 403 and ('restriction' in fields.get('message', '').lower()
                                                   or 'RESTRICTION' in fields.get('reason', '').upper()):
                    raise PlaybackRestricted('Spotify player restriction (HTTP 403): command rejected; '
                                             'check player state/restrictions and whether the requested track is playable.', 15)
                if response.status_code in (401,403):
                    raise SpotifyError(f'Spotify HTTP {response.status_code}: check Premium, allowed app users and authorization scopes.', 60)
                if response.status_code == 404 and method.upper() == 'PUT' and path == '/me/player':
                    raise SpotifyError('Pi receiver unavailable to Spotify (transfer HTTP 404). Check Raspotify login, '
                                       'credential caching and the configured device ID; Web API authorization alone '
                                       'does not log in the receiver. See README Spotify setup.')
                if response.status_code not in (200,201,202,204):
                    raise SpotifyError(f'Spotify playback HTTP {response.status_code}; check device availability and preset URI.')
                # Player commands can acknowledge success with HTTP 200 and
                # a non-JSON/non-object body. Only read endpoints need JSON.
                if method.upper() != 'GET' or response.status_code == 204 or not response.content:
                    return None
                return response_json(response)

    def devices(self):
        result = self.request('GET', '/me/player/devices') or {}
        devices = result.get('devices', [])
        summary = [{key: device.get(key) for key in ('id', 'name', 'is_active', 'is_restricted', 'supports_volume')}
                   for device in devices]
        if summary != self.last_devices:
            log('device', 'available devices changed', devices=summary)
            self.last_devices = summary
        return devices

    def find_device(self):
        log('device', 'finding Pi', by='id' if self.settings.device_id else 'name',
            target=self.settings.device_id or self.settings.device_name or self.default_device_name)
        devices = self.devices()
        if self.settings.device_id:
            matches = [d for d in devices if d.get('id') == self.settings.device_id]
            if not matches:
                # The discovery list may omit an idle but known receiver.
                # An explicit ID is user intent: try that exact receiver and
                # let transfer/activation confirm whether it is reachable.
                log('device', 'configured Pi not listed; trying its ID directly', device=self.settings.device_id)
                return {'id': self.settings.device_id}
        else:
            name = self.settings.device_name or self.default_device_name
            matches = [d for d in devices if d.get('name') == name]
        if len(matches) != 1:
            log('device', 'selection failed', matches=len(matches), available=len(devices))
            raise SpotifyError('Pi Spotify Connect device missing or ambiguous; connect once in Spotify, or configure device_name/device_id.')
        device = matches[0]
        if not device.get('id') or device.get('is_restricted'):
            raise SpotifyError('Configured Spotify Connect device cannot be controlled through the Web API.', 60)
        log('device', 'Pi selected', name=device.get('name'), device=device['id'], active=device.get('is_active'))
        return device

    def playback(self):
        state = self.request('GET', '/me/player')
        summary = None if not state else dict(device=(state.get('device') or {}).get('id'),
            playing=state.get('is_playing'), track=(state.get('item') or {}).get('uri'),
            context=(state.get('context') or {}).get('uri'), shuffle=state.get('shuffle_state'),
            repeat=state.get('repeat_state'), disallows=(state.get('actions') or {}).get('disallows'))
        if summary is not None:
            item = state.get('item') or {}
            summary.update(is_playable=item.get('is_playable'), restrictions=item.get('restrictions'))
        if summary != self.last_playback:
            log('player', 'state changed', state=summary)
            self.last_playback = summary
        return state

    def _wait(self, predicate, message):
        deadline = time.monotonic()+6
        attempts = 0
        while True:
            self.check()
            attempts += 1
            result = predicate()
            if result:
                return result
            if time.monotonic() >= deadline:
                log('player', 'confirmation timed out', check=message, attempts=attempts)
                raise SpotifyError(message)
            if self.stop is not None:
                self.stop.wait(.3)
            else:
                time.sleep(.3)

    def _device_active(self, target):
        if any(d.get('id') == target and d.get('is_active') for d in self.devices()):
            return True
        if self.settings.device_id == target:
            # Device discovery can lag behind a successful transfer. Confirm
            # the explicit receiver through the current player as well.
            state = self.playback() or {}
            device = state.get('device') or {}
            return device.get('id') == target and bool(device.get('is_active'))
        return False

    def start(self, device, preset, before_play=None):
        target = device['id']
        log('player', 'starting preset', preset=preset.name, uri=preset.uri or 'resume', device=target,
            shuffle=preset.shuffle, repeat=preset.repeat, volume=preset.volume_percent,
            offset=preset.offset, position_ms=preset.position_ms)
        active = device.get('is_active')
        if active is None:
            active = self._device_active(target)
        if active:
            log('player', 'Pi already active; retaining its current session', device=target)
        else:
            log('player', 'transferring playback to Pi', device=target)
            self.request('PUT', '/me/player', json={'device_ids': [target], 'play': False})
            self._wait(lambda: self._device_active(target),
                       'Spotify did not activate the Pi device yet.')
        log('player', 'Pi activation confirmed', device=target)
        params = {'device_id': target}
        if preset.volume_percent is not None:
            if device.get('supports_volume') is False:
                raise SpotifyError('This device does not support the configured alarm volume.', 60)
            self.request('PUT', '/me/player/volume', params=dict(params, volume_percent=preset.volume_percent))
        body = {}
        if preset.uri:
            body['uris' if preset.uri.startswith('spotify:track:') else 'context_uri'] = [preset.uri] if preset.uri.startswith('spotify:track:') else preset.uri
            body['position_ms'] = preset.position_ms or 0
        elif preset.position_ms is not None:
            body['position_ms'] = preset.position_ms
        if preset.offset is not None:
            body['offset'] = {'position': preset.offset}
        if before_play is not None:
            before_play()
        log('player', 'sending play request', device=target, mode='context/track' if preset.uri else 'resume')
        try:
            self.request('PUT', '/me/player/play', params=params, json=body)
        except PlaybackRestricted:
            log('player', 'play rejected; reading current player restrictions', requested_uri=preset.uri or 'resume')
            try:
                state = self.playback()
                log('player', 'restriction snapshot collected', state_available=bool(state))
            except SpotifyError as exc:
                log('player', 'restriction snapshot unavailable', error=type(exc).__name__)
            raise
        state = self._wait(lambda: self._playing(target, preset),
                           'Spotify did not confirm the requested track/context playing on the Pi.')
        self.finish_preset(target, preset, state)
        log('player', 'playback confirmed', device=target)

    def finish_preset(self, target, preset, state=None):
        """Apply options to loaded content; rejected options must not stop audio."""
        if preset.shuffle is None and preset.repeat is None:
            return
        state = (self.playback() if state is None else state) or {}
        if (state.get('device') or {}).get('id') != target:
            raise SpotifyError('Pi player state changed before preset settings could be applied.')
        for option, desired, key in (('shuffle', preset.shuffle, 'shuffle_state'),
                                     ('repeat', preset.repeat, 'repeat_state')):
            if desired is None:
                continue
            if state.get(key) == desired:
                log('player', 'setting already matches; no command sent', setting=option, value=desired)
                continue
            value = str(desired).lower() if option == 'shuffle' else desired
            log('player', 'applying setting to confirmed preset', setting=option, value=desired, device=target)
            try:
                self.request('PUT', '/me/player/'+option, params={'device_id': target, 'state': value})
            except PlaybackRestricted:
                log('player', 'optional setting rejected; retaining playback', setting=option, requested=desired,
                    observed=state.get(key), disallows=(state.get('actions') or {}).get('disallows'))

    def _playing(self, target, preset=Preset('Resume')):
        state = self.playback()
        return state if matches_preset(state, target, preset) else None

    def stop_playback(self, device_id, state=None):
        state = (self.playback() if state is None else state) or {}
        if not matches_preset(state, device_id, Preset('Resume')):
            log('player', 'pause skipped: Pi is not currently playing', target=device_id)
            return  # Do not stop a phone or another speaker the user selected.
        log('player', 'pausing Pi', device=device_id)
        self.request('PUT', '/me/player/pause', params={'device_id': device_id})
        self._wait(lambda: not self._playing(device_id), 'Spotify has not confirmed the alarm pause yet.')
        log('player', 'pause confirmed', device=device_id)

    def control(self, button):
        """CEC transport controls only affect this Pi, across every screen."""
        if button not in PLAYBACK_BUTTONS:
            return
        log('remote', 'executing button', button=button)
        device = self.find_device()
        target = device['id']
        if button == 'play':
            self.start(device, Preset('Resume'))
            return
        state = self.playback() or {}
        if state.get('device', {}).get('id') != target:
            log('remote', 'button ignored: playback belongs to another device or is unavailable', button=button, target=target)
            return
        if button in ('pause', 'stop'):
            self.stop_playback(target, state)
            if button == 'stop':
                self.request('PUT', '/me/player/seek', params={'device_id': target, 'position_ms': 0})
        else:
            action = 'next' if button == 'fast-forward' else 'previous'
            self.request('POST', '/me/player/'+action, params={'device_id': target})
