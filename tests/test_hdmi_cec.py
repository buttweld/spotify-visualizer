import contextlib
import io
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from hdmi_cec import PressDetector, monitor_cec


class PressDetectorTests(unittest.TestCase):
    def test_transport_buttons_from_tv_monitor_and_hold_suppression(self):
        detector = PressDetector()
        for code, name in ((0x44, 'play'), (0x45, 'stop'), (0x46, 'pause'),
                           (0x48, 'rewind'), (0x49, 'fast-forward')):
            detector.feed('USER_CONTROL_RELEASED (0x45)', 0)
            detector.feed('USER_CONTROL_PRESSED (0x44):', 0)
            self.assertEqual(detector.feed(f'ui-cmd: {name} (0x{code:02x})', 0), name)
            self.assertIsNone(detector.feed(f'04:44:{code:02x}', .1))
            detector.feed('USER_CONTROL_RELEASED (0x45)', .2)
            self.assertEqual(detector.feed(f'04:44:{code:02x}', .3), name)

    def test_named_and_multiline_messages(self):
        detector = PressDetector()
        self.assertIsNone(detector.feed("USER_CONTROL_PRESSED (0x44):", 0))
        self.assertEqual(detector.feed("    ui-cmd: up (0x01)", 0), "up")
        self.assertIsNone(detector.feed("USER_CONTROL_RELEASED (0x45)", 0.1))
        self.assertEqual(detector.feed("User Control Pressed: key=Down", 0.2), "down")

    def test_hold_emits_once_and_release_allows_quick_second_press(self):
        detector = PressDetector()
        line = "10:44:01"
        self.assertEqual(detector.feed(line, 0), "up")
        for index in range(1, 31):
            self.assertIsNone(detector.feed(line, index * 0.1))
        self.assertIsNone(detector.feed("10:45", 3.01))
        self.assertEqual(detector.feed(line, 3.02), "up")

    def test_lost_release_recovers_after_gap(self):
        detector = PressDetector()
        self.assertEqual(detector.feed("44:02", 0), "down")
        self.assertIsNone(detector.feed("44:02", 0.3))
        self.assertEqual(detector.feed("44:02", 0.9), "down")

    def test_unrelated_traffic_and_unsupported_keys(self):
        detector = PressDetector()
        self.assertIsNone(detector.feed("10:84:10:00:04", 0))
        self.assertIsNone(detector.feed("ui-cmd: up", 0))
        self.assertIsNone(detector.feed("10:44:41", 0))
        self.assertEqual(detector.feed("10:44:02", 0.1), "down")
        self.assertEqual(detector.feed("10:44:01", 0.2), "up")

    def test_raw_and_decoded_copy_do_not_emit_twice(self):
        detector = PressDetector()
        self.assertEqual(detector.feed("10:44:01", 0), "up")
        self.assertIsNone(detector.feed("User Control Pressed: ui-cmd: up (0x01)", 0.01))

    def test_split_raw_address(self):
        detector = PressDetector()
        self.assertEqual(detector.feed("1:0:44:01", 0), "up")
        self.assertIsNone(detector.feed("1:0:45", 0.1))
        self.assertEqual(detector.feed("1:0:44:01", 0.2), "up")


class MonitorTests(unittest.TestCase):
    def test_missing_executable_is_nonfatal(self):
        with patch("hdmi_cec.subprocess.Popen", side_effect=FileNotFoundError("cec-ctl")):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                monitor_cec(self.fail, threading.Event())
        self.assertIn("CEC disabled:", output.getvalue())

    def test_pty_delivers_press_and_child_stops_on_shutdown(self):
        real_popen = subprocess.Popen
        children = []
        # Simulate cec-ctl writing partial lines and then waiting for shutdown.
        script = (
            "import os, time\n"
            "os.write(1, b'Physical Address : 1.0.0.0\\nLogical Address Mask : 0x0010\\n')\n"
            "os.write(1, b'USER_CONTROL_PRESSED (0x44):\\nui-c')\n"
            "time.sleep(0.03)\n"
            "os.write(1, b'md: up (0x01)\\n')\n"
            "time.sleep(60)\n"
        )

        def launch(command, **kwargs):
            self.assertEqual(command, [
                "cec-ctl", "-d", "/dev/cec0", "--playback", "--osd-name", "SpotifyVis",
                "--monitor",
            ])
            child = real_popen([sys.executable, "-c", script], **kwargs)
            children.append(child)
            return child

        stop = threading.Event()
        buttons = []

        def pressed(button):
            buttons.append(button)
            stop.set()

        thread = threading.Thread(target=monitor_cec, args=(pressed, stop), daemon=True)
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch("hdmi_cec.subprocess.Popen", side_effect=launch):
                thread.start()
                thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(buttons, ["up"])
            self.assertIsNotNone(children[0].poll())
            self.assertIn("CEC: registering SpotifyVis", output.getvalue())
            self.assertIn("CEC: Logical Address Mask : 0x0010", output.getvalue())
        finally:
            stop.set()
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()
            thread.join(timeout=3)


