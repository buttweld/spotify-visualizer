"""Read public share pages without OAuth; no private Google API is used.

The embedded image/dimensions approach follows Framkenstein/photoframe:
https://github.com/Framkenstein/photoframe/blob/main/scrape.py
Google's page format is undocumented and can change.
"""
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
import math
import re
from urllib.parse import urlparse

import requests

from ..photos.render import photo_frame
from ..settings import read_config

USER_AGENT = 'Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'
PHOTO = re.compile(r'"(https://lh[3-6]\.googleusercontent\.com/(?:pw/)?[\w/-]{20,})(?:=[^"]*)?"\s*,\s*(\d+)\s*,\s*(\d+)')


class AlbumError(Exception):
    def __init__(self, message, retry_after=60):
        super().__init__(message)
        self.retry_after = retry_after


class Cancelled(Exception):
    pass


class RateLimited(AlbumError):
    pass


@dataclass(frozen=True)
class Album:
    url: str
    title: str = ''


def load_settings(path, default_interval=30):
    data = read_config(path)
    interval = data.get('interval_seconds', default_interval)
    if (isinstance(interval, bool) or not isinstance(interval, (int, float))
            or not math.isfinite(interval) or not 5 <= interval <= 86400):
        raise ValueError('interval_seconds must be between 5 and 86400')
    entries = data.get('albums')
    if not isinstance(entries, list):
        raise ValueError('albums must be a list of album objects')
    albums = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('url'), str):
            raise ValueError('Each album needs a url and an optional title')
        url = entry['url'].strip()
        parsed = urlparse(url)
        if (parsed.scheme != 'https' or parsed.netloc not in ('photos.app.goo.gl', 'photos.google.com')
                or not parsed.path.strip('/')
                or (parsed.netloc == 'photos.google.com' and not parsed.path.startswith('/share/'))):
            raise ValueError('Use a Google Photos HTTPS shared-album link')
        title = entry.get('title', '')
        if not isinstance(title, str):
            raise ValueError('Album title must be text; omit it for automatic detection')
        if url not in {album.url for album in albums}:
            albums.append(Album(url, ' '.join(title.split())[:160]))
    return tuple(albums), interval


class _Title(HTMLParser):
    title = ''

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'meta' and attrs.get('property') == 'og:title':
            self.title = attrs.get('content', '').strip()


def parse_album(html):
    title = _Title()
    title.feed(html)
    # Escaped slashes occur in some versions of Google's embedded JSON.
    photos = dict.fromkeys(url for url, w, h in PHOTO.findall(html.replace(r'\/', '/'))
                           if int(w) >= 300 and int(h) >= 300)
    if not photos:
        raise AlbumError('No photos found. Check link sharing or try another album.')
    return ' '.join(title.title.split())[:160], tuple(photos)


def _read(session, url, limit, cancelled):
    if cancelled():
        raise Cancelled()
    try:
        with session.get(url, headers={'User-Agent': USER_AGENT}, timeout=(3, 10), stream=True) as response:
            if response.status_code == 429:
                try:
                    delay = float(response.headers.get('Retry-After', 60))
                    delay = max(60, delay) if math.isfinite(delay) else 60
                except (TypeError, ValueError):
                    delay = 60
                raise RateLimited('Google is rate limiting requests; retrying later.', delay)
            if response.status_code != 200:
                raise AlbumError(f'Google returned HTTP {response.status_code}. Check album sharing.')
            data = bytearray()
            for chunk in response.iter_content(64 * 1024):
                if cancelled():
                    raise Cancelled()
                data.extend(chunk)
                if len(data) > limit:
                    raise AlbumError('Google response is too large to load safely.')
            return bytes(data)
    except requests.RequestException:
        # Exceptions can contain private album links and signed image URLs.
        raise AlbumError('Cannot reach Google Photos; check the network.') from None


def fetch_album(session, album, cancelled=lambda: False):
    return parse_album(_read(session, album.url, 32 * 1024 * 1024, cancelled).decode('utf-8', errors='replace'))


def fetch_frame(session, url, size, cancelled=lambda: False):
    data = _read(session, f'{url}=w{size[0]}-h{size[1]}', 24 * 1024 * 1024, cancelled)
    try:
        return photo_frame(BytesIO(data), size)
    except (OSError, ValueError):
        raise AlbumError('A photo could not be decoded; skipping it.') from None
