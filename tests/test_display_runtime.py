import importlib.util
from pathlib import Path
import queue
import sys
import types
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from visualizer.render import Output, Spectrum
from visualizer.photos.render import instruction_frame
from visualizer.tv import TVSettings

with patch.dict(sys.modules, {"drm_display": types.SimpleNamespace(Screen=None)}):
    spec = importlib.util.spec_from_file_location(
        "runtime_under_test", Path(__file__).resolve().parents[1] / "spotify_visualizer.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)


class RenderingTests(unittest.TestCase):
    def test_each_logical_resolution_and_fixed_hdmi_output(self):
        spectrum = Spectrum((480, 270))
        frame = spectrum.render(np.ones(app.BANDS, dtype=np.float32), .04)
        self.assertEqual(frame.shape, (270, 480, 4))
        screen = Mock()
        screen.get_screen_size.return_value = (1920, 1080)
        with patch("visualizer.render.Plane") as plane_class:
            with Output(screen, [(480, 270), (1280, 720)]) as output:
                output.show(frame)
                output.show(instruction_frame("Scan to choose your photos", [], size=(1280, 720)))
            plane_class.assert_called_once_with(screen, [(480, 270), (1280, 720)])
            uploads = plane_class.return_value.show.call_args_list
            self.assertIs(uploads[0].args[0], frame)
            self.assertEqual(uploads[0].args[0].shape, (270, 480, 4))
            self.assertEqual(uploads[1].args[0].shape, (720, 1280, 4))
            plane_class.return_value.close.assert_called_once()
        # Only the initial black underlay is copied at the HDMI resolution.
        screen.show.assert_called_once()
        self.assertEqual(screen.show.call_args.args[0].shape, (1080, 1920, 4))
        self.assertFalse(screen.show.call_args.args[0].any())
        screen.close.assert_not_called()

    def test_small_interval_overlay_is_clipped(self):
        frame = np.zeros((10, 10, 4), dtype=np.uint8)
        app.overlay_photo_info(frame, app.render_delay_info("Interval: 30 s", 22))
        self.assertEqual(frame.shape, (10, 10, 4))


class RuntimeTests(unittest.TestCase):
    def test_screen_switches_and_remote_actions_keep_one_audio_thread_and_drm_session(self):
        now = [100.]
        stopped = [False]
        waits = [0]
        shutdown = Mock()
        shutdown.is_set.side_effect = lambda: stopped[0]
        shutdown.set.side_effect = lambda: stopped.__setitem__(0, True)
        events = queue.SimpleQueue()
        library = Mock()
        library.events = queue.Queue()
        library.generation = 2
        library.events.put(("photos", (Path("0.photo"), Path("1.photo"))))
        frames = Mock()
        frames.get.return_value = np.zeros((180, 320, 4), dtype=np.uint8)
        albums_class = Mock()
        audio, cec, network = Mock(), Mock(), Mock()
        for thread in (audio, cec, network):
            thread.ident = 1
        screen_class = MagicMock()
        screen_class.return_value.__enter__.return_value.get_screen_size.return_value = (1920, 1080)

        def wait(seconds):
            waits[0] += 1
            now[0] += .1
            if waits[0] == 1:
                app.last_audio_activity = now[0]  # first sound -> spectrum
                events.put('play')
                events.put("right")  # lyric delay while spectrum is visible
            elif waits[0] == 2:
                events.put("okay")  # spectrum -> photos
                events.put('pause')
            elif waits[0] == 3:
                events.put('fast-forward')
                events.put("up")
                events.put("right")
            elif waits[0] == 4:
                now[0] += 2  # label expires without a photo change
            elif waits[0] == 5:
                events.put("okay")  # photos -> departures
                events.put('rewind')
            elif waits[0] == 6:
                events.put("up")
                events.put("down")
                events.put("left")  # departure page, never a lyrics adjustment
                events.put("okay")  # departures -> shared albums
                library.events.put(("menu", (1, ("Cancelled", ["old session"], None))))
            elif waits[0] == 7:
                events.put("up")
                events.put("down")
                events.put("left")
                events.put("right")
            elif waits[0] == 8:
                events.put("okay")  # shared albums -> idle QR
            elif waits[0] == 9:
                events.put("down")  # adjust spectrum delay while idle
                events.put('stop')
            elif waits[0] == 10:
                now[0] += 121  # idle -> photos
            else:
                stopped[0] = True

        shutdown.wait.side_effect = wait
        with patch.object(app, "stop", shutdown), \
                patch.object(app, "remote_events", events), \
                patch.object(app, "last_audio_activity", 0), \
                patch.object(app, "Screen", screen_class), \
                patch.object(app, "Output") as output_class, \
                patch.object(app, "PhotoLibrary", return_value=library), \
                patch.multiple(app, PhotoFrames=Mock(return_value=frames), SharedAlbums=albums_class), \
                patch.object(app, "Departures") as departures_class, \
                patch.object(app, "LyricsController") as lyrics_class, \
                patch.object(app, "SpotifyController") as alarms_class, \
                patch.object(app, "SettingsWorker") as settings_class, \
                patch.object(app, "TVPower") as power_class, \
                patch.object(app, "Spectrum", wraps=Spectrum) as spectrum_class, \
                patch.object(app.threading, "Thread", side_effect=[audio, cec, network]), \
                patch.object(app.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(app.os.path, "exists", return_value=True), \
                patch.object(app, "PHOTOS_SIZE", (320, 180)), \
                patch.object(app, "render_delay_info", wraps=app.render_delay_info) as labels, \
                patch.object(app, "draw_idle_screen", wraps=app.draw_idle_screen) as idle_menus:
            output_class.return_value.__enter__.return_value.size = (1920, 1080)
            settings_class.return_value.snapshot.return_value = TVSettings()
            power_class.return_value.tick.return_value = ()
            power_class.return_value.visible = True
            lyrics_class.return_value.is_playing.return_value = False
            lyrics_class.return_value.line.return_value = "Current lyric"
            lyrics_class.return_value.delay_info.return_value = "lyrics delay: -1900 ms"
            lyrics_class.return_value.top_text.side_effect = lambda now, text, changed_at: text
            lyrics_class.return_value.status.return_value = None
            spectrum = Spectrum(app.SPECTRUM_SIZE)
            spectrum.render = Mock(wraps=spectrum.render)
            spectrum_class.return_value = spectrum
            departures_class.return_value.snapshot.return_value = ((), "Configure stops", None)
            albums_class.return_value.snapshot.return_value = (None, 'Shared albums', 'Loading photos…', None)
            app.main()
            albums_class.return_value.start.assert_called_once()
            albums_class.return_value.close.assert_called_once()
            self.assertEqual([call.args[0] for call in albums_class.return_value.button.call_args_list],
                             ['up', 'down', 'left', 'right'])
            self.assertIn(True, [call.args[0] for call in albums_class.return_value.set_active.call_args_list])
            alarms_class.return_value.start.assert_called_once()
            alarms_class.return_value.close.assert_called_once()
            self.assertEqual([c.args[0] for c in alarms_class.return_value.command.call_args_list],
                             ['play', 'pause', 'fast-forward', 'rewind', 'stop'])
            departures_class.return_value.start.assert_called_once()
            active_calls = [c.args[0] for c in departures_class.return_value.set_active.call_args_list]
            self.assertIn(True, active_calls)
            self.assertFalse(active_calls[0])
            self.assertFalse(active_calls[-1])
            departures_class.return_value.close.assert_called_once()
            self.assertEqual(departures_class.return_value.request_refresh.call_count, 2)
            label_texts = [call.args[0] for call in labels.call_args_list]
            self.assertIn("Interval: 35 s", label_texts)
            self.assertNotIn("Interval: 30 s", label_texts)
            rendered_photos = [call.args[0] for call in output_class.return_value.__enter__.return_value.show.call_args_list
                               if call.args[0].shape == (180, 320, 4)]
            self.assertFalse(rendered_photos[0].any())
            self.assertTrue(rendered_photos[1].any())
            self.assertFalse(rendered_photos[2].any())
            self.assertTrue(idle_menus.called)
            for call in idle_menus.call_args_list:
                self.assertEqual(call.kwargs.get("menu", app.QR_PENDING_MENU)[0],
                                 "Scan to choose your photos")
        screen_class.assert_called_once()
        audio.start.assert_called_once()
        cec.start.assert_called_once()
        self.assertEqual(library.select.call_count, 2)
        library.cancel_selection.assert_not_called()
        library.close.assert_called_once()
        frames.close.assert_called_once()
        lyrics_class.return_value.start.assert_called_once()
        lyrics_class.return_value.close.assert_called_once()
        lyric_buttons = [call.args[0] for call in lyrics_class.return_value.adjust_delay.call_args_list]
        self.assertEqual(lyric_buttons.count("right"), 1)  # photo Right stays photo navigation
        self.assertTrue(spectrum.render.called)
        self.assertEqual(spectrum.render.call_args.args[2], "Current lyric")
        self.assertEqual(spectrum.render.call_args.args[3], "lyrics delay: -1900 ms")


class EggRuntimeTests(unittest.TestCase):
    def test_return_to_each_screen_on_ok_and_completion_without_new_audio_or_drm(self):
        for mode in app.Mode:
            for finish in ('okay', 'completion'):
                with self.subTest(mode=mode, finish=finish):
                    self.run_egg(mode, finish)

    def run_egg(self, mode, finish):
        now = [100.]
        done = [False]
        iterations = [0]
        shutdown = Mock()
        shutdown.is_set.side_effect = lambda: done[0]
        shutdown.set.side_effect = lambda: done.__setitem__(0, True)
        events = queue.SimpleQueue()
        events.put('1')
        state = app.DisplayState(100., idle_timeout=120., mode=mode)
        library = Mock()
        library.events = queue.SimpleQueue()
        egg = Mock(active=False)
        egg.frame = np.ones((270, 480, 4), dtype=np.uint8)
        def start(*args):
            egg.active = True
            return True
        egg.start.side_effect = start
        egg.close.side_effect = lambda: setattr(egg, 'active', False)
        threads = [Mock(ident=1) for _ in range(3)]
        output_class = MagicMock()
        def wait(_):
            iterations[0] += 1
            now[0] += .05
            if iterations[0] == 1:
                self.assertEqual(state.mode, mode)
                now[0] += 200  # screen timeouts must not fire while the egg plays
                app.last_audio_activity = now[0]  # Spotify starts while muted
                events.put('up')  # ignored during egg playback
            elif iterations[0] == 2:
                self.assertEqual(state.mode, mode)
                if finish == 'okay':
                    events.put('okay')
                else:
                    egg.active = False
            else:
                self.assertEqual(state.mode, mode)
                self.assertGreater(state.entered_at, 300)
                done[0] = True
        shutdown.wait.side_effect = wait
        with patch.object(app, 'stop', shutdown), \
                patch.object(app, 'eggs', app.EggOverlay(egg, app.EGGS_DIR)), \
                patch.object(app, 'remote_events', events), \
                patch.object(app, 'last_audio_activity', -1000), \
                patch.object(app, 'Screen', MagicMock()), \
                patch.object(app, 'Output', output_class), \
                patch.object(app, 'DisplayState', return_value=state), \
                patch.object(app, 'PhotoLibrary', return_value=library), \
                patch.object(app, 'PhotoFrames'), \
                patch.object(app, 'Departures') as departures_class, \
                patch.object(app, 'SharedAlbums') as albums_class, \
                patch.object(app, 'LyricsController') as lyrics_class, \
                patch.object(app, 'SpotifyController'), \
                patch.object(app, 'SettingsWorker') as settings_class, \
                patch.object(app, 'TVPower') as power_class, \
                patch.object(app, 'adjust_visual_delay') as adjust, \
                patch.object(app.threading, 'Thread', side_effect=threads), \
                patch.object(app.time, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(app.os.path, 'exists', return_value=True):
            settings_class.return_value.snapshot.return_value = TVSettings()
            power_class.return_value.tick.return_value = ()
            power_class.return_value.visible = True
            lyrics_class.return_value.is_playing.return_value = False
            lyrics_class.return_value.line.return_value = ''
            lyrics_class.return_value.top_text.return_value = None
            lyrics_class.return_value.status.return_value = None
            lyrics_class.return_value.delay_info.return_value = None
            departures_class.return_value.snapshot.return_value = ((), '', None)
            albums_class.return_value.snapshot.return_value = (None, 'Shared albums', 'Loading photos…', None)
            app.main()
            if mode == app.Mode.DEPARTURES:
                active_calls = [c.args[0] for c in departures_class.return_value.set_active.call_args_list]
                self.assertFalse(active_calls[0])  # egg covers the board
                self.assertTrue(active_calls[-1])  # resumes after the egg
            adjust.assert_not_called()
            lyrics_class.return_value.adjust_delay.assert_not_called()
        egg.start.assert_called_once_with(app.EGGS_DIR, '1')
        output_class.assert_called_once()
        for thread in threads:
            thread.start.assert_called_once()
        uploads = output_class.return_value.__enter__.return_value.show.call_args_list
        self.assertTrue(any(call.args[0] is egg.frame for call in uploads))
        self.assertIsNot(uploads[-1].args[0], egg.frame)




class TVRuntimeTests(unittest.TestCase):
    def test_tv_standby_input_switch_and_spotify_wake_keep_audio_alive(self):
        import threading
        from visualizer.tv import TVPower
        clock, iteration, running = [100.], [0], [False]
        stop = threading.Event()
        remote, cec, commands = queue.SimpleQueue(), queue.SimpleQueue(), queue.Queue()
        for event in [('physical', 0x1000), ('power', 0), ('route', 0x1000)]:
            cec.put(event)
        library = Mock(events=queue.SimpleQueue())
        threads = [Mock(ident=1) for _ in range(3)]
        output = MagicMock()
        shown_before_hidden = [0]

        def wait(_):
            iteration[0] += 1
            clock[0] += .1
            if iteration[0] == 1:
                cec.put(('standby', None))
                shown_before_hidden[0] = output.show.call_count
            elif iteration[0] == 2:
                self.assertEqual(output.show.call_count, shown_before_hidden[0])
                self.assertFalse(app.hdmi_audio_enabled.is_set())
                running[0] = True
                app.last_audio_activity = clock[0]
            elif iteration[0] == 3:
                self.assertTrue(app.hdmi_audio_enabled.is_set())
                cec.put(('power', 0))
                cec.put(('route', 0x1000))
            elif iteration[0] == 4:
                cec.put(('route', 0x2000))
                shown_before_hidden[0] = output.show.call_count
            elif iteration[0] == 5:
                self.assertFalse(app.hdmi_audio_enabled.is_set())
                self.assertEqual(output.show.call_count, shown_before_hidden[0])
                cec.put(('route', 0x1000))
            elif iteration[0] == 6:
                self.assertTrue(app.hdmi_audio_enabled.is_set())
                remote.put('0')
            elif iteration[0] == 7:
                self.assertFalse(app.hdmi_audio_enabled.is_set())
                remote.put('0')
            elif iteration[0] == 8:
                self.assertTrue(app.hdmi_audio_enabled.is_set())
                cec.put(('standby', None))
            elif iteration[0] == 9:
                self.assertFalse(app.hdmi_audio_enabled.is_set())
                cec.put(('power', 0))  # TV remote power-on, with no new routing message.
            else:
                self.assertTrue(app.hdmi_audio_enabled.is_set())
                stop.set()
            return False

        with patch.object(app, 'stop', stop), patch.object(stop, 'wait', side_effect=wait), \
                patch.object(app, 'remote_events', remote), patch.object(app, 'cec_events', cec), \
                patch.object(app, 'cec_commands', commands), patch.object(app, 'last_audio_activity', 0), \
                patch.object(app, 'TVPower', wraps=TVPower), \
                patch.object(app, 'SpotifyController'), \
                patch.object(app, 'SettingsWorker') as settings, \
                patch.object(app, 'Screen', MagicMock()) as screen, \
                patch.object(app, 'Output', MagicMock()) as outputs, \
                patch.object(app, 'LyricsController') as lyrics, \
                patch.object(app, 'PhotoLibrary', return_value=library), patch.object(app, 'PhotoFrames'), \
                patch.object(app, 'Departures') as departures, \
                patch.object(app, 'SharedAlbums'), \
                patch.object(app.threading, 'Thread', side_effect=threads), \
                patch.object(app.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(app.os.path, 'exists', return_value=True):
            settings.return_value.snapshot.return_value = TVSettings(idle_timeout=0)
            outputs.return_value.__enter__.return_value = output
            lyrics.return_value.is_playing.side_effect = lambda now: running[0]
            lyrics.return_value.line.return_value = ''
            lyrics.return_value.top_text.return_value = None
            lyrics.return_value.status.return_value = None
            lyrics.return_value.delay_info.return_value = None
            departures.return_value.snapshot.return_value = ((), '', None)
            app.main()
        screen.assert_called_once()
        outputs.assert_called_once()
        for thread in threads:
            thread.start.assert_called_once()
        self.assertEqual(list(commands.queue), ['cancel'])  # 0 cancels earlier pending wake
        self.assertEqual([c.args[0] for c in output.set_enabled.call_args_list], [False, True, False, True, False, True, False, True])

    def test_spotify_starts_before_display_initialization_and_can_wake_an_absent_tv(self):
        import threading
        clock, iteration, playing = [100.], [0], [False]
        stop = threading.Event()
        threads = [Mock(ident=1) for _ in range(3)]
        commands = queue.Queue()
        screens, outputs = MagicMock(), MagicMock()
        screens.return_value.__enter__.side_effect = [OSError('TV is off'), MagicMock()]
        library = Mock(events=queue.SimpleQueue())

        def wait(_):
            iteration[0] += 1
            clock[0] += 3
            if iteration[0] == 1:
                for thread in threads:
                    thread.start.assert_called_once()
                outputs.assert_not_called()
                self.assertFalse(app.hdmi_audio_enabled.is_set())
                playing[0] = True
            else:
                self.assertTrue(app.hdmi_audio_enabled.is_set())
                stop.set()
            return False

        with patch.object(app, 'stop', stop), patch.object(stop, 'wait', side_effect=wait), \
                patch.object(app, 'remote_events', queue.SimpleQueue()), \
                patch.object(app, 'cec_events', queue.SimpleQueue()), \
                patch.object(app, 'cec_commands', commands), patch.object(app, 'last_audio_activity', 0), \
                patch.object(app, 'SpotifyController'), \
                patch.object(app, 'SettingsWorker') as settings, \
                patch.object(app, 'Screen', screens), patch.object(app, 'Output', outputs), \
                patch.object(app, 'LyricsController') as lyrics, \
                patch.object(app, 'PhotoLibrary', return_value=library), patch.object(app, 'PhotoFrames'), \
                patch.object(app, 'Departures') as departures, \
                patch.object(app, 'SharedAlbums'), \
                patch.object(app.threading, 'Thread', side_effect=threads), \
                patch.object(app.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(app.os.path, 'exists', return_value=True):
            settings.return_value.snapshot.return_value = TVSettings()
            lyrics.return_value.is_playing.side_effect = lambda now: playing[0]
            lyrics.return_value.line.return_value = ''
            lyrics.return_value.top_text.return_value = None
            lyrics.return_value.status.return_value = None
            lyrics.return_value.delay_info.return_value = None
            departures.return_value.snapshot.return_value = ((), '', None)
            app.main()
        self.assertEqual(list(commands.queue), ['wake'])
        self.assertEqual(screens.call_count, 2)
        outputs.assert_called_once()
        for thread in threads:
            thread.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
