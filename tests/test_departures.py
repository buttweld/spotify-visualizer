from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from visualizer import config
from visualizer.departures import api
from visualizer.departures.controller import Board, Departures, matching_departures, transport_kind
from visualizer.departures.render import DepartureScreen
from visualizer.departures.settings import Stop, load_stops

NOW = datetime(2026, 12, 13, 17, 42, tzinfo=api.TIMEZONE)


def row(line='33', mot='5', minutes=3, product=''):
    return dict(line=line, mot=mot, when=NOW + timedelta(minutes=minutes), direction='Königsplatz', product=product)


class SettingsTests(unittest.TestCase):
    def test_names_and_independent_entry_counts_with_optional_filters(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'stops.json'
            path.write_text(json.dumps({'stops': ['Senkelbach', {'name': 'Jakobertor', 'entries': 2, 'lines': ['33'], 'transport': ['bus']}]}))
            stops = load_stops(path, 6)
            self.assertEqual(stops[0], Stop('Senkelbach', 6))
            self.assertEqual(stops[1], Stop('Jakobertor', 2, ('33',), ('bus',)))
            for invalid in ({'name': 'X', 'entries': 0}, {'name': 'X', 'entries': True},
                            {'name': 'X', 'lines': '33'}, {'name': 'X', 'transport': ['plane']}, {'name': ''}):
                path.write_text(json.dumps({'stops': [invalid]}))
                with self.assertRaises(ValueError):
                    load_stops(path)

    def test_checked_in_example_is_valid_without_fixing_user_stop_choices(self):
        stops = load_stops('examples/config.json')
        self.assertTrue(stops)
        self.assertTrue(all(stop.name and 1 <= stop.entries <= 100 for stop in stops))


class ApiTests(unittest.TestCase):
    def test_real_efa_mot_type_and_estimated_time(self):
        departure = api.normalize_departure({
            'servingLine': {'number': 'RB 87', 'motType': '13', 'symbol': 'RB87', 'direction': 'Donauwörth'},
            'dateTime': {'year': '2026', 'month': '12', 'day': '13', 'hour': '17', 'minute': '42'},
            'realDateTime': {'year': '2026', 'month': '12', 'day': '13', 'hour': '17', 'minute': '45'},
        })
        self.assertEqual(departure['mot'], '13')
        self.assertEqual(departure['when'], NOW + timedelta(minutes=3))
        self.assertEqual(departure['delay_min'], 3)
        self.assertEqual(transport_kind(departure), 'regional_train')

    def test_regional_filter_excludes_ice_bus_and_tram_and_applies_limit_after_filtering(self):
        stop = Stop('Hauptbahnhof', 2, transport=('regional_train',))
        rows = [row('ICE 109', '16', 1), row('4', '4', 2), row('RE73', '0', 4),
                row('33', '5', 3), row('RB 87', '13', 6), row('RE 9', '0', 5), row('RB 13', '13', -1)]
        self.assertEqual([r['line'] for r in matching_departures(stop, rows, NOW)], ['RE73', 'RE 9'])
        rows[2]['cancelled'] = True
        self.assertEqual([r['line'] for r in matching_departures(stop, rows, NOW)], ['RE 9', 'RB 87'])

    def test_exact_line_filter_and_space_insensitive_train_names(self):
        stop = Stop('Jakobertor', 3, ('33',), ('bus',))
        self.assertEqual([r['line'] for r in matching_departures(stop, [row('133'), row('33'), row('33', '4')], NOW)], ['33'])
        stop = Stop('Hbf', 3, ('RE 9',), ('regional_train',))
        self.assertEqual(len(matching_departures(stop, [row('RE9', '0')], NOW)), 1)

    def test_empty_list_is_valid_but_missing_list_is_an_error(self):
        with patch.object(api, 'get_json', return_value={'departureList': []}):
            self.assertEqual(api.get_departures('base', '1', 100), [])
        with patch.object(api, 'get_json', return_value={'error': 'unavailable'}):
            with self.assertRaises(RuntimeError):
                api.get_departures('base', '1', 100)

    def test_stop_resolution_has_no_rathausplatz_special_case(self):
        with patch.object(api, 'get_json', return_value={'locations': [
            {'id': '1', 'name': 'Augsburg, Rathausplatz', 'matchQuality': 1},
            {'id': '2', 'name': 'Augsburg, Senkelbach', 'matchQuality': 100},
        ]}):
            self.assertEqual(api.find_stop('base', 'Senkelbach')[0], '2')


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'stops.json'
        self.path.write_text(json.dumps({'stops': [{'name': 'Jakobertor', 'entries': 2, 'lines': ['33']}]}))
        self.controller = Departures(self.path)
        self.controller.set_active(True)
        self.addCleanup(self.controller.close)

    def test_live_reload_caches_stop_lookup_and_preserves_rows_on_network_failure(self):
        future = row(minutes=3)
        with patch.object(api, 'find_stop', return_value=('sid', 'Jakobertor')) as find, \
                patch.object(api, 'get_departures', return_value=[future]) as fetch, \
                patch('visualizer.departures.controller.datetime') as clock:
            clock.now.return_value = NOW
            self.controller.refresh_once()
            self.assertEqual(self.controller.snapshot()[0][0].departures, (future,))
            self.assertEqual(fetch.call_args.args[2], 100)
            updated_at = self.controller.snapshot()[2]
            self.assertEqual(updated_at, NOW)
            clock.now.return_value = NOW + timedelta(minutes=1)
            fetch.side_effect = RuntimeError('offline')
            self.controller.refresh_once()
            board = self.controller.snapshot()[0][0]
            self.assertEqual(board.departures, (future,))
            self.assertIn('Offline', board.status)
            self.assertEqual(self.controller.snapshot()[2], updated_at)
            find.assert_called_once()
            self.path.write_text('broken')
            self.controller.refresh_once()
            self.assertTrue(self.controller.snapshot()[1])
            self.assertEqual(self.controller.snapshot()[0][0].departures, (future,))

    def test_one_failed_stop_does_not_prevent_other_stops(self):
        self.path.write_text(json.dumps({'stops': ['Jakobertor', 'Senkelbach']}))
        with patch.object(api, 'find_stop', side_effect=[RuntimeError('no stop'), ('sid', 'Senkelbach')]), \
                patch.object(api, 'get_departures', return_value=[row(minutes=1000000)]):
            self.controller.refresh_once()
        boards, _, _ = self.controller.snapshot()
        self.assertEqual(len(boards), 2)
        self.assertEqual(boards[0].status, 'Departures unavailable')
        self.assertEqual(len(boards[1].departures), 1)

    def test_manual_refresh_wakes_worker_and_coalesces_presses_during_a_request(self):
        first, release, second = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def refresh():
            calls.append(threading.current_thread().name)
            if len(calls) == 1:
                first.set()
                release.wait(2)
            else:
                second.set()
        self.controller.refresh = 3600
        with patch.object(self.controller, 'refresh_once', side_effect=refresh):
            self.controller.start()
            try:
                self.assertTrue(first.wait(1))
                for _ in range(10):
                    self.controller.request_refresh()
                release.set()
                self.assertTrue(second.wait(1))
                self.controller.close()
                self.assertFalse(self.controller._thread.is_alive())
                self.assertEqual(calls, ['departures', 'departures'])
            finally:
                release.set()

    def test_no_startup_or_manual_polling_until_visible_and_refresh_on_return(self):
        self.controller.set_active(False)
        self.controller.refresh = 3600
        fetched = threading.Event()
        with patch.object(self.controller, 'refresh_once', side_effect=lambda: fetched.set()) as refresh:
            self.controller.start()
            self.controller.request_refresh()
            self.assertFalse(fetched.wait(.05))
            self.controller.set_active(True)
            self.assertTrue(fetched.wait(1))
            self.controller.set_active(False)
            # Wait for the worker to become idle, then make sure hidden refreshes
            # cannot wake a fetch and re-entry starts another one immediately.
            self.controller.close()
            refresh.assert_called_once()
        # A fresh worker preserves its cache across visibility changes.
        controller = Departures(self.path, refresh=3600)
        self.addCleanup(controller.close)
        first, resumed = threading.Event(), threading.Event()
        calls = []
        def fetch():
            calls.append(1)
            (first if len(calls) == 1 else resumed).set()
        with patch.object(controller, 'refresh_once', side_effect=fetch):
            controller.start()
            controller.set_active(True)
            self.assertTrue(first.wait(1))
            controller.set_active(False)
            controller.request_refresh()
            self.assertFalse(resumed.wait(.05))
            controller.set_active(True)
            self.assertTrue(resumed.wait(1))
            controller.close()
            self.assertEqual(len(calls), 2)

    def test_hiding_during_lookup_does_not_start_departure_request(self):
        def find(*args):
            self.controller.set_active(False)
            return 'sid', 'Jakobertor'
        with patch.object(api, 'find_stop', side_effect=find), patch.object(api, 'get_departures') as fetch:
            self.controller.refresh_once()
            fetch.assert_not_called()

    def test_hiding_during_fetch_skips_remaining_stops_and_keeps_received_data(self):
        self.path.write_text(json.dumps({'stops': ['Jakobertor', 'Senkelbach']}))
        def fetch(*args):
            self.controller.set_active(False)
            return [row(minutes=1000000)]
        with patch.object(api, 'find_stop', return_value=('sid', 'Jakobertor')) as find, \
                patch.object(api, 'get_departures', side_effect=fetch) as requested:
            self.controller.refresh_once()
        find.assert_called_once()
        requested.assert_called_once()
        self.assertEqual(len(self.controller.snapshot()[0][0].departures), 1)
        self.controller.refresh_once()
        self.assertEqual(len(self.controller.snapshot()[0][0].departures), 1)

    def test_slow_http_does_not_block_snapshot_or_shutdown(self):
        entered, release = threading.Event(), threading.Event()
        def slow(*args):
            entered.set()
            release.wait(5)
            return 'sid', 'Jakobertor'
        with patch.object(api, 'find_stop', side_effect=slow), patch.object(api, 'get_departures', return_value=[]):
            self.controller.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.controller.snapshot()[0][0].stop.name, 'Jakobertor')
                self.controller.close()
                self.assertTrue(self.controller._stop.is_set())
            finally:
                release.set()
                self.controller._thread.join(1)


