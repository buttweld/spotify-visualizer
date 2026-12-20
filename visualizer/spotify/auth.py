"""Loopback Authorization Code + PKCE, with private refresh-token storage."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from ..settings import write_json
from .settings import SCOPES
from .transport import SpotifyError, log, request, response_json, retry_after

AUTHORIZE_URL = 'https://accounts.spotify.com/authorize'
TOKEN_URL = 'https://accounts.spotify.com/api/token'


class Tokens:
    def __init__(self, settings, path, session=None):
        self.settings, self.path = settings, Path(path)
        self.session = session or requests.Session()
        self.value = None

    def load(self):
        try:
            value = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise SpotifyError('Spotify authorization missing or invalid; run scripts/spotify_authorize.py.', 60) from exc
        if not isinstance(value, dict) or value.get('client_id') != self.settings.client_id or not value.get('refresh_token'):
            raise SpotifyError('Spotify authorization does not match the configured client; authorize again.', 60)
        self.value = value
        log('auth', 'saved authorization loaded', file=str(self.path),
            playback_scopes_granted=set(SCOPES.split()) <= set(str(value.get('scope', '')).split()))

    def exchange(self, fields):
        grant = 'refresh_token' if fields.get('grant_type') == 'refresh_token' else 'authorization_code'
        log('auth', 'requesting token', grant=grant)
        with request(self.session, 'POST', TOKEN_URL, area='auth', label='token',
                     metadata={'grant': grant}, data=fields, timeout=(3, 10)) as (response, _):
            if response.status_code == 429:
                raise SpotifyError('Spotify authorization rate limit reached; respecting Retry-After.', retry_after(response))
            if response.status_code != 200:
                raise SpotifyError(f'Spotify authorization HTTP {response.status_code}; reauthorize if access was revoked.', 60)
            result = response_json(response)
        previous = self.value or {}
        refresh = result.get('refresh_token') or previous.get('refresh_token')
        token, expires = result.get('access_token'), result.get('expires_in')
        if not isinstance(token,str) or not token or not isinstance(refresh,str) or not refresh:
            raise SpotifyError('Spotify returned incomplete authorization credentials.')
        try:
            expires = int(expires)
        except (ValueError, TypeError) as exc:
            raise SpotifyError('Spotify token expiry is invalid.') from exc
        if expires <= 0:
            raise SpotifyError('Spotify token expiry is invalid.')
        scope = result.get('scope', previous.get('scope', ''))
        if not isinstance(scope, str) or not set(SCOPES.split()) <= set(scope.split()):
            raise SpotifyError('Spotify playback scopes were not granted; authorize again.', 60)
        self.value = dict(client_id=self.settings.client_id, access_token=token, refresh_token=refresh,
                          expires_at=time.time()+expires, scope=scope)
        write_json(self.path, self.value)
        log('auth', 'token saved', expires_in_seconds=expires,
            refresh_token_rotated=bool(previous.get('refresh_token') and previous.get('refresh_token') != refresh))
        return token

    def access_token(self, force=False):
        if self.value is None:
            self.load()
        if force or float(self.value.get('expires_at',0)) <= time.time()+30:
            try:
                return self.exchange(dict(grant_type='refresh_token', refresh_token=self.value['refresh_token'],
                                          client_id=self.settings.client_id))
            except SpotifyError:
                self.value = None  # Pick up credentials from a later authorization run.
                raise
        return self.value['access_token']


def authorize(settings, path, timeout=300):
    if not settings.client_id:
        raise SpotifyError('Set spotify.client_id in user/config.json first.')
    redirect = urlparse(settings.redirect_uri)
    # parse_settings validates the exact loopback host/path before entering here.
    if redirect.scheme != 'http' or redirect.hostname != '127.0.0.1' or redirect.path != '/callback' or not redirect.port:
        raise SpotifyError('Use http://127.0.0.1:PORT/callback as the redirect URI.')
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    state = secrets.token_urlsafe(32)
    outcome = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # Never log callback codes or query strings.

        def do_GET(self):
            parsed = urlparse(self.path)
            values = parse_qs(parsed.query)
            received = values.get('state', [''])[0]
            valid = parsed.path == redirect.path and secrets.compare_digest(received, state)
            if not valid or not (values.get('code') or values.get('error')):
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'Invalid authorization callback.')
                return
            if values.get('error'):
                outcome['error'] = 'Spotify authorization was denied. Run the command again when ready.'
            else:
                outcome['code'] = values['code'][0]
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'Authorization received. You can close this tab and return to the terminal.')

    with HTTPServer(('127.0.0.1', redirect.port), Callback) as server:
        server.timeout = .5
        url = AUTHORIZE_URL+'?'+urlencode(dict(client_id=settings.client_id, response_type='code',
            redirect_uri=settings.redirect_uri, scope=SCOPES, state=state,
            code_challenge_method='S256', code_challenge=challenge))
        print('Open this link in a browser on the computer running the SSH tunnel:', flush=True)
        print(url, flush=True)
        deadline = time.monotonic()+timeout
        while not outcome and time.monotonic() < deadline:
            server.handle_request()
    if outcome.get('error'):
        raise SpotifyError(outcome['error'])
    if not outcome.get('code'):
        raise SpotifyError('Spotify authorization timed out. Run the command again.')
    tokens = Tokens(settings, path)
    tokens.exchange(dict(grant_type='authorization_code', code=outcome['code'], code_verifier=verifier,
                         client_id=settings.client_id, redirect_uri=settings.redirect_uri))
    print(f'Spotify authorization saved to {path}.', flush=True)
