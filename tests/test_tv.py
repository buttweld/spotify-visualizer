from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from visualizer.state import Mode
from visualizer.tv import TVPower, TVSettings, load_settings, schedule_window, describe_settings
from visualizer.spotify.settings import AlarmSettings
from dataclasses import replace

NOW = datetime(2026, 12, 16, 7, 0, tzinfo=ZoneInfo('Europe/Berlin'))


def settings(**tv):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/'stops.json'
        path.write_text(json.dumps({'stops': [], 'tv': tv}))
        return load_settings(path)


class SettingsTests(unittest.TestCase):
    def test_defaults_validation_and_disabled_examples(self):
        self.assertEqual(settings(), TVSettings())
        self.assertEqual(settings(idle_timeout_minutes=0).idle_timeout, 0)
        self.assertEqual(load_settings('examples/config.json').schedule, ())
        for invalid in ({'idle_timeout_minutes': -1}, {'timezone': 'no/such/zone'},
                        {'schedule': [{'on': '7:00', 'off': '08:00'}]},
                        {'schedule': [{'on': '07:00', 'off': '07:00'}]},
                        {'schedule': [{'on': '07:00', 'off': '08:00', 'days': ['blah']}]},
                        {'schedule': 'bad'}):
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, KeyError)):
                settings(**invalid)

    def test_midnight_weekdays_and_timezone(self):
        config = settings(schedule=[{'on': '23:00', 'off': '01:00', 'days': ['wed']}])
        self.assertIsNone(schedule_window(config, NOW))
        start = NOW.replace(hour=23)
        self.assertIsNotNone(schedule_window(config, start))
        self.assertIsNotNone(schedule_window(config, start+timedelta(hours=1)))
        self.assertIsNone(schedule_window(config, start+timedelta(hours=2)))
        self.assertIsNone(schedule_window(config, start+timedelta(days=1)))
        self.assertEqual(schedule_window(config, start), schedule_window(config, start.astimezone(timezone.utc)))

    def test_dst_window_uses_local_wall_clock(self):
        config = settings(schedule=[{'on': '07:00', 'off': '08:00'}])
        summer = datetime(2027, 3, 28, 5, 0, tzinfo=timezone.utc)
        self.assertIsNotNone(schedule_window(config, summer))
        self.assertIsNone(schedule_window(config, summer-timedelta(minutes=1)))


class ScheduleDiagnosticsTests(unittest.TestCase):
    def test_disabled_active_and_expired_windows_are_explained(self):
        now = NOW.replace(hour=22, minute=46, second=29)
        self.assertIn('no enabled schedules', describe_settings(TVSettings(), now))
        config = settings(schedule=[{'enabled': True, 'on': '22:45', 'off': '22:46',
                                     'days': ['mon', 'tue', 'wed', 'thu', 'fri']}])
        message = describe_settings(config, now)
        self.assertIn('local time 2026-12-16 22:46:29 CET', message)
        self.assertIn('next schedule on 2026-12-17 22:45 CET', message)
        self.assertIn('off 2026-12-17 22:46 CET', message)
        self.assertIn('schedule active until 2026-12-16 22:46 CET',
                      describe_settings(config, now.replace(minute=45)))

    def test_settings_summary_logs_once_for_unchanged_config(self):
        import contextlib
        import io
        from unittest.mock import patch
        from visualizer.tv import SettingsWorker
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'stops.json'
            path.write_text('{"stops": [], "tv": {"schedule": []}}')
            worker = SettingsWorker(path)
            waits = []
            def wait(_):
                waits.append(1)
                if len(waits) == 2:
                    worker.stop.set()
            with patch.object(worker.stop, 'wait', side_effect=wait), contextlib.redirect_stdout(io.StringIO()) as output:
                worker._run()
            self.assertEqual(output.getvalue().count('TV settings: loaded'), 1)
            self.assertIn(str(path.resolve()), output.getvalue())
            self.assertIn('no enabled schedules', output.getvalue())