class NumericPressTests(unittest.TestCase):
    def test_all_digits_trigger_immediately_once_per_press(self):
        for digit in range(10):
            detector = PressDetector()
            line = f"10:44:{0x20 + digit:02x}"
            self.assertEqual(detector.feed(line, 0), str(digit))
            for step in range(1, 41):
                self.assertIsNone(detector.feed(line, step / 10))
            self.assertIsNone(detector.feed("10:45", 4.1))
            self.assertEqual(detector.feed(line, 4.2), str(digit))

    def test_lost_release_and_changed_key_allow_new_press(self):
        detector = PressDetector()
        self.assertEqual(detector.feed("10:44:21", 0), "1")
        self.assertIsNone(detector.feed("10:44:21", .1))
        self.assertEqual(detector.feed("10:44:21", .7), "1")
        self.assertEqual(detector.feed("10:44:22", .8), "2")
        self.assertEqual(detector.feed("10:44:00", .9), "okay")

    def test_named_multiline_and_raw_duplicate_emit_once(self):
        detector = PressDetector()
        self.assertEqual(detector.feed("10:44:21", 0), "1")
        self.assertIsNone(detector.feed("USER_CONTROL_PRESSED: ui-cmd: 1 (0x21)", .01))
        detector.feed("10:45", .02)
        self.assertIsNone(detector.feed("USER_CONTROL_PRESSED (0x44):", .03))
        self.assertEqual(detector.feed("ui-cmd: 9 (0x29)", .03), "9")



