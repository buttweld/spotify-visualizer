import base64
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, time as wall_time, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlparse

from visualizer.settings import read_config, write_json
from visualizer.spotify.controller import SpotifyController
from visualizer.spotify.api import Spotify, matches_preset
from visualizer.spotify import auth
from visualizer.spotify.transport import PlaybackRestricted, SpotifyError
from visualizer.spotify.settings import AlarmSettings, Preset, SCOPES, SpotifySettings, load_preset, parse_settings
from visualizer.tv import Schedule, TVSettings, load_settings


def response(status=200, data=None, headers=None):
    result = Mock(status_code=status, content=b'data' if data is not None else b'', headers=headers or {})
    result.json.return_value = data
    return result


class SettingsTests(unittest.TestCase):
    def test_legacy_config_migrates_without_changing_user_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'config.json'
            legacy = path.with_name('stops.json')
            old = {'stops': [{'name': 'Senkelbach', 'entries': 7}], 'tv': {'idle_timeout_minutes': 20}}
            write_json(legacy, old)
            self.assertEqual(read_config(path), old)
            self.assertFalse(legacy.exists())
            self.assertEqual(load_settings(path).idle_timeout, 1200)
            self.assertFalse(load_settings(path).alarm.enabled)
            write_json(legacy, {'stops': []})
            self.assertEqual(read_config(path), old)  # Existing config always wins.

    def test_examples_are_valid_and_entries_stay_on_single_lines(self):
        self.assertFalse(load_settings('examples/config.json').alarm.enabled)
        preset = load_preset('examples/presets.json', 'Resume')
        self.assertIsNone(preset.uri)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'presets.json'
            write_json(path, {'presets': [dict(name='Album', uri='spotify:album:123', shuffle=True,
                       repeat='context', volume_percent=40, max_playback_minutes=5, offset=2)]})
            value = load_preset(path, 'Album')
            self.assertEqual((value.offset, value.max_playback_minutes), (2, 5))
            self.assertEqual(sum('"name"' in line for line in path.read_text().splitlines()), 1)

    def test_invalid_options_are_rejected(self):
        for data in ({'alarm': {'enabled': 'yes'}}, {'alarm': {'max_playback_minutes': -1}},
                     {'alarm': {'max_playback_minutes': float('nan')}},
                     {'spotify': {'redirect_uri': 'http://localhost:8888/callback'}}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                parse_settings(data)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'presets.json'
            for options in (dict(uri='not a URI'), dict(repeat='all'), dict(shuffle='yes'),
                            dict(volume_percent=101), dict(uri='spotify:track:123', offset=1)):
                write_json(path, {'presets': [dict(name='test', **options)]})
                with self.subTest(options=options), self.assertRaises(ValueError):
                    load_preset(path, 'test')


class AuthorizationTests(unittest.TestCase):
    def test_auth_failure_logs_error_code_without_credentials_or_description(self):
        session = Mock()
        session.request.return_value = response(400, dict(error='invalid_grant',
            error_description='PRIVATE_DESCRIPTION refresh_token=PRIVATE_REFRESH'))
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SpotifyError):
            auth.Tokens(SpotifySettings(client_id='client'), '/unused', session).exchange(
                dict(grant_type='refresh_token', refresh_token='PRIVATE_REFRESH'))
        self.assertIn('invalid_grant', output.getvalue())
        self.assertNotIn('PRIVATE_', output.getvalue())

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)/'token.json'
        self.settings = SpotifySettings(client_id='client')

    def test_pkce_callback_checks_state_and_exchanges_without_secret(self):
        urls = []
        callbacks = []
        session = Mock()
        session.request.return_value = response(data=dict(access_token='access', refresh_token='refresh',
                                                       expires_in=3600, scope=SCOPES))

        def capture(value, **_):
            if str(value).startswith(auth.AUTHORIZE_URL):
                urls.append(str(value))

        class Server:
            def __init__(inner, address, handler):
                self.assertEqual(address, ('127.0.0.1', 8888))
                inner.handler = handler
            def __enter__(inner):
                return inner
            def __exit__(inner, *_):
                pass
            def handle_request(inner):
                query = parse_qs(urlparse(urls[0]).query)
                callback = inner.handler.__new__(inner.handler)
                state = 'invalid' if not callbacks else query['state'][0]
                callback.path = '/callback?'+urlencode(dict(state=state, code='code'))
                callback.send_response = Mock()
                callback.send_header = Mock()
                callback.end_headers = Mock()
                callback.wfile = io.BytesIO()
                callback.do_GET()
                callbacks.append(callback.send_response.call_args.args[0])

        with patch.object(auth, 'HTTPServer', Server), patch.object(auth.requests, 'Session', return_value=session), \
                patch('builtins.print', side_effect=capture):
            auth.authorize(self.settings, self.path)
        self.assertEqual(callbacks, [400, 200])
        fields = session.request.call_args.kwargs['data']
        query = parse_qs(urlparse(urls[0]).query)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(fields['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(query['code_challenge'], [challenge])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(fields['grant_type'], 'authorization_code')
        self.assertNotIn('client_secret', fields)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_refresh_preserves_or_rotates_refresh_token_and_reloads_after_failure(self):
        session = Mock()
        tokens = auth.Tokens(self.settings, self.path, session)
        tokens.value = dict(refresh_token='old', scope=SCOPES)
        session.request.return_value = response(data=dict(access_token='one', expires_in=3600))
        self.assertEqual(tokens.access_token(force=True), 'one')
        self.assertEqual(tokens.value['refresh_token'], 'old')
        session.request.return_value = response(data=dict(access_token='two', refresh_token='new', expires_in=3600))
        tokens.access_token(force=True)
        self.assertEqual(json.loads(self.path.read_text())['refresh_token'], 'new')
        session.request.return_value = response(400)
        with self.assertRaises(SpotifyError):
            tokens.access_token(force=True)
        self.assertIsNone(tokens.value)
        write_json(self.path, dict(client_id='client', access_token='reauthorized', refresh_token='new', expires_at=1e12))
        self.assertEqual(tokens.access_token(), 'reauthorized')

    def test_missing_scopes_do_not_publish_token(self):
        session = Mock()
        session.request.return_value = response(data=dict(access_token='access', refresh_token='refresh', expires_in=3600, scope=''))
        with self.assertRaisesRegex(SpotifyError, 'scopes'):
            auth.Tokens(self.settings, self.path, session).exchange({})
        self.assertFalse(self.path.exists())


class PlayerTests(unittest.TestCase):
    def test_default_session_can_be_created_without_contacting_spotify(self):
        player = Spotify(SpotifySettings(), Path('/unused'), 'RPiZero')
        try:
            self.assertIs(player.tokens.session, player.session)
            self.assertTrue(callable(player.session.request))
        finally:
            player.session.close()

    def test_alarm_start_continues_after_http_200_non_json_command_acknowledgements(self):
        acknowledgements = []
        def acknowledge():
            result = response(200)
            result.content = b'OK'
            result.json.side_effect = ValueError('not JSON')
            acknowledgements.append(result)
            return result
        self.player.session.request.side_effect = [
            response(204),  # Transfer
            response(data={'devices': [{'id': 'pi', 'is_active': True}]}),
            response(204),  # Volume
            acknowledge(),  # Play
            response(data={'device': {'id': 'pi'}, 'is_playing': True, 'context': {'uri': 'spotify:album:123'},
                           'shuffle_state': False, 'repeat_state': 'off'}),
            acknowledge(),  # Shuffle after the new context is confirmed
            acknowledge(),  # Repeat only after the new context is confirmed
        ]
        before_play = Mock()
        self.player.start({'id': 'pi', 'is_active': False}, Preset('Alarm', 'spotify:album:123', True, 'context', 50), before_play)
        before_play.assert_called_once()
        paths = [call.args[1] for call in self.player.session.request.call_args_list]
        self.assertTrue(paths[-4].endswith('/me/player/play'))
        self.assertTrue(paths[-3].endswith('/me/player'))
        self.assertTrue(paths[-2].endswith('/me/player/shuffle'))
        self.assertTrue(paths[-1].endswith('/me/player/repeat'))
        for acknowledgement in acknowledgements:
            acknowledgement.json.assert_not_called()
            acknowledgement.close.assert_called_once()

    def test_skip_commands_accept_non_object_success_but_reads_still_validate_json(self):
        for action in ('next', 'previous'):
            acknowledgement = response(data=True)
            self.player.session.request.return_value = acknowledgement
            self.assertIsNone(self.player.request('POST', '/me/player/'+action))
            acknowledgement.json.assert_not_called()
        malformed = response(200)
        malformed.content = b'not JSON'
        malformed.json.side_effect = ValueError('invalid JSON')
        self.player.session.request.return_value = malformed
        with self.assertRaisesRegex(SpotifyError, 'invalid response'):
            self.player.playback()

    def test_http_diagnostics_include_endpoint_status_and_redacted_api_error(self):
        self.player.tokens.access_token.return_value = 'PRIVATE_ACCESS'
        self.player.tokens.value = {'refresh_token': 'PRIVATE_REFRESH'}
        self.player.session.request.return_value = response(404, dict(error=dict(reason='NO_ACTIVE_DEVICE',
            message='No active device PRIVATE_ACCESS PRIVATE_REFRESH Bearer PRIVATE_BEARER https://example.com/?code=PRIVATE_CODE'),
            raw='PRIVATE_BODY'))
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SpotifyError):
            self.player.request('PUT', '/me/player/play', params={'device_id': 'pi'})
        text = output.getvalue()
        self.assertIn('PUT /me/player/play', text)
        self.assertIn('status=404', text)
        self.assertIn('NO_ACTIVE_DEVICE', text)
        self.assertIn('No active device', text)
        self.assertNotIn('PRIVATE_', text)

    def test_confirmation_timeout_reports_the_failed_stage(self):
        output = io.StringIO()
        with redirect_stdout(output), patch('visualizer.spotify.api.time.monotonic', side_effect=[0, 6]), \
                self.assertRaisesRegex(SpotifyError, 'activation'):
            self.player._wait(lambda: False, 'activation missing')
        self.assertIn('confirmation timed out', output.getvalue())
        self.assertIn('activation missing', output.getvalue())

    def setUp(self):
        self.player = Spotify(SpotifySettings(), Path('/unused'), 'RPiZero', session=Mock())
        self.player.tokens = Mock()
        self.player.tokens.access_token.return_value = 'token'

    def test_track_context_and_resume_target_only_pi(self):
        for uri in ('spotify:track:123', 'spotify:album:123', 'spotify:playlist:123', 'spotify:artist:123', None):
            with self.subTest(uri=uri):
                self.player.request = Mock()
                self.player.devices = Mock(return_value=[dict(id='pi', is_active=True)])
                self.player.playback = Mock(return_value=dict(device=dict(id='pi'), is_playing=True,
                    item={'uri': uri} if uri and ':track:' in uri else None, context={'uri': uri}))
                before = Mock()
                self.player.start({'id': 'pi', 'is_active': False}, Preset('test', uri, True, 'context', 40), before)
                calls = self.player.request.call_args_list
                self.assertEqual(calls[0].kwargs['json'], {'device_ids': ['pi'], 'play': False})
                self.assertTrue(all(c.kwargs['params']['device_id'] == 'pi' for c in calls[1:]))
                body = next(c.kwargs['json'] for c in calls if c.args[1] == '/me/player/play')
                if uri is None:
                    self.assertEqual(body, {})
                elif ':track:' in uri:
                    self.assertEqual(body['uris'], [uri])
                else:
                    self.assertEqual(body['context_uri'], uri)
                before.assert_called_once()

    def test_active_pi_is_not_transferred_and_repeat_is_applied_after_play(self):
        self.player.request = Mock()
        self.player.devices = Mock()
        self.player.playback = Mock(return_value={'device': {'id': 'pi'}, 'is_playing': True,
                                                  'item': {'uri': 'spotify:track:123'}})
        self.player.start({'id': 'pi', 'is_active': True}, Preset('Song', 'spotify:track:123', repeat='track'))
        self.player.devices.assert_not_called()
        self.assertEqual([c.args[1] for c in self.player.request.call_args_list],
                         ['/me/player/play', '/me/player/repeat'])

    def test_old_playing_context_cannot_confirm_new_preset(self):
        self.player.request = Mock()
        self.player.playback = Mock(side_effect=[
            {'device': {'id': 'pi'}, 'is_playing': True, 'context': {'uri': 'spotify:playlist:OLD'}},
            {'device': {'id': 'pi'}, 'is_playing': True, 'context': {'uri': 'spotify:playlist:NEW'}},
        ])
        with patch('visualizer.spotify.api.time.sleep'):
            self.player.start({'id': 'pi', 'is_active': True}, Preset('New', 'spotify:playlist:NEW'))
        self.assertEqual(self.player.playback.call_count, 2)

    def test_relinked_track_can_confirm_original_uri(self):
        self.assertTrue(matches_preset({'device': {'id': 'pi'}, 'is_playing': True,
            'item': {'uri': 'spotify:track:LOCAL', 'linked_from': {'uri': 'spotify:track:ORIGINAL'}}},
            'pi', Preset('Track', 'spotify:track:ORIGINAL')))

    def test_player_restriction_reads_snapshot_and_is_not_reported_as_oauth_failure(self):
        self.player.session.request.side_effect = [
            response(403, {'error': {'reason': 'UNKNOWN', 'message': 'Player command failed: Restriction violated'}}),
            response(data={'device': {'id': 'pi'}, 'is_playing': False,
                           'actions': {'disallows': {'resuming': True}}}),
        ]
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(PlaybackRestricted) as error:
            self.player.start({'id': 'pi', 'is_active': True}, Preset('Track', 'spotify:track:123', repeat='track'))
        self.assertNotIn('scopes', str(error.exception))
        self.assertEqual([c.args[0] for c in self.player.session.request.call_args_list], ['PUT', 'GET'])
        self.assertIn('restriction snapshot collected', output.getvalue())
        self.assertIn('resuming', output.getvalue())

    def test_device_selection_rejects_missing_ambiguous_or_restricted(self):
        for devices in ([], [dict(id='phone', name='Phone')],
                        [dict(id='pi', name='RPiZero', is_restricted=True)],
                        [dict(id='pi1', name='RPiZero'), dict(id='pi2', name='RPiZero')]):
            self.player.devices = Mock(return_value=devices)
            with self.subTest(devices=devices), self.assertRaises(SpotifyError):
                self.player.find_device()

    def test_explicit_id_is_attempted_when_missing_from_discovery(self):
        self.player.settings = SpotifySettings(device_id='pi')
        self.player.devices = Mock(return_value=[{'id': 'phone', 'name': 'Phone', 'is_active': True}])
        device = self.player.find_device()
        self.assertEqual(device, {'id': 'pi'})
        self.player.request = Mock()
        self.player.playback = Mock(side_effect=[
            {'device': {'id': 'phone', 'is_active': True}, 'is_playing': False},
            {'device': {'id': 'pi', 'is_active': True}, 'is_playing': True},
            {'device': {'id': 'pi', 'is_active': True}, 'is_playing': True},
        ])
        self.player.start(device, Preset('Resume'))
        self.assertEqual(self.player.request.call_args_list[0].kwargs['json']['device_ids'], ['pi'])
        self.player.request.assert_called_with('PUT', '/me/player/play', params={'device_id': 'pi'}, json={})

    def test_retry_with_only_saved_id_does_not_transfer_an_active_pi(self):
        self.player.devices = Mock(return_value=[{'id': 'pi', 'is_active': True}])
        self.player.playback = Mock(return_value={'device': {'id': 'pi'}, 'is_playing': True})
        self.player.request = Mock()
        self.player.start({'id': 'pi'}, Preset('Resume'))
        self.assertEqual([c.args[1] for c in self.player.request.call_args_list], ['/me/player/play'])

    def test_matching_shuffle_and_repeat_are_not_sent_again(self):
        self.player.request = Mock()
        self.player.playback = Mock(return_value={'device': {'id': 'pi'}, 'is_playing': True,
            'item': {'uri': 'spotify:track:123'}, 'shuffle_state': False, 'repeat_state': 'track'})
        self.player.start({'id': 'pi', 'is_active': True}, Preset('Track', 'spotify:track:123', False, 'track'))
        self.assertEqual([c.args[1] for c in self.player.request.call_args_list], ['/me/player/play'])

    def test_rejected_optional_shuffle_does_not_prevent_play_or_repeat(self):
        self.player.request = Mock()
        def request(method, path, **kwargs):
            if path == '/me/player/shuffle':
                raise PlaybackRestricted('Restriction violated')
        self.player.request.side_effect = request
        self.player.playback = Mock(return_value={'device': {'id': 'pi'}, 'is_playing': True,
            'item': {'uri': 'spotify:track:123'}, 'shuffle_state': False, 'repeat_state': 'off'})
        output = io.StringIO()
        with redirect_stdout(output):
            self.player.start({'id': 'pi', 'is_active': True}, Preset('Track', 'spotify:track:123', True, 'track'))
        self.assertEqual([c.args[1] for c in self.player.request.call_args_list],
                         ['/me/player/play', '/me/player/shuffle', '/me/player/repeat'])
        self.assertIn('optional setting rejected; retaining playback', output.getvalue())
        self.assertIn('playback confirmed', output.getvalue())

    def test_optional_setting_rate_limit_still_propagates_for_shared_backoff(self):
        self.player.playback = Mock(return_value={'device': {'id': 'pi'}, 'shuffle_state': False})
        self.player.request = Mock(side_effect=SpotifyError('rate limit', 45))
        with self.assertRaises(SpotifyError) as error:
            self.player.finish_preset('pi', Preset('Playlist', shuffle=True))
        self.assertEqual(error.exception.retry_after, 45)

    def test_transfer_404_reports_receiver_login_rather_than_preset_uri(self):
        self.player.session.request.return_value = response(404, {'error': {'message': 'Device not found'}})
        with self.assertRaisesRegex(SpotifyError, 'credential caching') as error:
            self.player.request('PUT', '/me/player', json={'device_ids': ['pi'], 'play': False})
        self.assertNotIn('preset URI', str(error.exception))

    def test_explicit_id_cannot_be_confirmed_by_another_active_device(self):
        self.player.settings = SpotifySettings(device_id='pi')
        self.player.devices = Mock(return_value=[{'id': 'phone', 'is_active': True}])
        self.player.playback = Mock(return_value={'device': {'id': 'phone', 'is_active': True}, 'is_playing': True})
        self.assertFalse(self.player._device_active('pi'))

    def test_explicit_id_still_rejects_known_restricted_device(self):
        self.player.settings = SpotifySettings(device_id='pi')
        self.player.devices = Mock(return_value=[{'id': 'pi', 'is_restricted': True}])
        with self.assertRaises(SpotifyError):
            self.player.find_device()

    def test_401_refresh_is_once_and_429_honors_delay(self):
        session = self.player.session
        first, second = response(401), response(204)
        session.request.side_effect = [first, second]
        self.player.request('PUT', '/me/player/pause')
        self.assertEqual([c.kwargs['force'] for c in self.player.tokens.access_token.call_args_list], [False, True])
        first.close.assert_called_once()
        session.request.side_effect = None
        session.request.return_value = response(429, headers={'Retry-After': '67'})
        with self.assertRaises(SpotifyError) as error:
            self.player.request('PUT', '/me/player/pause')
        self.assertEqual(error.exception.retry_after, 67)

    def test_malformed_rate_limit_headers_use_a_finite_backoff(self):
        for header in ('NaN', 'Infinity', 'invalid', None):
            with self.subTest(header=header):
                self.player.session.request.return_value = response(429, headers={'Retry-After': header})
                with self.assertRaises(SpotifyError) as error:
                    self.player.request('PUT', '/me/player/pause')
                self.assertEqual(error.exception.retry_after, 30)

    def test_stop_reuses_initial_snapshot_and_reads_once_to_confirm_pause(self):
        self.player.find_device = Mock(return_value={'id': 'pi'})
        self.player.playback = Mock(side_effect=[
            {'device': {'id': 'pi'}, 'is_playing': True},
            {'device': {'id': 'pi'}, 'is_playing': False},
        ])
        self.player.request = Mock()
        self.player.control('stop')
        self.assertEqual(self.player.playback.call_count, 2)
        self.assertEqual([c.args[1] for c in self.player.request.call_args_list],
                         ['/me/player/pause', '/me/player/seek'])

    def test_manual_controls_skip_tracks_and_stop_is_pause_then_zero(self):
        self.player.find_device = Mock(return_value={'id': 'pi'})
        self.player.request = Mock()
        self.player.playback = Mock(return_value=dict(device=dict(id='pi'), is_playing=True,
                                                      progress_ms=5000, item=dict(duration_ms=12000)))
        for button, expected in (('rewind', 'previous'), ('fast-forward', 'next')):
            self.player.control(button)
            self.player.request.assert_called_with('POST', '/me/player/'+expected, params={'device_id': 'pi'})
        self.player.stop_playback = Mock()
        self.player.control('stop')
        self.player.stop_playback.assert_called_once_with('pi', self.player.playback.return_value)
        self.assertEqual(self.player.request.call_args.kwargs['params']['position_ms'], 0)
        self.player.start = Mock()
        self.player.control('play')
        self.assertIsNone(self.player.start.call_args.args[1].uri)

    def test_pause_never_affects_another_device(self):
        self.player.playback = Mock(return_value=dict(device=dict(id='phone'), is_playing=True))
        self.player.request = Mock()
        self.player.find_device = Mock(return_value={'id': 'pi'})
        self.player.stop_playback('pi')
        for button in ('pause', 'stop', 'rewind', 'fast-forward'):
            self.player.control(button)
        self.player.request.assert_not_called()


class AlarmTests(unittest.TestCase):
    def test_playback_deadline_log_uses_configured_timezone(self):
        settings = replace(self.settings, timezone='Europe/Berlin',
                           schedule=(Schedule(wall_time(8), wall_time(9)),))
        output = io.StringIO()
        with redirect_stdout(output):
            self.alarm.step(settings)
        self.assertIn('stops_by="2026-12-21T08:10:00+01:00"', output.getvalue())

    def test_journal_decision_is_visible_without_repeating_every_worker_tick(self):
        self.alarm.step(self.settings)
        output = io.StringIO()
        with redirect_stdout(output):
            self.new_controller().step(self.settings)
            self.alarm.step(self.settings)
            self.alarm.step(self.settings)
        self.assertIn('journal loaded', output.getvalue())
        self.assertIn('journal already records playback', output.getvalue())
        # A new controller and the first state transition each log once.
        self.assertEqual(output.getvalue().count('schedule decision'), 2)
        self.client.start.assert_called_once()

    def test_each_failed_retry_is_logged_with_its_backoff(self):
        self.alarm.step = Mock(side_effect=SpotifyError('Unavailable', 15))
        output = io.StringIO()
        waits = []
        def wait(_):
            self.advance(15)
            waits.append(1)
            if len(waits) == 2:
                self.alarm.stop.set()
        with redirect_stdout(output), patch.object(self.alarm.stop, 'wait', side_effect=wait):
            self.alarm._run()
        self.assertEqual(output.getvalue().count('operation failed; retry scheduled'), 2)
        self.assertIn('retry_in_seconds=15', output.getvalue())

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.presets = self.root/'presets.json'
        write_json(self.presets, {'presets': [dict(name='Morning', uri='spotify:track:123', max_playback_minutes=10)]})
        self.settings = TVSettings(timezone='UTC', schedule=(Schedule(wall_time(7), wall_time(8)),),
                                   spotify=SpotifySettings(client_id='client'), alarm=AlarmSettings(True, 'Morning'))
        self.now = datetime(2026, 12, 21, 7, tzinfo=timezone.utc)
        self.mono = 100
        self.client = Mock()
        self.client.find_device.return_value = {'id': 'pi'}
        self.client.start.side_effect = lambda device, preset, before_play: before_play()
        self.factory = Mock(return_value=self.client)
        self.worker = Mock()
        self.worker.ready = threading.Event()
        self.worker.ready.set()
        self.worker.snapshot.return_value = self.settings
        self.alarm = self.new_controller()

    def new_controller(self):
        return SpotifyController(self.worker, self.presets, self.root/'token.json', self.root/'state.json', 'Pi',
                               client_factory=self.factory, wall_clock=lambda: self.now, clock=lambda: self.mono)

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.mono += seconds

    def test_alarm_disabled_and_outside_window_do_not_call_spotify(self):
        self.alarm.step(replace(self.settings, alarm=AlarmSettings()))
        self.alarm.step(self.settings, self.now-timedelta(seconds=1))
        self.factory.assert_not_called()

    def test_starts_once_stops_at_preset_limit_and_does_not_restart_same_window(self):
        self.alarm.step(self.settings)
        self.alarm.step(self.settings)
        self.client.start.assert_called_once()
        self.client.playback.assert_not_called()
        self.advance(600)
        self.alarm.step(self.settings)
        self.client.stop_playback.assert_called_once_with('pi')
        self.alarm.step(self.settings)
        self.client.start.assert_called_once()

    def test_global_limit_overrides_preset_and_window_end_wins(self):
        settings = replace(self.settings, alarm=replace(self.settings.alarm, max_playback_minutes=90))
        self.alarm.step(settings)
        self.advance(3599)
        self.alarm.step(settings)
        self.client.stop_playback.assert_not_called()
        self.advance(1)
        self.alarm.step(settings)
        self.client.stop_playback.assert_called_once()

    def test_zero_disables_preset_limit_and_disabling_alarm_pauses_owned_playback(self):
        settings = replace(self.settings, alarm=replace(self.settings.alarm, max_playback_minutes=0))
        self.alarm.step(settings)
        self.advance(601)
        self.alarm.step(settings)
        self.client.stop_playback.assert_not_called()
        self.alarm.step(replace(settings, alarm=replace(settings.alarm, enabled=False)))
        self.client.stop_playback.assert_called_once()

    def test_restart_preserves_deadline_and_does_not_undo_manual_pause(self):
        self.alarm.step(self.settings)
        self.advance(300)
        restored = self.new_controller()
        restored.step(self.settings)
        self.client.start.assert_called_once()
        self.client.playback.assert_not_called()
        self.advance(300)
        restored.step(self.settings)
        self.client.stop_playback.assert_called_once()
        final = self.new_controller()
        final.step(self.settings)
        self.client.start.assert_called_once()

    def test_restart_after_window_cleans_up_without_replaying(self):
        self.alarm.step(self.settings)
        self.advance(4000)
        self.new_controller().step(self.settings)
        self.client.stop_playback.assert_called_once_with('pi')
        self.client.start.assert_called_once()

    def test_monotonic_limit_still_expires_if_wall_clock_moves_back(self):
        self.alarm.step(self.settings)
        self.mono += 600
        self.now += timedelta(seconds=1)
        self.alarm.step(self.settings)
        self.client.stop_playback.assert_called_once()

    def test_overlapping_windows_keep_one_run_after_first_window_ends(self):
        settings = replace(self.settings, schedule=(Schedule(wall_time(7), wall_time(7, 10)),
                           Schedule(wall_time(7, 5), wall_time(8))),
                           alarm=replace(self.settings.alarm, max_playback_minutes=0))
        self.alarm.step(settings)
        self.advance(6*60)
        self.alarm.step(settings)
        self.advance(5*60)
        self.alarm.step(settings)
        self.client.start.assert_called_once()
        self.client.stop_playback.assert_not_called()

    def test_legacy_overnight_stopped_run_does_not_block_new_short_test_window(self):
        overnight = replace(self.settings, schedule=(Schedule(wall_time(7), wall_time(6, 59)),))
        self.alarm.step(overnight)
        self.advance(600)
        self.alarm.step(overnight)
        # Reproduce the journal format produced before schedule identities.
        del self.alarm.records[0]['schedule_key']
        self.alarm._save()
        self.advance(60)
        short = replace(self.settings, schedule=(Schedule(wall_time(7, 11), wall_time(7, 14)),))
        restored = self.new_controller()
        restored.step(short)
        restored.step(short)
        self.assertEqual(self.client.start.call_count, 2)
        self.assertEqual(len(restored.records), 2)
        self.assertEqual(restored.records[-1]['status'], 'playing')
        self.assertEqual(restored.records[-1]['window_end'], self.now.replace(minute=14).timestamp())

    def test_edited_window_with_same_start_gets_its_own_duration_budget(self):
        self.alarm.step(self.settings)
        self.advance(600)
        self.alarm.step(self.settings)
        edited = replace(self.settings, schedule=(Schedule(wall_time(7), wall_time(7, 30)),))
        self.alarm.step(edited)
        self.alarm.step(edited)
        self.assertEqual(self.client.start.call_count, 2)
        self.assertEqual(self.client.stop_playback.call_count, 1)
        self.assertNotEqual(self.alarm.records[0]['id'], self.alarm.records[1]['id'])
        self.assertEqual(self.alarm.records[1]['status'], 'playing')

    def test_editing_an_active_schedule_cleans_up_old_run_before_starting_new_one(self):
        self.alarm.step(self.settings)
        self.advance(60)
        edited = replace(self.settings, schedule=(Schedule(wall_time(7, 1), wall_time(7, 5)),))
        self.alarm.step(edited)
        self.client.stop_playback.assert_called_once_with('pi')
        self.assertEqual(self.client.start.call_count, 2)
        self.assertEqual([run['status'] for run in self.alarm.records], ['stopped', 'playing'])

    def test_legacy_exact_window_is_adopted_without_replaying(self):
        self.alarm.step(self.settings)
        del self.alarm.records[0]['schedule_key']
        self.alarm._save()
        restored = self.new_controller()
        restored.step(self.settings)
        self.client.start.assert_called_once()
        self.assertIn('schedule_key', restored.records[0])
        self.advance(600)
        restored.step(self.settings)
        restored.step(self.settings)
        del restored.records[0]['schedule_key']
        restored._save()
        self.new_controller().step(self.settings)
        self.client.start.assert_called_once()

    def test_schedule_order_and_unrelated_settings_do_not_restart_alarm(self):
        settings = replace(self.settings, schedule=(Schedule(wall_time(7), wall_time(8)),
                                                     Schedule(wall_time(7, 30), wall_time(9))))
        self.alarm.step(settings)
        edited = replace(settings, idle_timeout=60, schedule=tuple(
            replace(slot, days=tuple(reversed(slot.days))) for slot in reversed(settings.schedule)))
        self.new_controller().step(edited)
        self.client.start.assert_called_once()
        self.client.stop_playback.assert_not_called()

    def test_overlap_after_early_stop_still_does_not_restart_unchanged_plan(self):
        settings = replace(self.settings, schedule=(Schedule(wall_time(7), wall_time(7, 10)),
                           Schedule(wall_time(7, 5), wall_time(8))),
                           alarm=replace(self.settings.alarm, max_playback_minutes=2))
        self.alarm.step(settings)
        self.advance(120)
        self.alarm.step(settings)
        self.advance(4*60)
        self.alarm.step(settings)
        self.advance(5*60)
        self.new_controller().step(settings)
        self.client.start.assert_called_once()
        self.client.stop_playback.assert_called_once()

    def test_uncertain_play_request_is_confirmed_before_retrying(self):
        def timeout(device, preset, before_play):
            before_play()
            raise SpotifyError('timeout')
        self.client.start.side_effect = timeout
        with self.assertRaises(SpotifyError):
            self.alarm.step(self.settings)
        self.client.playback.return_value = dict(device=dict(id='pi'), is_playing=True, item={'uri': 'spotify:track:123'})
        self.new_controller().step(self.settings)
        self.client.start.assert_called_once()

    def test_failed_play_is_not_adopted_when_old_song_is_still_playing(self):
        def rejected(device, preset, before_play):
            before_play()
            raise PlaybackRestricted('Restriction violated')
        self.client.start.side_effect = rejected
        with self.assertRaises(PlaybackRestricted):
            self.alarm.step(self.settings)
        self.client.playback.return_value = {'device': {'id': 'pi'}, 'is_playing': True,
                                             'item': {'uri': 'spotify:track:OLD'}}
        self.client.start.side_effect = lambda device, preset, before_play: before_play()
        self.new_controller().step(self.settings)
        self.assertEqual(self.client.start.call_count, 2)
        self.client.finish_preset.assert_not_called()

    def test_corrupt_journal_fails_closed_on_every_retry(self):
        (self.root/'state.json').write_text('broken')
        for _ in range(2):
            with self.assertRaisesRegex(SpotifyError, 'journal'):
                self.alarm.step(self.settings)
        self.client.start.assert_not_called()

    def test_remote_controls_work_without_alarms_and_drop_old_commands(self):
        settings = replace(self.settings, alarm=AlarmSettings())
        self.alarm.command('pause')
        self.alarm.remote_step(settings)
        self.client.control.assert_called_once_with('pause')
        self.alarm.command('play')
        self.advance(6)
        self.alarm.remote_step(settings)
        self.client.control.assert_called_once()


if __name__ == '__main__':
    unittest.main()