class PowerTests(unittest.TestCase):
    def test_alarm_audio_during_slow_tv_wake_keeps_departures(self):
        power = TVPower(0)
        power.event(('physical', 0x1000), 0)
        power.event(('standby', None), 0)
        config = settings(schedule=[{'on': '07:00', 'off': '08:00'}])
        config = replace(config, alarm=AlarmSettings(enabled=True))
        actions = power.tick(1, NOW, Mode.IDLE, False, config)
        self.assertIn(('departures', 'schedule'), actions)
        actions = power.tick(2, NOW, Mode.DEPARTURES, True, config)
        self.assertFalse(any(action == 'spectrum' for action, _ in actions))

    def test_alarm_window_selects_departures_during_existing_playback(self):
        power = self.ready()
        config = settings(schedule=[{'on': '07:00', 'off': '08:00'}])
        config = replace(config, alarm=AlarmSettings(enabled=True))
        actions = power.tick(1, NOW, Mode.SPECTRUM, True, config)
        self.assertIn(('departures', 'schedule'), actions)

    def ready(self):
        power = TVPower(0)
        power.event(('physical', 0x1000), 0)
        power.event(('power', 0), 0)
        power.event(('route', 0x1000), 0)
        power.tick(0, NOW, Mode.IDLE, False, TVSettings())
        return power

    def test_startup_keeps_hdmi_on_without_waking_tv_and_obeys_confirmed_state(self):
        power = TVPower(0)
        self.assertTrue(power.visible)
        self.assertEqual(power.tick(1, NOW, Mode.IDLE, False, TVSettings()), ())
        power.event(('power', 0), 2)
        self.assertTrue(power.visible)
        power.event(('physical', 0x1000), 2)
        power.event(('route', 0x2000), 2)
        self.assertFalse(power.visible)
        power.event(('route', 0x1000), 3)
        self.assertTrue(power.visible)
        power.event(('standby', None), 4)
        self.assertFalse(power.visible)
        power.event(('power', 0), 5)  # TCL returns to its last input, without a new route.
        self.assertTrue(power.visible)

    def test_remote_power_on_restores_last_pi_input_without_wake_or_routing_commands(self):
        power = self.ready()
        power.tick(1, NOW, Mode.SPECTRUM, True, TVSettings())
        power.event(('standby', None), 2)
        power.event(('physical', None), 3)
        self.assertFalse(power.visible)
        self.assertEqual(power.tick(4, NOW, Mode.SPECTRUM, True, TVSettings()), ())
        power.event(('power', 0), 5)
        self.assertTrue(power.visible)
        self.assertTrue(power.tv_selected)
        self.assertEqual(power.tick(6, NOW, Mode.SPECTRUM, True, TVSettings()), ())
        power.event(('standby', None), 7)
        power.event(('source_on', None), 8)  # TCL asks its previously selected Pi to wake.
        self.assertTrue(power.visible)

    def test_remote_power_on_keeps_other_inputs_and_tv_apps_selected(self):
        for source in (0x2000, 0x3000, 0x0000):
            with self.subTest(source=source):
                power = self.ready()
                power.event(('route', source), 1)
                power.event(('standby', None), 2)
                power.event(('power', 0), 3)
                self.assertFalse(power.visible)
                power.event(('source_on', None), 4)
                self.assertFalse(power.visible)
                power.event(('route', 0x1000), 5)
                self.assertTrue(power.visible)

    def test_other_input_and_disconnect_stop_hdmi_without_tv_standby(self):
        power = self.ready()
        power.event(('route', 0x2000), 2)
        self.assertFalse(power.visible)
        self.assertTrue(power.tv_on)
        power.event(('route', 0x1000), 3)
        self.assertTrue(power.visible)
        power.event(('physical', None), 4)
        self.assertFalse(power.visible)

    def test_stream_start_wakes_once_and_silent_playback_disables_inactivity(self):
        power = TVPower(0)
        actions = power.tick(1, NOW, Mode.PHOTOS, True, TVSettings())
        self.assertIn(('wake', 'Spotify started'), actions)
        self.assertIn(('spectrum', 'Spotify started'), actions)
        self.assertEqual(power.tick(2, NOW, Mode.SPECTRUM, True, TVSettings()), ())
        power.event(('physical', 0x1000), 3)
        power.event(('route', 0x1000), 3)
        self.assertEqual(power.tick(2000, NOW, Mode.PHOTOS, True, TVSettings()), ())
        # Respect a user's standby while the same stream is already running.
        power.event(('standby', None), 2001)
        self.assertEqual(power.tick(2002, NOW, Mode.PHOTOS, True, TVSettings()), ())
        self.assertFalse(power.visible)
        power.tick(2003, NOW, Mode.PHOTOS, False, TVSettings())
        self.assertIn(('wake', 'Spotify started'), power.tick(2004, NOW, Mode.PHOTOS, True, TVSettings()))

    def test_visible_photos_stay_selected_on_playback(self):
        power = self.ready()
        self.assertEqual(power.tick(1, NOW, Mode.PHOTOS, True, TVSettings()), ())

    def test_idle_shutdown_is_limited_to_requested_modes_and_user_input_resets_it(self):
        for mode in (Mode.IDLE, Mode.PHOTOS, Mode.DEPARTURES, Mode.ALBUMS):
            power = self.ready()
            self.assertEqual(power.tick(1799, NOW, mode, False, TVSettings()), ())
            power.user_input(1799)
            self.assertEqual(power.tick(1800, NOW, mode, False, TVSettings()), ())
            self.assertIn(('standby', 'inactivity'), power.tick(3599, NOW, mode, False, TVSettings()))
        power = self.ready()
        self.assertEqual(power.tick(5000, NOW, Mode.SPECTRUM, False, TVSettings()), ())
        self.assertEqual(power.tick(5000, NOW, Mode.PHOTOS, False, TVSettings(idle_timeout=0)), ())

    def test_passive_routing_reports_do_not_extend_inactivity(self):
        power = self.ready()
        power.event(('route', 0x1000), 1700)
        power.event(('power', 0), 1700)
        self.assertIn(('standby', 'inactivity'), power.tick(1800, NOW, Mode.PHOTOS, False, TVSettings()))

    def test_wake_timeout_and_standby_report_during_boot(self):
        power = TVPower(0)
        power.tick(1, NOW, Mode.IDLE, True, TVSettings())
        power.event(('power', 1), 2)
        self.assertTrue(power.visible)
        power.tick(62, NOW, Mode.SPECTRUM, True, TVSettings())
        self.assertFalse(power.visible)

    def test_zero_toggles_only_hdmi_and_survives_passive_status_until_restored(self):
        power = self.ready()
        self.assertTrue(power.toggle_hdmi(1))
        self.assertFalse(power.visible)
        self.assertTrue(power.tv_on)
        power.event(('power', 0), 2)
        power.event(('route', 0x1000), 2)
        self.assertEqual(power.tick(2, NOW, Mode.PHOTOS, False, TVSettings()), ())
        self.assertFalse(power.visible)
        self.assertFalse(power.toggle_hdmi(3))
        self.assertTrue(power.visible)
        power.toggle_hdmi(4)
        power.tick(5, NOW, Mode.PHOTOS, True, TVSettings())
        self.assertTrue(power.visible)  # a new Spotify stream resumes output
        power.tick(6, NOW, Mode.PHOTOS, False, TVSettings())
        power.toggle_hdmi(7)
        self.assertIn(('standby', 'inactivity'), power.tick(1807, NOW, Mode.PHOTOS, False, TVSettings()))

    def test_schedule_enters_departures_once_and_turns_off_at_end(self):
        config = settings(schedule=[{'on': '07:00', 'off': '08:00', 'days': ['wed']}])
        power = TVPower(0)
        self.assertEqual(power.tick(0, NOW-timedelta(minutes=1), Mode.IDLE, False, config), ())
        self.assertIn(('departures', 'schedule'), power.tick(60, NOW, Mode.IDLE, False, config))
        self.assertEqual(power.tick(61, NOW, Mode.DEPARTURES, False, config), ())
        power.event(('physical', 0x1000), 62)
        power.event(('route', 0x1000), 62)
        self.assertIn(('standby', 'schedule ended'), power.tick(63, NOW+timedelta(hours=1), Mode.DEPARTURES, False, config))
        self.assertEqual(power.tick(64, NOW+timedelta(hours=1), Mode.DEPARTURES, False, config), ())

    def test_schedule_does_not_interrupt_music_or_turn_off_a_different_input(self):
        config = settings(schedule=[{'on': '07:00', 'off': '08:00'}])
        power = self.ready()
        self.assertEqual(power.tick(1, NOW, Mode.PHOTOS, True, config), ())
        self.assertEqual(power.tick(2, NOW+timedelta(hours=1), Mode.PHOTOS, True, config), ())
        self.assertIn(('standby', 'schedule ended'), power.tick(3, NOW+timedelta(hours=1), Mode.PHOTOS, False, config))
        power = self.ready()
        power.tick(1, NOW, Mode.PHOTOS, False, config)
        power.event(('route', 0x2000), 2)
        self.assertEqual(power.tick(3, NOW+timedelta(hours=1), Mode.PHOTOS, False, config), ())
        self.assertTrue(power.tv_on)

    def test_user_off_during_schedule_does_not_keep_waking(self):
        config = settings(schedule=[{'on': '07:00', 'off': '08:00'}])
        power = TVPower(0)
        power.tick(0, NOW, Mode.IDLE, False, config)
        power.event(('standby', None), 1)
        self.assertEqual(power.tick(2, NOW+timedelta(minutes=1), Mode.DEPARTURES, False, config), ())
        self.assertFalse(power.visible)



