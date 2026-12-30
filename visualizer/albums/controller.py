"""One background worker, current/next frames only, independent of Picker."""
import threading
import time

import requests

from .api import AlbumError, Cancelled, RateLimited, fetch_album, fetch_frame, load_settings
from ..state import DisplayState


class SharedAlbums:
    def __init__(self, path, size, interval=30):
        self.path, self.size = path, size
        self.default_interval = interval
        self.condition = threading.Condition()
        self.stopped = False
        self.active = False
        self.albums = ()
        self.index = 0
        self.generation = 0
        self.state = DisplayState(0, interval=interval)
        self.urls = ()
        self.ready = {}
        self.failed = set()
        self.title = 'Shared albums'
        self.message = 'Loading albums…'
        self.info_until = 0
        self.refresh_at = self.retry_at = 0
        self.rate_limit_until = 0
        self.config_error = None
        self.thread = threading.Thread(target=self._run, daemon=True, name='shared-albums')

    def start(self):
        self.thread.start()

    def close(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        if self.thread.ident is not None:
            self.thread.join(timeout=1)

    def set_active(self, active):
        with self.condition:
            if active != self.active:
                self.active = active
                now = time.monotonic()
                wanted = self._wanted()
                ready = bool(wanted and wanted[0] in self.ready)
                self.state.next_photo_at = now + self.state.interval if ready else float('inf')
                self.info_until = now + 2 if ready else float('inf')
                self.condition.notify_all()

    def _select(self, index, now):
        self.index = index % len(self.albums)
        self.generation += 1
        self.title = self.albums[self.index].title or f'Album {self.index + 1}'
        self.urls = ()
        self.ready.clear()
        self.failed.clear()
        self.state.set_photos(0, now)
        self.refresh_at = self.retry_at = 0
        self.info_until = float('inf')  # Show the title for two seconds after loading.
        self.message = 'Loading photos…'
        print(f'Shared albums: selected album={self.index + 1}/{len(self.albums)}', flush=True)

    def button(self, button, now):
        with self.condition:
            if button in ('up', 'down') and self.albums:
                self._select(self.index + (-1 if button == 'up' else 1), now)
            elif button in ('left', 'right') and self.urls:
                step = -1 if button == 'left' else 1
                self.state.step_photo(step)
                self._skip_failed(step)
                self.state.next_photo_at = float('inf')
                self._trim()
            self.condition.notify_all()

    def _wanted(self):
        if not self.urls:
            return ()
        order, index = self.state.photo_order, self.state.photo_index
        return (self.urls[order[index]], self.urls[order[(index + 1) % len(order)]])

    def _trim(self):
        wanted = self._wanted()
        self.ready = {url: frame for url, frame in self.ready.items() if url in wanted}

    def _skip_failed(self, step=1):
        if not self.urls or len(self.failed) == len(self.urls):
            return
        # A wrap can reshuffle failed images ahead of the remaining good ones.
        skipped = False
        for _ in range(2 * len(self.urls)):
            if self._wanted()[0] not in self.failed:
                break
            self.state.step_photo(step)
            self.state.next_photo_at = float('inf')
            skipped = True
        if skipped:
            self._trim()

    def snapshot(self, now):
        """Nonblocking display state; the timer starts when a photo is ready."""
        with self.condition:
            self._skip_failed()
            wanted = self._wanted()
            if self.active and wanted and wanted[0] in self.ready:
                if self.state.advance_photo(now):
                    self._skip_failed()
                    self._trim()
                    self.state.next_photo_at = float('inf')
                    self.condition.notify_all()
                    wanted = self._wanted()
                if wanted[0] in self.ready and self.state.next_photo_at == float('inf'):
                    self.state.next_photo_at = now + self.state.interval
            frame = self.ready.get(wanted[0]) if wanted else None
            if frame is not None and self.info_until == float('inf'):
                self.info_until = now + 2
            label = f'{self.index + 1}/{len(self.albums)}  {self.title}' if self.albums and now < self.info_until else None
            return frame, self.title, self.message, label

    def _load(self, now):
        try:
            albums, interval = load_settings(self.path, self.default_interval)
        except (OSError, ValueError):
            message = 'Check user/albums.json: use an albums list of Google Photos share links.'
            with self.condition:
                if self.config_error != message:
                    print(f'Shared albums: {message}', flush=True)
                self.config_error = self.message = message
            return
        with self.condition:
            self.config_error = None
            if interval != self.state.interval:
                self.state.interval = interval
                self.state.next_photo_at = now + interval
            if albums != self.albums:
                previous = self.albums[self.index].url if self.albums else None
                self.albums = albums
                if albums:
                    index = next((i for i, album in enumerate(albums) if album.url == previous), 0)
                    self._select(index, now)
                else:
                    self.generation += 1
                    self.urls = ()
                    self.ready.clear()
            if not albums:
                self.title = 'No shared albums configured'
                self.message = 'Add album links to user/albums.json.'

    def _job(self, now):
        if not self.albums or now < max(self.retry_at, self.rate_limit_until):
            return None
        if now >= self.refresh_at:
            return 'album', self.generation, self.albums[self.index]
        self._skip_failed()
        for url in self._wanted():
            if url not in self.ready and url not in self.failed:
                return 'photo', self.generation, url
        return None

    def _cancelled(self, generation):
        with self.condition:
            return self.stopped or not self.active or self.generation != generation

    def _execute(self, session, job):
        kind, generation, value = job
        cancelled = lambda: self._cancelled(generation)
        if cancelled():
            return
        try:
            result = (fetch_album(session, value, cancelled) if kind == 'album'
                      else fetch_frame(session, value, self.size, cancelled))
        except Cancelled:
            return
        except Exception as exc:
            # Never log links, signed image URLs or raw transport exceptions.
            message = str(exc) if isinstance(exc, AlbumError) else 'Could not load photos; retrying later.'
            with self.condition:
                if cancelled():
                    return
                print(f'Shared albums: album={self.index + 1} {kind} failed: {message}', flush=True)
                self.message = message
                self.retry_at = time.monotonic() + (exc.retry_after if isinstance(exc, AlbumError) else 60)
                if isinstance(exc, RateLimited):
                    self.rate_limit_until = self.retry_at
                if kind == 'photo' and not isinstance(exc, RateLimited):
                    self.failed.add(value)
                    wanted = self._wanted()
                    if wanted and wanted[0] == value:
                        self.state.step_photo(1)
                        self.state.next_photo_at = float('inf')
                        self._trim()
                    # Other pictures may still work; rate limits retain the current photo.
                    self.retry_at = time.monotonic() + 1
                    if len(self.failed) == len(self.urls):
                        self.refresh_at = self.retry_at = time.monotonic() + 60
            return
        with self.condition:
            if cancelled():
                return
            now = time.monotonic()
            self.retry_at = 0
            if kind == 'album':
                title, urls = result
                self.title = self.albums[self.index].title or title or f'Album {self.index + 1}'
                if urls != self.urls:
                    self.urls = urls
                    self.state.set_photos(len(urls), now)
                    self.state.next_photo_at = float('inf')
                    self._trim()
                self.failed.clear()
                self.refresh_at = now + 6 * 3600
                print(f'Shared albums: album={self.index + 1} loaded photos={len(urls)}', flush=True)
            elif value in self._wanted():
                self.ready[value] = result
            self.message = ''

    def _run(self):
        next_config = 0
        with requests.Session() as session:
            while True:
                with self.condition:
                    if self.stopped:
                        return
                    if not self.active:
                        self.condition.wait(timeout=1)
                        continue
                now = time.monotonic()
                if now >= next_config:
                    self._load(now)
                    next_config = now + 5
                with self.condition:
                    job = self._job(now) if self.active else None
                    if job is None:
                        self.condition.wait(timeout=.25)
                        continue
                self._execute(session, job)
