"""Receive local hooks independently of potentially slow lyric lookups."""
import errno
import json
from pathlib import Path
import queue
import socket
import stat
import threading
import time

from .api import Lrclib, LookupError
from .cache import DelaySettings, LyricsCache
from .events import EVENTS, Playback
from .lrc import Lyrics


class LyricsController:
    def __init__(self, socket_path, cache_dir, timeout=5, retry=30, delay_ms=0, delay_step_ms=100,
                 song_info_seconds=5):
        self.path = Path(socket_path)
        self.retry, self.delay_ms = retry, delay_ms
        self.default_delay_ms = delay_ms
        self.delay_step_ms = delay_step_ms
        self.delay_info_until = 0.0
        self.song_info_seconds = max(0, song_info_seconds)
        self.song_info_text = ""
        self.song_info_started_at = float("-inf")
        self.song_info_until = 0.0
        self.lookup_complete = False
        self.stop = threading.Event()
        self.guard = threading.Lock()
        self.playback = Playback()
        self.lyrics = Lyrics()
        self.commands = queue.Queue(maxsize=1)
        self.client = Lrclib(timeout, retry)
        self.cache = LyricsCache(cache_dir, self.client)
        self.delay_settings = DelaySettings(cache_dir)
        self.song_delays = {}
        self.pending_delays = {}
        self.delay_command = None
        self.delay_wake = threading.Event()
        self.socket = None
        self.socket_inode = None
        self.threads = []
        self.first_event = False
        self.wait_notice = False
        self.started_at = 0.0

    def start(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                if not stat.S_ISSOCK(self.path.stat().st_mode):
                    raise OSError("Event path exists and is not a socket")
                # Do not unlink another running receiver. Only remove a stale
                # socket left behind by an interrupted visualizer.
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
                    probe.settimeout(.05)
                    try:
                        probe.sendto(b"{}", str(self.path))
                    except OSError as exc:
                        if exc.errno != errno.ECONNREFUSED:
                            raise
                        self.path.unlink()
                    else:
                        raise OSError("Another lyric receiver is already using the socket")
            self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.socket.bind(str(self.path))
            self.socket_inode = self.path.stat().st_ino
            # Raspotify and the visualizer use different service accounts.
            # The shared parent directory already limits access (0770).
            self.path.chmod(0o666)
            self.socket.settimeout(.2)
        except OSError as exc:
            print(f"Lyrics unavailable: {exc}. Check {self.path} and service permissions.", flush=True)
            self.close()
            return False
        self.started_at = time.monotonic()
        print(f"Lyrics: listening for librespot hooks at {self.path}; cache {self.cache.directory.resolve()}", flush=True)
        self.threads = [threading.Thread(target=self._receive, name="lyrics-events", daemon=True),
                        threading.Thread(target=self._lookup, name="lyrics-lookup", daemon=True),
                        threading.Thread(target=self._delay_io, name="lyrics-delays", daemon=True)]
        for thread in self.threads:
            thread.start()
        return True

    def handle(self, event, now=None):
        now = time.monotonic() if now is None else now
        kind = event.get("PLAYER_EVENT") if isinstance(event, dict) else None
        relevant = isinstance(kind, str) and kind in EVENTS
        if relevant and not self.first_event:
            self.first_event = True
            print(f"Lyrics: first librespot hook received ({kind}).", flush=True)
        clock_message = None
        with self.guard:
            generation = self.playback.generation
            lookup = self.playback.apply(event, now)
            if generation != self.playback.generation:
                self.lyrics = Lyrics()
                self.lookup_complete = False
                self.song_info_text = ""
                self.song_info_until = 0.0
                self.delay_ms = self.default_delay_ms
                self.delay_info_until = 0.0
            command = (self.playback.generation, self.playback.track) if lookup else None
            if command is not None:
                track = command[1]
                self.song_info_text = f"{track.title} - {track.artist} - {track.album}"
                self.song_info_started_at = self.playback.last_event
                self.song_info_until = self.song_info_started_at + self.song_info_seconds
                track_id = command[1].id
                self.delay_ms = self.song_delays.get(track_id, self.default_delay_ms)
                self.delay_command = command
            if relevant and kind in ("playing", "paused", "seeked", "position_correction",
                                     "loading", "stopped", "end_of_track", "session_disconnected"):
                track = self.playback.track
                clock_message = (f"Lyrics: clock after {kind} hook ({event.get('TRACK_ID', '-')}); "
                                 f"current={track.id if track else '-'}, "
                                 f"runtime={self.playback.playback_id or '-'}, "
                                 f"positioned={self.playback.positioned}, playing={self.playback.playing}, "
                                 f"position={self.playback.position(now):.0f} ms, delay={self.delay_ms:+d} ms")
        if clock_message:
            print(clock_message, flush=True)
        if command is not None:
            self.delay_wake.set()
            print(f"Lyrics: track metadata accepted ({command[1].id}); scheduling lookup.", flush=True)
            try:
                self.commands.get_nowait()
            except queue.Empty:
                pass
            self.commands.put_nowait(command)
        elif kind == "track_changed":
            print("Lyrics: track_changed ignored; check ITEM_TYPE=Track, TRACK_ID, NAME, "
                  "ARTISTS, DURATION_MS and event timestamp.", flush=True)

    def is_playing(self, now):
        """Keep power management aware of playback through silent song passages."""
        with self.guard:
            return bool(self.playback.track and self.playback.playing
                        and self.playback.positioned
                        and self.playback.position(now) < self.playback.track.duration_ms)

    def _check_waiting(self, now):
        if not self.wait_notice and now - self.started_at >= 30:
            with self.guard:
                have_track = self.playback.track is not None
            if not self.first_event:
                print("Lyrics: no librespot hooks received after 30 seconds. Check LIBRESPOT_ONEVENT, "
                      "the installed hook and raspotify journal; then restart Raspotify.", flush=True)
            elif not have_track:
                print("Lyrics: hooks received but no usable track metadata yet. Change tracks and "
                      "check the installed hook and librespot version (0.5 or newer).", flush=True)
            self.wait_notice = True

    def _receive(self):
        while not self.stop.is_set():
            try:
                data = self.socket.recv(65536)
                event = json.loads(data)
                self.handle(event)
            except (ValueError, UnicodeError):
                continue
            except socket.timeout:
                self._check_waiting(time.monotonic())
                continue
            except OSError:
                if not self.stop.is_set():
                    print("Lyrics: event socket closed unexpectedly.", flush=True)
                break

    def _current(self, command):
        with self.guard:
            return command[0] == self.playback.generation and command[1] == self.playback.track

    def _publish(self, command, lyrics):
        message = f"Lyrics: discarded stale lookup ({command[1].id})."
        with self.guard:
            if (not self.stop.is_set() and command[0] == self.playback.generation
                    and command[1] == self.playback.track):
                self.lyrics = lyrics
                self.lookup_complete = True
                first = f"{lyrics.times[0]} ms" if lyrics.times else "none"
                message = (f"Lyrics: ready ({command[1].id}); {len(lyrics.times)} timed entries, "
                           f"first cue={first}, positioned={self.playback.positioned}, "
                           f"playing={self.playback.playing}, delay={self.delay_ms:+d} ms")
        print(message, flush=True)

    def _lookup(self):
        pending, due = None, 0.0
        try:
            while not self.stop.is_set():
                try:
                    pending = self.commands.get(timeout=.1)
                    due = 0.0
                except queue.Empty:
                    pass
                if pending is None or not self._current(pending):
                    pending = None
                    continue
                if time.monotonic() < due:
                    continue
                try:
                    lyrics = self.cache.get(pending[1])
                except LookupError as exc:
                    due = time.monotonic() + max(.3, exc.retry_after)
                    print(f"Lyrics: {exc}; will retry in the background.", flush=True)
                except Exception:
                    # An optional feature must not take down audio or leave its
                    # worker dead after a malformed cache/network response.
                    due = time.monotonic() + self.retry
                    print("Lyrics: lookup failed; will retry in the background.", flush=True)
                else:
                    self._publish(pending, lyrics)
                    pending = None
        finally:
            self.client.close()

    def line(self, now=None):
        now = time.monotonic() if now is None else now
        with self.guard:
            track = self.playback.track
            if track is None or not self.playback.positioned:
                return ""
            position = self.playback.position(now)
            if position >= track.duration_ms:
                return ""
            # Pausing holds the selected entry, including its configured delay.
            return self.lyrics.at(position - self.delay_ms)

    def top_text(self, now, delay_text=None, delay_changed_at=float("-inf")):
        """The newest banner owns the shared row, even after its timer expires."""
        with self.guard:
            if not self.playback.track or not self.song_info_text:
                return delay_text
            if delay_changed_at >= self.song_info_started_at:
                self.song_info_until = 0.0
                return delay_text
            if now < self.song_info_until:
                return self.song_info_text
        return None

    def status(self, now=None):
        now = time.monotonic() if now is None else now
        with self.guard:
            if (self.playback.track and self.lookup_complete and not self.lyrics.times
                    and now < self.song_info_started_at + self.song_info_seconds):
                return "(no synced lyrics available)"
        return None

    def adjust_delay(self, button, now=None):
        if button not in ("left", "right"):
            return
        now = time.monotonic() if now is None else now
        with self.guard:
            if self.playback.track is None:
                return
            self.delay_ms += self.delay_step_ms if button == "right" else -self.delay_step_ms
            self.delay_info_until = now + 2
            delay = self.delay_ms
            track_id = self.playback.track.id
            self.song_delays[track_id] = delay
            self.pending_delays[track_id] = delay
        self.delay_wake.set()
        print(f"Lyrics delay: {delay:+d} ms", flush=True)

    def _sync_delays(self):
        """One disk batch; never called by the display or event receiver."""
        with self.guard:
            writes, self.pending_delays = self.pending_delays, {}
            command, self.delay_command = self.delay_command, None
        success = True
        for track_id, delay in writes.items():
            try:
                self.delay_settings.save(track_id, delay)
                print(f"Lyrics: saved delay ({track_id}): {delay:+d} ms", flush=True)
            except OSError:
                success = False
                with self.guard:
                    self.pending_delays.setdefault(track_id, self.song_delays[track_id])
                print(f"Lyrics: cannot save song delay in {self.delay_settings.directory}; "
                      "check permissions and disk space. Keeping it in memory and retrying.", flush=True)
        if command is not None and self._current(command):
            track_id = command[1].id
            delay = self.delay_settings.get(track_id, self.default_delay_ms)
            with self.guard:
                # A remote adjustment made during the disk read always wins.
                if track_id not in self.song_delays:
                    self.song_delays[track_id] = delay
                if command[0] == self.playback.generation and command[1] == self.playback.track:
                    self.delay_ms = self.song_delays[track_id]
                    print(f"Lyrics: restored song delay ({track_id}): {self.delay_ms:+d} ms", flush=True)
        return success

    def _delay_io(self):
        while True:
            self.delay_wake.wait(.1)
            self.delay_wake.clear()
            success = self._sync_delays()
            if self.stop.is_set():
                with self.guard:
                    more_work = bool(self.pending_delays) or self.delay_command is not None
                if not success or not more_work:
                    return
            if not success:
                self.stop.wait(1)

    def delay_info(self, now):
        with self.guard:
            if now < self.delay_info_until:
                return f"lyrics delay: {self.delay_ms:+d} ms"
        return None

    def close(self):
        self.stop.set()
        self.delay_wake.set()
        if self.socket is not None:
            self.socket.close()
        for thread in self.threads:
            if thread.ident is not None:
                thread.join(timeout=1)
        if not self.threads:
            self.client.close()
        if self.socket_inode is not None:
            inode, self.socket_inode = self.socket_inode, None
            try:
                if self.path.stat().st_ino == inode:
                    self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                print(f"Lyrics: could not remove {self.path}; check directory permissions.", flush=True)