class PowerCECTests(unittest.TestCase):
    def test_raw_power_routing_standby_and_transmitted_frame_filter(self):
        from hdmi_cec import CECEvents
        events = []
        decoder = CECEvents(events.append)
        decoder.feed('Physical Address: 1.0.0.0')
        decoder.feed('Received from TV to Playback Device 1 (0 to 4): REPORT_POWER_STATUS')
        decoder.feed('Raw: 0x04 0x90 0x00 (...)')
        decoder.feed('Received from TV to all (0 to 15): SET_STREAM_PATH')
        decoder.feed('Raw: 0x0f 0x86 0x10 0x00 (...)')
        decoder.feed('Received from Playback Device 2 to all (8 to 15): ACTIVE_SOURCE')
        decoder.feed('Raw: 0x8f 0x82 0x20 0x00 (...)')
        decoder.feed('Transmitted by Playback Device 1 to all (4 to 15): ACTIVE_SOURCE')
        decoder.feed('Raw: 0x4f 0x82 0x10 0x00 (...)')
        decoder.feed('Received from TV to all (0 to 15): STANDBY')
        decoder.feed('Raw: 0x0f 0x36 (...)')
        self.assertEqual(events, [('physical', 0x1000), ('power', 0), ('route', 0x1000),
                                  ('selection', 0x1000), ('route', 0x2000), ('standby', None)])

    def test_other_device_power_is_not_tv_power_and_adapter_changes_are_observed(self):
        from hdmi_cec import CECEvents
        events = []
        decoder = CECEvents(events.append)
        decoder.feed('Physical Address: 2.0.0.0')
        decoder.feed('Physical Address: f.f.f.f')
        decoder.feed('54:90:01')
        decoder.feed('0f:80:10:00:20:00')
        self.assertEqual(events, [('physical', 0x2000), ('physical', None), ('route', 0x2000), ('selection', 0x2000)])

    def test_only_explicit_wake_sends_power_on_and_claims_source_after_tv_is_on(self):
        import queue
        from hdmi_cec import CECControl
        events, commands = [], queue.Queue()
        control = CECControl('/dev/cec0', events.append, commands)
        control.send = unittest.mock.Mock(return_value=True)
        control.tick(0)
        self.assertFalse(any('--image-view-on' in c.args for c in control.send.call_args_list))
        commands.put('wake')
        control.tick(1)
        self.assertEqual(control.send.call_args.args, ('--to', '0', '--image-view-on'))
        control.feed('Physical Address: 1.0.0.0')
        control.tick(2)
        self.assertFalse(any('--active-source' in c.args for c in control.send.call_args_list))
        control.feed('04:90:00')
        control.tick(4)
        self.assertTrue(any('--active-source' in c.args for c in control.send.call_args_list))
        self.assertIn(('route', 0x1000), events)
        commands.put('standby')
        control.tick(5)
        self.assertEqual(control.send.call_args.args, ('--to', '0', '--standby'))

    def test_tcl_power_on_function_restores_prior_pi_source_without_new_route(self):
        from hdmi_cec import CECEvents, PressDetector
        from visualizer.tv import TVPower
        power = TVPower(0)
        decoder = CECEvents(lambda event: power.event(event, 0))
        decoder.feed('Initial Event: State Change: PA: 1.0.0.0, LA mask: 0x0010')
        decoder.feed('0f:80:00:00:10:00')
        decoder.feed('0f:36')
        self.assertFalse(power.visible)
        decoder.feed('08:44:6d')  # TV commanding another playback device.
        decoder.feed('54:44:6d')  # Non-TV sender.
        self.assertFalse(power.visible)
        decoder.feed('Received from TV to Playback Device 1 (0 to 4): USER_CONTROL_PRESSED (0x44):')
        decoder.feed('ui-cmd: power-on-function (0x6d)')
        decoder.feed('Raw: 0x04 0x44 0x6d ( Dm)')
        self.assertTrue(power.visible)
        detector = PressDetector()
        self.assertIsNone(detector.feed('USER_CONTROL_PRESSED (0x44):', 0))
        self.assertIsNone(detector.feed('ui-cmd: power-on-function (0x6d)', 0))

    def test_periodic_polling_only_queries_tv_power_without_requesting_active_source(self):
        from hdmi_cec import CECControl
        control = CECControl('/dev/cec0', lambda _: None)
        control.send = unittest.mock.Mock(return_value=True)
        control.tick(0)
        control.feed('04:90:00')
        control.tick(1)
        self.assertEqual(control.send.call_count, 1)  # On report needs no extra query.
        control.tick(30)
        control.tick(60)
        self.assertEqual(control.send.call_count, 3)
        for call in control.send.call_args_list:
            self.assertEqual(call.args, ('--to', '0', '--give-device-power-status'))

    def test_parent_routing_information_does_not_cancel_wake_through_hdmi_switch(self):
        from hdmi_cec import CECControl
        control = CECControl('/dev/cec0', lambda _: None)
        control.feed('Physical Address: 1.1.0.0')
        control.claim_until = 55
        control.feed('0f:81:10:00')
        self.assertEqual(control.claim_until, 55)

    def test_tcl_routing_change_cancels_pending_source_claim(self):
        import queue
        from hdmi_cec import CECControl
        from visualizer.tv import TVPower
        power = TVPower(0)
        commands = queue.Queue()
        control = CECControl('/dev/cec0', lambda event: power.event(event, 0), commands)
        control.send = unittest.mock.Mock(return_value=True)
        control.feed('Initial Event: State Change: PA: 1.0.0.0, LA mask: 0x0010')
        power.wake(0, 'test')
        commands.put('wake')
        control.tick(0)
        control.feed('0f:80:10:00:20:00')  # TV selected HDMI 2 during wake.
        self.assertFalse(power.visible)
        self.assertEqual(control.claim_until, 0)
        control.feed('04:90:00')
        control.tick(2)
        self.assertFalse(any('--active-source' in c.args for c in control.send.call_args_list))

    def test_tcl_reselect_after_tv_standby_uses_last_known_pi_address(self):
        from hdmi_cec import CECEvents
        from visualizer.tv import TVPower
        power = TVPower(0)
        decoder = CECEvents(lambda event: power.event(event, 0))
        decoder.feed('Physical Address: 1.0.0.0')
        decoder.feed('Physical Address: f.f.f.f')
        self.assertFalse(power.visible)
        power.wake(1, 'Spotify started')
        decoder.feed('0f:80:00:00:10:00')
        self.assertTrue(power.visible)
        self.assertTrue(power.tv_selected)

    def test_captured_tcl_hdmi_home_and_numeric_toggle_sequence(self):
        from hdmi_cec import CECEvents, PressDetector
        from visualizer.tv import TVPower
        power = TVPower(0)
        decoder, buttons = CECEvents(lambda event: power.event(event, 0)), PressDetector()
        decoder.feed('Initial Event: State Change: PA: 1.0.0.0, LA mask: 0x0010')
        sequence = (
            ('Raw: 0x04 0x90 0x00', True),
            ('Raw: 0x0f 0x80 0x10 0x00 0x20 0x00', False),
            ('Raw: 0x0f 0x80 0x20 0x00 0x30 0x00', False),
            ('Raw: 0x0f 0x80 0x30 0x00 0x20 0x00', False),
            ('Raw: 0x04', False),  # POLL doesn't identify the selected input.
            ('Raw: 0x04 0x44 0x6d', False),  # Power-on-function addressed to Pi.
            ('Raw: 0x0f 0x80 0x20 0x00 0x10 0x00', True),
            ('Raw: 0x0f 0x82 0x00 0x00', False),  # TV home/apps.
            ('Raw: 0x04 0x90 0x00', False),  # TV remains on, Pi is hidden.
            ('Raw: 0x0f 0x80 0x00 0x00 0x10 0x00', True),
        )
        for raw, expected in sequence:
            with self.subTest(raw=raw):
                decoder.feed(raw)
                self.assertEqual(power.visible, expected)
        for now, expected in ((1, False), (2, True)):
            buttons.feed('USER_CONTROL_PRESSED (0x44):', now)
            if buttons.feed('ui-cmd: number-0-or-number-10 (0x20)', now) == '0':
                power.toggle_hdmi(now)
            buttons.feed('USER_CONTROL_RELEASED (0x45)', now)
            self.assertEqual(power.visible, expected)

    def test_success_without_tx_status_is_not_reported_as_failure(self):
        from hdmi_cec import CECControl
        from types import SimpleNamespace
        events = []
        control = CECControl('/dev/cec0', events.append)
        reply = ('GIVE_DEVICE_POWER_STATUS (0x8f)\n'
                 '    Received from TV (0):\nREPORT_POWER_STATUS (0x90):\n'
                 '    pwr-state: on (0x00)\n    Raw: 0x04 0x90 0x00 (   )\n'
                 '    Sequence: 14 Tx Timestamp: 310.772922s Rx Timestamp: 310.889430s\n')
        with patch('hdmi_cec.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=reply, stderr='')):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertTrue(control.send('--to', '0', '--give-device-power-status'))
        self.assertEqual(events, [('power', 0)])
        self.assertNotIn('failed', output.getvalue())

    def test_explicit_transmission_failures_still_reported_with_zero_exit(self):
        from hdmi_cec import CECControl
        from types import SimpleNamespace
        for diagnostic in ('Tx, NACK (1), Max Retries', 'Tx, Arbitration Lost',
                           'Tx, OK, Rx, Timeout', 'CEC_TRANSMIT failed: Connection timed out'):
            with self.subTest(diagnostic=diagnostic), \
                    patch('hdmi_cec.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=diagnostic, stderr='')), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                control = CECControl('/dev/cec0', lambda _: None)
                self.assertFalse(control.send('--to', '0', '--give-device-power-status'))
                self.assertIn('CEC command failed', output.getvalue())

    def test_reply_handle_is_parsed_and_commands_are_bounded(self):
        from hdmi_cec import CECControl
        from types import SimpleNamespace
        events = []
        control = CECControl('/dev/cec0', events.append)
        reply = ('Raw: 0x40 0x8f\nReceived from TV (0):\n'
                 'REPORT_POWER_STATUS\nRaw: 0x04 0x90 0x00\nTx, OK\n')
        with patch('hdmi_cec.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=reply, stderr='')) as run:
            self.assertTrue(control.send('--to', '0', '--give-device-power-status'))
        self.assertEqual(events, [('power', 0)])
        self.assertEqual(run.call_args.kwargs['timeout'], 3)


class CECRecoveryTests(unittest.TestCase):
    def test_adapter_state_change_recovers_physical_address(self):
        from hdmi_cec import CECEvents
        events = []
        decoder = CECEvents(events.append)
        decoder.feed('Initial Event: State Change: PA: f.f.f.f, LA mask: 0x0000')
        decoder.feed('Event: State Change: PA: 2.0.0.0, LA mask: 0x0100')
        decoder.feed('08:36')
        decoder.feed('04:36')  # TV sending standby to a different device
        self.assertEqual(events, [('physical', None), ('physical', 0x2000), ('standby', None)])

    def test_user_standby_cancels_pending_wake_and_stale_commands(self):
        import queue
        from hdmi_cec import CECControl
        commands = queue.Queue()
        control = CECControl('/dev/cec0', lambda _: None, commands)
        control.send = unittest.mock.Mock(return_value=True)
        commands.put('wake')
        control.feed('0f:36')
        control.tick(1)
        self.assertFalse(any('--image-view-on' in c.args for c in control.send.call_args_list))
        self.assertEqual(control.claim_until, 0)


if __name__ == "__main__":
    unittest.main()