class RendererTests(unittest.TestCase):
    def test_four_stops_paginate_with_padding_and_frame_cache_refreshes_countdown(self):
        screen = DepartureScreen()
        boards = tuple(Board(stop, tuple(row(minutes=i+3) for i in range(4)), '') for stop in (Stop(name, 4) for name in ('First', 'Second', 'Third', 'Fourth')))
        frame = screen.frame(boards, now=NOW)
        self.assertEqual(frame.shape, (1080, 1920, 4))
        self.assertEqual(screen.page_count, 2)
        self.assertEqual([chunk[0].stop for page in screen._pages(boards) for chunk in page],
                         [board.stop for board in boards])
        self.assertIs(screen.frame(boards, now=NOW), frame)
        self.assertIsNot(screen.frame(boards, now=NOW+timedelta(minutes=1)), frame)
        # Orange always has a larger red channel than green; no green emphasis.
        self.assertTrue(np.all(frame[:, :, 2] >= frame[:, :, 1]))

    def test_large_per_stop_count_continues_across_pages_without_truncating_requested_rows(self):
        screen = DepartureScreen()
        boards = (Board(Stop('Augsburg Hauptbahnhof', 50)),)
        pages = screen._pages(boards)
        self.assertEqual(sum(chunk[2] for page in pages for chunk in page), 50)
        screen.frame(boards, now=NOW, monotonic=1)
        self.assertGreater(screen.page_count, 1)
        screen.button('right', 2)
        self.assertEqual(screen.page, 1)
        screen.button('left', 3)
        self.assertEqual(screen.page, 0)
        with patch.object(screen.c, "DEPARTURES_PAGE_SECONDS", 10):
            screen.enter(3)
            screen.frame(boards, now=NOW, monotonic=14)
            self.assertEqual(screen.page, 1)

    def test_divider_padding_is_consistent_above_titles_and_below_table_headers(self):
        from PIL import ImageDraw
        screen = DepartureScreen()
        boards = (Board(Stop('First', 1), (row(),), ''), Board(Stop('Second', 1), (row(),), ''))
        with patch.object(ImageDraw.ImageDraw, 'text', autospec=True) as texts, \
                patch.object(ImageDraw.ImageDraw, 'line', autospec=True) as lines:
            screen.frame(boards, now=NOW)
        separators = [call.args[1][1] for call in lines.call_args_list]
        for call in texts.call_args_list:
            _, (_, y), value = call.args[:3]
            if value.startswith('> '):
                previous = max(line for line in separators if line < y)
                self.assertEqual(y - previous, config.DEPARTURES_STOP_GAP)
            elif value == '33':
                previous = max(line for line in separators if line < y)
                self.assertEqual(y - previous, config.DEPARTURES_HEADER_GAP)

    def test_last_updated_uses_page_indicator_font_and_changes_only_on_refresh(self):
        from PIL import ImageDraw
        screen = DepartureScreen()
        boards = (Board(Stop('Hbf', 100)),)
        with patch.object(ImageDraw.ImageDraw, 'text', autospec=True) as texts:
            first = screen.frame(boards, now=NOW, updated_at=NOW)
        footer = next(c for c in texts.call_args_list if c.args[2] == 'Last Updated: 17:42:00')
        indicator = next(c for c in texts.call_args_list if '< >' in c.args[2])
        self.assertIs(footer.kwargs['font'], indicator.kwargs['font'])
        self.assertEqual(footer.args[1][0], screen.margin)
        self.assertEqual(footer.args[1][1], indicator.args[1][1])
        self.assertIs(screen.frame(boards, now=NOW, updated_at=NOW), first)
        self.assertIsNot(screen.frame(boards, now=NOW, updated_at=NOW+timedelta(seconds=1)), first)
        with patch.object(ImageDraw.ImageDraw, 'text', autospec=True) as texts:
            screen.frame((), now=NOW)
        self.assertTrue(any(c.args[2] == 'Last Updated: --:--:--' for c in texts.call_args_list))

    def test_missing_config_and_empty_departures_render_without_exception(self):
        screen = DepartureScreen()
        self.assertEqual(screen.frame((), 'Configure user/config.json', now=NOW).shape, (1080, 1920, 4))
        screen.frame((Board(Stop('Senkelbach')),), now=NOW)

    def test_custom_resolution_fonts_and_disabled_automatic_paging(self):
        options = {k: getattr(config, k) for k in dir(config) if k.startswith('DEPARTURES_')}
        options.update(DEPARTURES_SIZE=(1280,720), DEPARTURES_FONT_SIZE=24, DEPARTURES_TITLE_SIZE=24,
                       DEPARTURES_CLOCK_SIZE=30, DEPARTURES_PAGE_SECONDS=0)
        screen = DepartureScreen(SimpleNamespace(**options))
        boards = (Board(Stop('Very long destination ' * 20, 50)),)
        self.assertEqual(screen.frame(boards, now=NOW).shape, (720,1280,4))
        screen.frame(boards, now=NOW, monotonic=1000)
        self.assertEqual(screen.page, 0)


if __name__ == '__main__':
    unittest.main()
