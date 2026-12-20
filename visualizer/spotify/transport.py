"""Bounded Spotify HTTP requests, safe diagnostics and shared errors."""
from contextlib import contextmanager
import json
import math
import re
import sys
import time

import requests


class SpotifyError(RuntimeError):
    def __init__(self, message, retry_after=15):
        super().__init__(message)
        self.retry_after = retry_after


class PlaybackRestricted(SpotifyError):
    """The player rejected a command, rather than rejecting OAuth access."""


def retry_after(response):
    """Use Spotify's backoff without accepting malformed/nonfinite values."""
    try:
        delay = float(response.headers.get('Retry-After', '30'))
        return max(1, delay) if math.isfinite(delay) else 30
    except (TypeError, ValueError):
        return 30


def response_json(response):
    try:
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError('Expected an object')
        return result
    except (ValueError, TypeError) as exc:
        raise SpotifyError('Spotify returned an invalid response.') from exc


def log(area, event, **fields):
    details = ' '.join(f'{key}={json.dumps(value, ensure_ascii=False)}' for key, value in fields.items())
    # One write includes the newline, avoiding split print calls across threads.
    sys.stdout.write(f'Spotify {area}: {event}'+(' '+details if details else '')+'\n')
    sys.stdout.flush()


def safe_message(value, secrets=()):
    if not isinstance(value, str):
        return None
    for secret in secrets:
        if isinstance(secret, str) and secret:
            value = value.replace(secret, '[redacted]')
    value = re.sub(r'https?://\S+', '[url omitted]', value, flags=re.I)
    value = re.sub(r'\bBearer\s+\S+', 'Bearer [redacted]', value, flags=re.I)
    value = re.sub(r'\b(access_token|refresh_token|client_secret|code_verifier|code)\b[\s"\x27:=]+[^\s,;}]+',
                   r'\1=[redacted]', value, flags=re.I)
    return ' '.join(value.split())[:240]


def api_error(response, secrets=()):
    """Only selected error fields; never dump headers, URLs or response text."""
    try:
        data = response.json()
    except (ValueError, TypeError):
        return {}
    error = data.get('error') if isinstance(data, dict) else None
    if isinstance(error, str) and error in ('invalid_grant', 'invalid_client', 'invalid_request',
            'invalid_scope', 'unsupported_grant_type', 'server_error', 'temporarily_unavailable', 'access_denied'):
        return {'error': error}
    if not isinstance(error, dict):
        return {}
    return {key: safe_message(error[key], secrets) for key in ('reason', 'message')
            if isinstance(error.get(key), str)}


@contextmanager
def request(session, method, url, *, label, area='API', secrets=(), metadata=None, timeout=(3, 5), **kwargs):
    """Log one result per request and close every response, including failures."""
    started = time.monotonic()
    metadata = metadata or {}
    try:
        response = session.request(method, url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        log(area, label+' failed', error=type(exc).__name__,
            elapsed_ms=round((time.monotonic()-started)*1000), **metadata)
        service = 'authorization service' if area == 'auth' else 'Web API'
        raise SpotifyError('Cannot reach Spotify '+service+'.') from exc
    try:
        fields = api_error(response, secrets) if response.status_code >= 400 else {}
        log(area, label+' response', status=response.status_code,
            elapsed_ms=round((time.monotonic()-started)*1000), **metadata, **fields)
        yield response, fields
    finally:
        response.close()
