import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np
import requests

from visualizer import config
from visualizer.lyrics.api import Lrclib, LookupError, retry_seconds
from visualizer.lyrics.cache import DelaySettings, LyricsCache
from visualizer.lyrics.controller import LyricsController
from visualizer.lyrics.events import Playback, Track
from visualizer.lyrics.lrc import parse_lrc
from visualizer.lyrics.render import LyricBlock, text_width, wrap_text
from visualizer.render import Spectrum

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lyrics_hook", ROOT / "scripts/librespot_event.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
TRACK = Track("track-a", "Test Song", "Test Artist", "Test Album", 180000)
RECORD = {"id": 42, "instrumental": False, "syncedLyrics": "[00:01.00]First\n[00:03]Second\n[00:05]"}


def event(kind, at=100., track_id="track-a", **fields):
    data = {"PLAYER_EVENT": kind, "TRACK_ID": track_id, "at": at}
    if kind == "track_changed":
        data.update(ITEM_TYPE="Track", NAME="Test Song", ARTISTS="Test Artist\nGuest", ALBUM="Test Album", DURATION_MS="180000")
    data.update(fields)
    return data


def eventually(predicate, timeout=2):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return True
        threading.Event().wait(.01)
    return False


class LrcTests(unittest.TestCase):
    def test_timestamps_duplicates_blanks_and_boundaries(self):
        lyrics = parse_lrc("[ar:Artist]\nBad line\n[00:03]last\n[00:01.5][00:02.050]repeat\n[00:03.00]voice two\n[00:04]\n[00:99]bad")
        self.assertEqual(lyrics.times, (1500, 2050, 3000, 4000))
        self.assertEqual(lyrics.at(1499), "")
        self.assertEqual(lyrics.at(1500), "repeat")
        self.assertEqual(lyrics.at(2050), "repeat")
        self.assertEqual(lyrics.at(3000), "last voice two")
        self.assertEqual(lyrics.at(4000), "")

    def test_offset_and_word_tags(self):
        lyrics = parse_lrc("\ufeff[offset:+200]\n[00:01.20]<00:01.20>Hello <00:01.50>world")
        self.assertEqual(lyrics.times, (1000,))
        self.assertEqual(lyrics.at(1000), "Hello world")
        self.assertEqual(parse_lrc("[00:01]hi\n[offset:-500]").times, (1500,))
        self.assertEqual(parse_lrc(None).texts, ())


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.state = Playback()
        self.assertTrue(self.state.apply(event("track_changed"), 100))
        self.assertEqual(self.state.track.artist, "Test Artist")

    def test_play_pause_seek_resume_and_correction(self):
        self.state.apply(event("playing", POSITION_MS="1000"), 100)
        self.assertEqual(self.state.position(102), 3000)
        self.state.apply(event("paused", 102, POSITION_MS="3000"), 102)
        self.assertEqual(self.state.position(120), 3000)
        self.state.apply(event("seeked", 103, POSITION_MS="1000"), 103)
        self.assertFalse(self.state.playing)
        self.assertEqual(self.state.position(120), 1000)
        self.state.apply(event("playing", 104, POSITION_MS="1000"), 104)
        self.state.apply(event("position_correction", 105, POSITION_MS="500"), 105)
        self.assertTrue(self.state.playing)
        self.assertEqual(self.state.position(106), 1500)
        self.assertEqual(self.state.position(1000), 180000)

    def test_repeat_stale_foreign_and_preload_events(self):
        self.state.apply(event("playing", 100, POSITION_MS="2000"), 100)
        self.state.apply(event("paused", 101, "other", POSITION_MS="8000"), 101)
        self.state.apply(event("preloading", 102, "other"), 102)
        self.assertTrue(self.state.playing)
        self.state.apply(event("paused", 99, POSITION_MS="8000"), 102)
        self.assertTrue(self.state.playing)
        generation = self.state.generation
        self.assertTrue(self.state.apply(event("track_changed", 103), 103))
        self.assertGreater(self.state.generation, generation)
        self.assertEqual(self.state.position(110), 0)
        self.assertFalse(self.state.positioned)

    def test_stop_loading_disconnect_and_episodes_clear(self):
        for kind in ("stopped", "end_of_track", "unavailable", "loading", "session_disconnected"):
            with self.subTest(kind=kind):
                self.state.apply(event("track_changed", 104), 104)
                self.state.apply(event(kind, 105), 105)
                self.assertIsNone(self.state.track)
        self.state.apply(event("track_changed", 106, ITEM_TYPE="Episode"), 106)
        self.assertIsNone(self.state.track)

    def test_malformed_events_leave_clock_intact(self):
        for data in ([], {}, {"PLAYER_EVENT": []}, event("playing", POSITION_MS="bad"),
                     event("track_changed", ITEM_TYPE=[]), event("track_changed", DURATION_MS="bad"),
                     event("track_changed", float("nan")), event("track_changed", 10000)):
            with self.subTest(data=data):
                self.assertFalse(self.state.apply(data, 100))
                self.assertEqual(self.state.track.id, "track-a")

    def test_loading_id_associates_different_metadata_id_and_all_clock_events(self):
        runtime_id = "16Elz7HJPLZPMylp13ewxv"
        metadata_id = "36AY05TRGH2CXGYiKjCZ8B"
        self.state.apply(event("loading", 101, runtime_id), 101)
        self.assertTrue(self.state.apply(event("track_changed", 102, metadata_id), 102))
        self.assertEqual(self.state.track.id, metadata_id)
        self.assertEqual(self.state.playback_id, runtime_id)
        self.state.apply(event("playing", 103, runtime_id, POSITION_MS="0"), 103)
        self.assertTrue(self.state.positioned)
        self.assertEqual(self.state.position(105), 2000)
        self.state.apply(event("seeked", 106, runtime_id, POSITION_MS="60000"), 106)
        self.assertEqual(self.state.position(107), 61000)
        self.state.apply(event("paused", 108, runtime_id, POSITION_MS="62000"), 108)
        self.assertEqual(self.state.position(120), 62000)
        self.state.apply(event("position_correction", 109, runtime_id, POSITION_MS="61000"), 109)
        self.assertFalse(self.state.playing)
        self.state.apply(event("playing", 110, runtime_id, POSITION_MS="61000"), 110)
        self.state.apply(event("end_of_track", 111, runtime_id), 111)
        self.assertIsNone(self.state.track)
        self.assertIsNone(self.state.playback_id)

    def test_gapless_first_playing_or_paused_binds_once_without_learning_from_seek(self):
        self.state.apply(event("seeked", 101, "unrelated", POSITION_MS="9999"), 101)
        self.assertFalse(self.state.positioned)
        self.assertIsNone(self.state.playback_id)
        self.state.apply(event("playing", 102, "runtime-a", POSITION_MS="1000"), 102)
        self.assertEqual(self.state.playback_id, "runtime-a")
        self.assertTrue(self.state.playing)
        self.state.apply(event("paused", 103, "unrelated", POSITION_MS="9999"), 103)
        self.assertTrue(self.state.playing)
        self.state.apply(event("preloading", 104, "unrelated"), 104)
        self.assertEqual(self.state.playback_id, "runtime-a")
        self.state.apply(event("track_changed", 105, "metadata-b"), 105)
        self.state.apply(event("paused", 104, "runtime-a", POSITION_MS="9999"), 105)
        self.assertIsNone(self.state.playback_id)  # stale timestamp cannot bind
        self.state.apply(event("paused", 106, "runtime-b", POSITION_MS="500"), 106)
        self.assertEqual(self.state.playback_id, "runtime-b")
        self.assertEqual(self.state.position(120), 500)
        self.state.apply(event("session_disconnected", 107), 107)
        self.assertIsNone(self.state.playback_id)

    def test_loading_association_rejects_unrelated_playing_and_is_not_carried_to_next_song(self):
        self.state.apply(event("loading", 101, "runtime-a"), 101)
        self.state.apply(event("track_changed", 102), 102)
        self.state.apply(event("playing", 103, "unrelated", POSITION_MS="0"), 103)
        self.assertFalse(self.state.positioned)
        self.state.apply(event("track_changed", 104, "track-b"), 104)
        self.assertIsNone(self.state.playback_id)
        self.state.apply(event("playing", 105, "runtime-b", POSITION_MS="bad"), 105)
        self.assertIsNone(self.state.playback_id)  # malformed event cannot bind


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.response = self.session.get.return_value
        self.response.status_code = 200
        self.response.json.return_value = RECORD
        self.client = Lrclib(session=self.session)

    def test_metadata_lookup_headers_and_timeout(self):
        self.assertEqual(self.client.get(TRACK), RECORD)
        args = self.session.get.call_args
        self.assertEqual(args.kwargs["params"], {"track_name": "Test Song", "artist_name": "Test Artist",
                                               "album_name": "Test Album", "duration": 180.0})
        self.assertIn("SpotifyVisualizer", args.kwargs["headers"]["User-Agent"])
        self.assertEqual(args.kwargs["timeout"], (5, 5))
        with self.assertRaises(LookupError):
            self.client.get(TRACK)
        self.assertEqual(self.session.get.call_count, 1)

    def test_not_found_and_bad_payload(self):
        self.response.status_code = 404
        self.assertIsNone(self.client.get(TRACK))
        self.client.next_request = 0
        self.response.status_code = 200
        self.response.json.return_value = {"instrumental": False, "syncedLyrics": []}
        with self.assertRaises(LookupError):
            self.client.get(TRACK)

    def test_rate_limit_prevents_new_requests_and_preserves_retry_after(self):
        self.response.status_code = 429
        self.response.headers = {"Retry-After": "120"}
        with patch("visualizer.lyrics.api.time.monotonic", return_value=100):
            with self.assertRaises(LookupError) as error:
                self.client.get(TRACK)
            self.assertEqual(error.exception.retry_after, 120)
            with self.assertRaises(LookupError):
                self.client.get(TRACK)
        self.assertEqual(self.session.get.call_count, 1)
        with patch("visualizer.lyrics.api.time.time", return_value=0):
            self.assertEqual(retry_seconds("Thu, 01 Jan 1970 00:02:00 GMT"), 120)
        self.assertEqual(retry_seconds("invalid"), 30)
        self.assertEqual(retry_seconds("nan"), 30)

    def test_timeout_is_retryable(self):
        self.session.get.side_effect = requests.Timeout()
        with self.assertRaises(LookupError):
            self.client.get(TRACK)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.client = Mock()
        self.client.get.return_value = RECORD
        self.cache = LyricsCache(self.directory.name, self.client)

    def test_atomic_save_and_offline_reuse_indefinitely(self):
        lyrics = self.cache.get(TRACK)
        self.assertEqual(lyrics.at(1000), "First")
        self.client.get.side_effect = LookupError("offline")
        with patch("visualizer.lyrics.cache.time.time", return_value=time.time() + 100000000):
            self.assertEqual(self.cache.get(TRACK), lyrics)
        self.assertEqual(self.client.get.call_count, 1)
        self.assertEqual(len(list(Path(self.directory.name).iterdir())), 1)

    def test_corruption_is_refetched_and_metadata_has_separate_keys(self):
        self.cache.path(TRACK).write_text("{")
        self.assertEqual(self.cache.get(TRACK).at(3000), "Second")
        other = Track(TRACK.id, TRACK.title, TRACK.artist, "Live Album", 200000)
        self.assertNotEqual(self.cache.path(TRACK), self.cache.path(other))

    def test_negative_cache_rechecked_later_but_not_http_errors(self):
        self.client.get.return_value = None
        self.assertEqual(self.cache.get(TRACK).texts, ())
        self.cache.get(TRACK)
        self.assertEqual(self.client.get.call_count, 1)
        with patch("visualizer.lyrics.cache.time.time", return_value=time.time() + 86401):
            self.client.get.return_value = RECORD
            self.assertEqual(self.cache.get(TRACK).at(1000), "First")
        self.assertEqual(self.client.get.call_count, 2)
        self.cache.path(TRACK).unlink()
        self.client.get.side_effect = LookupError("offline")
        with self.assertRaises(LookupError):
            self.cache.get(TRACK)
        self.assertFalse(self.cache.path(TRACK).exists())

    def test_write_failure_keeps_fetched_lyrics(self):
        with patch("visualizer.lyrics.cache.tempfile.NamedTemporaryFile", side_effect=PermissionError):
            self.assertEqual(self.cache.get(TRACK).at(1000), "First")

    def test_plain_only_and_instrumental_results_stay_blank(self):
        for instrumental in (False, True):
            with self.subTest(instrumental=instrumental):
                self.cache.path(TRACK).unlink(missing_ok=True)
                self.client.get.return_value = {"instrumental": instrumental, "syncedLyrics": None,
                                                "plainLyrics": "No timestamps"}
                self.assertEqual(self.cache.get(TRACK).at(1000), "")
                self.assertEqual(self.cache.get(TRACK).at(100000), "")


class HookAndControllerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "events.sock"
        self.controller = LyricsController(self.path, Path(self.directory.name) / "cache")
        self.addCleanup(self.controller.close)

    def test_standalone_hook_filters_environment_and_missing_receiver_is_harmless(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(str(self.path))
            receiver.settimeout(1)
            env = dict(os.environ, PLAYER_EVENT="track_changed", TRACK_ID="track-a", NAME="Test Song",
                       ARTISTS="Test Artist", ALBUM="Test Album", DURATION_MS="180000",
                       SPOTIFY_VIS_LYRICS_SOCKET=str(self.path), PRIVATE_TEST_SECRET="do not forward")
            subprocess.run(["/usr/bin/python3", "-I", str(ROOT / "scripts/librespot_event.py")],
                           env=env, check=True, timeout=2, cwd="/tmp")
            data = json.loads(receiver.recv(65536))
            self.assertEqual(data["NAME"], "Test Song")
            self.assertNotIn("PRIVATE_TEST_SECRET", data)
            self.assertIsInstance(data["at"], float)
        self.path.unlink()
        self.assertFalse(hook.forward_event({"PLAYER_EVENT": "playing"}, self.path))
        self.assertFalse(hook.forward_event({"PLAYER_EVENT": "preloading"}, self.path))

    def test_clock_and_delay_select_only_current_line(self):
        self.controller.handle(event("track_changed"), 100)
        self.controller.lyrics = parse_lrc(RECORD["syncedLyrics"])
        self.assertEqual(self.controller.line(102), "")  # no position event yet
        self.controller.handle(event("playing", POSITION_MS="0"), 100)
        self.assertEqual(self.controller.line(100.9), "")
        self.assertEqual(self.controller.line(101), "First")
        self.assertEqual(self.controller.line(103), "Second")
        self.controller.handle(event("paused", 103, POSITION_MS="3000"), 103)
        self.assertEqual(self.controller.line(120), "Second")
        self.controller.delay_ms = 1000
        self.assertEqual(self.controller.line(120), "First")
        self.controller.handle(event("seeked", 104, POSITION_MS="6000"), 104)
        self.assertEqual(self.controller.line(120), "")

    def test_different_playback_and_metadata_ids_render_lyrics_and_preserve_cache_keys(self):
        runtime_id = "16Elz7HJPLZPMylp13ewxv"
        metadata_id = "36AY05TRGH2CXGYiKjCZ8B"
        self.controller.handle(event("loading", 100, runtime_id), 100)
        self.controller.handle(event("track_changed", 101, metadata_id), 101)
        command = self.controller.commands.get_nowait()
        self.controller._publish(command, parse_lrc("[00:00.55]Now\n[01:00]Later"))
        self.controller.handle(event("playing", 102, runtime_id, POSITION_MS="0"), 102)
        self.assertEqual(self.controller.line(103), "Now")
        frame = Spectrum(config.SPECTRUM_SIZE).render(np.zeros(config.BANDS), .04, self.controller.line(103))
        self.assertTrue(frame[:, :, :3].any())
        self.controller.handle(event("seeked", 104, runtime_id, POSITION_MS="61000"), 104)
        self.assertEqual(self.controller.line(104), "Later")
        self.controller.adjust_delay("left", 104)
        self.controller._sync_delays()
        self.assertEqual(self.controller.delay_settings.get(metadata_id, 0), -100)
        self.assertFalse(self.controller.delay_settings.path(runtime_id).exists())
        self.assertEqual(command[1].id, metadata_id)

    def test_track_banner_format_duration_and_new_track_priority(self):
        self.controller.handle(event("track_changed"), 100)
        title = "Test Song - Test Artist - Test Album"
        self.assertEqual(self.controller.top_text(100), title)
        self.assertEqual(self.controller.top_text(104.99), title)
        self.assertIsNone(self.controller.top_text(105))
        # A new track replaces a still-active older delay label.
        self.controller.handle(event("track_changed", 106, "track-b", NAME="New Song"), 106)
        self.assertEqual(self.controller.top_text(106, "spectrum delay: +300 ms", 105.5),
                         "New Song - Test Artist - Test Album")
        self.controller.handle(event("stopped", 107, "track-b"), 107)
        self.assertIsNone(self.controller.top_text(107))

    def test_delay_replaces_song_banner_permanently_and_timeout_config_applies(self):
        self.controller.song_info_seconds = 2
        self.controller.handle(event("track_changed"), 100)
        self.assertIsNotNone(self.controller.top_text(101.99))
        self.assertIsNone(self.controller.top_text(102))
        self.controller.handle(event("track_changed", 103), 103)
        self.assertEqual(self.controller.top_text(104, "lyrics delay: +100 ms", 104),
                         "lyrics delay: +100 ms")
        self.assertIsNone(self.controller.top_text(104.5, None, 104))
        self.assertIsNone(self.controller.top_text(104.5))  # overwritten banner cannot return
        self.controller.song_info_seconds = 0
        self.controller.handle(event("track_changed", 106), 106)
        self.assertIsNone(self.controller.top_text(106))

    def test_no_sync_status_uses_configured_track_timer_even_for_late_results(self):
        self.controller.song_info_seconds = 2
        self.controller.handle(event("track_changed"), 100)
        command = self.controller.commands.get_nowait()
        self.controller._publish(command, parse_lrc(None))
        self.assertEqual(self.controller.status(101.99), "(no synced lyrics available)")
        self.assertIsNone(self.controller.status(102))
        self.controller._publish(command, parse_lrc(None))  # later result must not restart timer
        self.assertIsNone(self.controller.status(110))
        self.controller.song_info_seconds = 0
        self.controller.handle(event("track_changed", 111), 111)
        self.controller._publish(self.controller.commands.get_nowait(), parse_lrc(None))
        self.assertIsNone(self.controller.status(111))

    def test_no_sync_status_only_after_current_lookup_completes(self):
        self.controller.handle(event("track_changed"), 100)
        self.assertIsNone(self.controller.status(102))
        old = self.controller.commands.get_nowait()
        self.controller._publish(old, parse_lrc(None))
        self.assertEqual(self.controller.status(102), "(no synced lyrics available)")
        self.assertEqual(self.controller.status(104.99), "(no synced lyrics available)")
        self.assertIsNone(self.controller.status(105))
        self.controller.handle(event("track_changed", 101, "track-b"), 101)
        current = self.controller.commands.get_nowait()
        self.assertIsNone(self.controller.status(102))
        self.controller._publish(old, parse_lrc(None))
        self.assertIsNone(self.controller.status(102))
        self.controller._publish(current, parse_lrc(RECORD["syncedLyrics"]))
        self.assertIsNone(self.controller.status(102))  # timed lyrics before first cue
        self.controller.handle(event("paused", 102, "track-b", POSITION_MS="6000"), 102)
        self.assertEqual(self.controller.line(102), "")
        self.assertIsNone(self.controller.status(102))  # a timed blank is not unavailable
        self.controller.handle(event("stopped", 103, "track-b"), 103)
        self.assertIsNone(self.controller.status(102))

    def test_remote_delay_steps_signed_timing_and_label_expiry(self):
        self.controller.default_delay_ms = -2000
        self.controller.handle(event("track_changed"), 100)
        self.controller.lyrics = parse_lrc(RECORD["syncedLyrics"])
        self.controller.handle(event("paused", POSITION_MS="900"), 100)
        self.assertEqual(self.controller.line(100), "First")
        self.assertIsNone(self.controller.delay_info(100))
        self.controller.adjust_delay("left", 100)
        self.assertEqual(self.controller.delay_ms, -2100)
        self.assertEqual(self.controller.line(100), "Second")
        self.assertEqual(self.controller.delay_info(101.99), "lyrics delay: -2100 ms")
        self.assertIsNone(self.controller.delay_info(102))
        self.controller.adjust_delay("right", 101)
        self.assertEqual(self.controller.delay_ms, -2000)
        self.assertEqual(self.controller.line(101), "First")
        self.assertEqual(self.controller.delay_info(102.99), "lyrics delay: -2000 ms")
        self.assertIsNone(self.controller.delay_info(103))
        self.controller.adjust_delay("up", 104)
        self.assertIsNone(self.controller.delay_info(104))
        self.controller.delay_ms = 0
        self.controller.adjust_delay("right", 105)
        self.assertEqual(self.controller.delay_ms, 100)

    def test_song_delays_restore_independently_after_switch_and_restart(self):
        self.controller.default_delay_ms = -2000
        self.controller.handle(event("track_changed"), 100)
        self.controller.adjust_delay("left", 100)
        self.controller.adjust_delay("left", 101)
        self.controller.handle(event("track_changed", 102, "track-b"), 102)
        self.assertEqual(self.controller.delay_ms, -2000)
        self.assertIsNone(self.controller.delay_info(102))
        self.controller.adjust_delay("right", 102)
        self.controller._sync_delays()
        self.controller.handle(event("track_changed", 103), 103)
        self.assertEqual(self.controller.delay_ms, -2200)
        restarted = LyricsController(self.path, Path(self.directory.name) / "cache", delay_ms=-2000)
        self.addCleanup(restarted.close)
        restarted.handle(event("track_changed", NAME="Updated metadata"), 100)
        restarted._sync_delays()
        self.assertEqual(restarted.delay_ms, -2200)
        restarted.handle(event("track_changed", 101, "track-b"), 101)
        restarted._sync_delays()
        self.assertEqual(restarted.delay_ms, -1900)
        restarted.handle(event("track_changed", 102, "new-song"), 102)
        restarted._sync_delays()
        self.assertEqual(restarted.delay_ms, -2000)

    def test_delay_read_cannot_overwrite_new_adjustment_or_new_track(self):
        self.controller.handle(event("track_changed"), 100)

        def slow_read(track_id, default):
            self.controller.adjust_delay("left", 100)
            return 5000

        with patch.object(self.controller.delay_settings, "get", side_effect=slow_read):
            self.controller._sync_delays()
        self.assertEqual(self.controller.delay_ms, -100)
        self.controller._sync_delays()
        self.assertEqual(self.controller.delay_settings.get("track-a", 0), -100)
        self.controller.handle(event("track_changed", 101, "track-b"), 101)

        def changed_track(track_id, default):
            self.controller.handle(event("track_changed", 102, "track-c"), 102)
            return 5000

        with patch.object(self.controller.delay_settings, "get", side_effect=changed_track):
            self.controller._sync_delays()
        self.assertEqual(self.controller.delay_ms, 0)
        self.assertEqual(self.controller.playback.track.id, "track-c")

    def test_save_failure_keeps_latest_value_for_retry(self):
        self.controller.handle(event("track_changed"), 100)
        self.controller.adjust_delay("right", 100)
        with patch.object(self.controller.delay_settings, "save", side_effect=PermissionError):
            self.assertFalse(self.controller._sync_delays())
        self.assertEqual(self.controller.delay_ms, 100)
        self.controller.adjust_delay("right", 101)
        self.assertTrue(self.controller._sync_delays())
        self.assertEqual(self.controller.delay_settings.get("track-a", 0), 200)
        self.assertFalse(self.controller.pending_delays)

    def test_no_song_does_not_adjust_or_save_delay(self):
        self.controller.adjust_delay("right", 100)
        self.assertEqual(self.controller.delay_ms, 0)
        self.assertFalse(self.controller.pending_delays)
        self.assertIsNone(self.controller.delay_info(100))

    def test_delay_saved_while_http_blocked_and_flushed_on_shutdown(self):
        entered, release = threading.Event(), threading.Event()

        def lookup(track):
            entered.set()
            release.wait(5)
            return parse_lrc(RECORD["syncedLyrics"])

        self.controller.cache.get = lookup
        self.assertTrue(self.controller.start())
        self.addCleanup(release.set)
        now = time.monotonic()
        self.controller.handle(event("track_changed", now), now)
        self.assertTrue(entered.wait(1))
        self.controller.adjust_delay("left", now)
        self.assertTrue(eventually(lambda: self.controller.delay_settings.get("track-a", 0) == -100))
        self.controller.adjust_delay("left", now)
        self.controller.close()
        self.assertEqual(self.controller.delay_settings.get("track-a", 0), -200)
        release.set()
        self.assertTrue(eventually(lambda: all(not t.is_alive() for t in self.controller.threads)))

    def test_delay_settings_validate_corruption_and_explicit_zero_or_default(self):
        settings = DelaySettings(Path(self.directory.name) / "cache")
        self.assertEqual(settings.get("track-a", -2000), -2000)
        for value in (0, -2000, 500):
            settings.save("track-a", value)
            self.assertEqual(settings.get("track-a", 1234), value)
        path = settings.path("track-a")
        for invalid in ("{", "[]", '{"version":1,"track_id":"track-a","delay_ms":true}',
                        '{"version":1,"track_id":"wrong-song","delay_ms":100}'):
            path.write_text(invalid)
            self.assertEqual(settings.get("track-a", -2000), -2000)
        self.assertNotEqual(settings.path("track-a"), settings.path("track-b"))

    def test_shutdown_flushes_adjustment_queued_during_disk_batch(self):
        self.controller.handle(event("track_changed"), 100)
        sync = self.controller._sync_delays
        batches = []

        def racing_shutdown():
            success = sync()
            if not batches:
                self.controller.adjust_delay("right", 100)
                self.controller.stop.set()
            batches.append(1)
            return success

        with patch.object(self.controller, "_sync_delays", side_effect=racing_shutdown):
            self.controller._delay_io()
        self.assertEqual(len(batches), 2)
        self.assertEqual(self.controller.delay_settings.get("track-a", 0), 100)

    def test_late_results_rejected_even_when_same_track_repeats(self):
        self.controller.handle(event("track_changed"), 100)
        old = self.controller.commands.get_nowait()
        self.controller.handle(event("track_changed", 101), 101)
        self.controller._publish(old, parse_lrc(RECORD["syncedLyrics"]))
        self.assertEqual(self.controller.lyrics.texts, ())
        for index in range(10):
            self.controller.handle(event("track_changed", 102 + index, f"track-{index}"), 102 + index)
        self.assertEqual(self.controller.commands.qsize(), 1)
        self.assertEqual(self.controller.commands.get_nowait()[1].id, "track-9")

    def test_receiver_handles_seek_while_lookup_is_blocked(self):
        started, release = threading.Event(), threading.Event()

        def load(track):
            started.set()
            release.wait(2)
            return parse_lrc(RECORD["syncedLyrics"])

        self.controller.cache.get = load
        self.addCleanup(release.set)
        self.assertTrue(self.controller.start())
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            def send(kind, **fields):
                message = event(kind, time.monotonic(), **fields)
                sender.sendto(json.dumps(message).encode(), str(self.path))
            send("track_changed")
            self.assertTrue(started.wait(1))
            send("playing", POSITION_MS="1000")
            send("paused", POSITION_MS="3000")
            self.assertTrue(eventually(lambda: self.controller.playback.position_ms == 3000))
            self.assertFalse(self.controller.playback.playing)
            release.set()
            self.assertTrue(eventually(lambda: self.controller.line() == "Second"))
        self.controller.close()
        self.assertFalse(self.path.exists())
        self.assertTrue(all(not thread.is_alive() for thread in self.controller.threads))

    def test_bad_datagrams_do_not_kill_receiver(self):
        self.controller.cache.get = Mock(return_value=parse_lrc(RECORD["syncedLyrics"]))
        self.assertTrue(self.controller.start())
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            for data in (b"not json", b"[]", b'{"PLAYER_EVENT": []}'):
                sender.sendto(data, str(self.path))
            self.assertTrue(hook.forward_event({"PLAYER_EVENT": "track_changed", "TRACK_ID": "track-a",
                                                "NAME": "Test Song", "ARTISTS": "Test Artist", "DURATION_MS": "180000"}, self.path))
            self.assertTrue(eventually(lambda: self.controller.playback.track is not None))

    def test_existing_file_is_preserved_and_lyrics_optional(self):
        self.path.write_text("keep")
        self.assertFalse(self.controller.start())
        self.assertEqual(self.path.read_text(), "keep")

    def test_missing_hooks_produce_one_setup_hint(self):
        self.controller.started_at = 100
        with patch("builtins.print") as logs:
            self.controller._check_waiting(129)
            logs.assert_not_called()
            self.controller._check_waiting(130)
            self.controller._check_waiting(160)
            logs.assert_called_once()
            self.assertIn("no librespot hooks received", logs.call_args.args[0])

    def test_hook_delivery_failure_is_logged_but_exits_successfully(self):
        env = dict(os.environ, PLAYER_EVENT="playing", TRACK_ID="track-a", POSITION_MS="0",
                   SPOTIFY_VIS_LYRICS_SOCKET=str(self.path))
        result = subprocess.run(["/usr/bin/python3", "-I", str(ROOT / "scripts/librespot_event.py")],
                                env=env, capture_output=True, text=True, timeout=2)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Lyrics hook: cannot deliver playing", result.stderr)
        self.assertIn(str(self.path), result.stderr)

    def test_transient_lookup_retries_without_more_hooks(self):
        self.controller.cache.get = Mock(side_effect=[LookupError("temporary failure", .01),
                                                     parse_lrc(RECORD["syncedLyrics"])])
        self.assertTrue(self.controller.start())
        at = time.monotonic()
        self.controller.handle(event("track_changed", at), at)
        self.controller.handle(event("paused", at, POSITION_MS="3000"), at)
        self.assertTrue(eventually(lambda: self.controller.line() == "Second"))
        self.assertEqual(self.controller.cache.get.call_count, 2)

    def test_active_socket_is_preserved_and_stale_socket_reused(self):
        other = LyricsController(self.path, Path(self.directory.name) / "other-cache")
        self.addCleanup(other.close)
        self.assertTrue(self.controller.start())
        self.assertFalse(other.start())
        self.assertTrue(self.path.exists())
        self.controller.close()
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as stale:
            stale.bind(str(self.path))
        replacement = LyricsController(self.path, Path(self.directory.name) / "new-cache")
        self.addCleanup(replacement.close)
        self.assertTrue(replacement.start())

    def test_shutdown_does_not_wait_for_slow_http(self):
        entered, release = threading.Event(), threading.Event()

        def load(track):
            entered.set()
            release.wait(5)
            return parse_lrc(RECORD["syncedLyrics"])

        self.controller.cache.get = load
        self.assertTrue(self.controller.start())
        self.addCleanup(release.set)
        at = time.monotonic()
        self.controller.handle(event("track_changed", at), at)
        self.assertTrue(entered.wait(1))
        started = time.monotonic()
        self.controller.close()
        self.assertLess(time.monotonic() - started, 2)
        release.set()
        self.assertTrue(eventually(lambda: all(not t.is_alive() for t in self.controller.threads)))


class RenderingTests(unittest.TestCase):
    def test_track_banner_and_no_sync_status_fit_existing_two_rows(self):
        block = LyricBlock((220, 54), 14)
        frame = block.render("", "Long title - Test Artist - Very long album name",
                             "(no synced lyrics available)")
        self.assertEqual(len(block.rows), 1)
        self.assertTrue(frame[:block.row_height, :, :3].any())
        self.assertTrue(frame[block.row_height + block.gap:, :, :3].any())
        self.assertEqual(frame.shape[0], block.row_height * 2 + block.gap)
        self.assertEqual(set(np.unique(frame[:, :, :3])), {0, 255})
        cleared = block.render("", None, None)
        self.assertFalse(cleared[:, :, :3].any())

    def test_measured_word_wrap_two_rows_and_ellipsis(self):
        block = LyricBlock((220, 81), 14)
        text = "I engulf the skies, The apostle in triumph. " * 8
        frame = block.render(text)
        self.assertEqual(len(block.rows), 2)
        self.assertTrue(block.rows[-1].endswith("…"))
        self.assertTrue(all(text_width(block.font, row) <= 220 for row in block.rows))
        self.assertEqual(set(np.unique(frame[:, :, :3])), {0, 255})
        with patch("visualizer.lyrics.render.Image.new", side_effect=AssertionError("redraw")):
            self.assertIs(block.render(text), frame)
        block.render("")
        self.assertFalse(frame[:, :, :3].any())

    def test_long_word_and_large_font_fit(self):
        block = LyricBlock((220, 81), 80)
        self.assertLess(block.font_size, 80)
        self.assertLessEqual(block.row_height * 2 + 2, 81)
        rows = wrap_text("W" * 200, block.font, 220)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(text_width(block.font, row) <= 220 for row in rows))

    def test_fixed_layout_keeps_text_separate_and_gives_spectrum_more_space(self):
        spectrum = Spectrum((480, 270))
        text = "I engulf the skies, The apostle in triumph. " * 4
        frame = spectrum.render(np.ones(config.BANDS), .04, text)
        y = spectrum.lyric_y
        region = frame[y:y + spectrum.lyric_block.h, spectrum.margin:480 - spectrum.margin]
        self.assertEqual(frame.shape, (270, 480, 4))
        self.assertEqual(set(np.unique(region[:, :, :3])), {0, 255})
        self.assertGreater(spectrum.top, y + spectrum.lyric_block.h)
        self.assertGreater(spectrum.bottom - spectrum.top, 190)
        self.assertEqual(spectrum.lyric_block.h, spectrum.lyric_block.row_height * 2 + 2)
        spectrum.render(np.ones(config.BANDS), .04, "")
        self.assertFalse(region[:, :, :3].any())

    def test_shared_top_row_replaces_label_and_restores_wrapped_lyric(self):
        block = LyricBlock((220, 54), 14)
        text = "I engulf the skies, The apostle in triumph."
        original = block.render(text).copy()
        self.assertEqual(len(block.rows), 2)
        labeled = block.render(text, "spectrum delay: +300 ms").copy()
        row_end = block.row_height
        self.assertFalse(np.array_equal(original[:row_end], labeled[:row_end]))
        self.assertTrue(np.array_equal(original[row_end:], labeled[row_end:]))
        replaced = block.render(text, "lyrics delay: -2000 ms").copy()
        self.assertFalse(np.array_equal(labeled[:row_end], replaced[:row_end]))
        self.assertTrue(np.array_equal(labeled[row_end:], replaced[row_end:]))
        self.assertTrue(np.array_equal(original, block.render(text)))
        self.assertEqual(set(np.unique(replaced[:, :, :3])), {0, 255})

    def test_single_lyric_uses_lower_row_and_label_never_changes_spectrum(self):
        spectrum = Spectrum((480, 270))
        target = np.ones(config.BANDS)
        original = spectrum.render(target, .04, "Short lyric").copy()
        block = spectrum.lyric_block
        self.assertFalse(block.frame[:block.row_height, :, :3].any())
        self.assertTrue(block.frame[block.row_height:, :, :3].any())
        labeled = spectrum.render(target, 0, "Short lyric", "lyrics delay: -2000 ms")
        self.assertTrue(np.array_equal(original[spectrum.top:], labeled[spectrum.top:]))


if __name__ == "__main__":
    unittest.main()