class SettingsReloadTests(unittest.TestCase):
    def test_invalid_reload_keeps_previous_settings(self):
        from unittest.mock import patch
        from visualizer.tv import SettingsWorker
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'stops.json'
            path.write_text(json.dumps({'tv': {'idle_timeout_minutes': 5}}))
            worker = SettingsWorker(path)
            with patch.object(worker.stop, 'wait', side_effect=lambda _: worker.stop.set()):
                worker._run()
            self.assertEqual(worker.snapshot().idle_timeout, 300)
            worker.stop.clear()
            path.write_text('{bad JSON')
            with patch.object(worker.stop, 'wait', side_effect=lambda _: worker.stop.set()):
                worker._run()
            self.assertEqual(worker.snapshot().idle_timeout, 300)

    def test_overlapping_windows_do_not_wake_twice(self):
        config = settings(schedule=[{'on': '07:00', 'off': '08:00'}, {'on': '07:30', 'off': '09:00'}])
        power = TVPower(0)
        self.assertIn(('wake', 'schedule'), power.tick(0, NOW, Mode.IDLE, False, config))
        power.event(('standby', None), 1)
        self.assertEqual(power.tick(2, NOW+timedelta(minutes=30), Mode.DEPARTURES, False, config), ())
        self.assertEqual(power.tick(3, NOW+timedelta(minutes=60), Mode.DEPARTURES, False, config), ())


if __name__ == "__main__":
    unittest.main()
