from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from visualizer.albums.controller import SharedAlbums
from visualizer.albums import api
from visualizer.albums.render import AlbumScreen


URL = 'https://photos.app.goo.gl/exampleAlbum'
PHOTOS = tuple(f'https://lh3.googleusercontent.com/pw/{letter * 24}' for letter in 'abcd')


class AlbumAPITests(unittest.TestCase):
    def test_parser_detects_title_deduplicates_and_excludes_small_images(self):
        html = '<meta content="Holiday &amp; family" property="og:title">' + ','.join([
            json.dumps([PHOTOS[0], 1920, 1080]),
            json.dumps([PHOTOS[0], 640, 480]),
            json.dumps([PHOTOS[1], 100, 100]),
            json.dumps([PHOTOS[2].replace('/', r'\/'), 1080, 1920]).replace('\\\\/', r'\/'),
        ])
        title, photos = api.parse_album(html)
        self.assertEqual(title, 'Holiday & family')
        self.assertEqual(photos, (PHOTOS[0], PHOTOS[2]))
        for html in ('<html>Sign in</html>', ''):
            with self.assertRaises(api.AlbumError):
                api.parse_album(html)

    def test_settings_optional_titles_duplicates_and_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'albums.json'
            def load(data):
                path.write_text(json.dumps(data))
                return api.load_settings(path)
            albums, interval = load({'albums': [{'url': URL}, {'url': URL},
                {'url': 'https://photos.google.com/share/album?key=private', 'title': 'Custom'}]})
            self.assertEqual(interval, 30)
            self.assertEqual(albums, (api.Album(URL), api.Album('https://photos.google.com/share/album?key=private', 'Custom')))
            self.assertEqual(load({'albums': [], 'interval_seconds': 45}), ((), 45))
            for invalid in ({'albums': 'bad'}, {'albums': [{}]}, {'albums': [{'url': URL, 'title': 1}]},
                            {'albums': [{'url': 'https://photos.app.goo.gl.evil.test/private'}]},
                            {'albums': [{'url': 'http://photos.app.goo.gl/private'}]},
                            {'albums': [{'url': 'https://photos.google.com/private'}]},
                            *({'albums': [], 'interval_seconds': value} for value in (True, 0, '30', float('nan')))):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    load(invalid)

    def response(self, status=200, data=b''):
        response = Mock(status_code=status, headers={})
        response.iter_content.return_value = [data]
        session = Mock()
        session.get.return_value.__enter__ = Mock(return_value=response)
        session.get.return_value.__exit__ = Mock(return_value=False)
        return session, response

    def test_download_size_cancellation_rate_limit_and_private_errors(self):
        session, response = self.response(data=b'0123456789')
        with self.assertRaises(api.AlbumError):
            api._read(session, URL, 5, lambda: False)
        session.get.reset_mock()
        with self.assertRaises(api.Cancelled):
            api._read(session, URL, 20, lambda: True)
        session.get.assert_not_called()
        response.status_code = 429
        response.headers = {'Retry-After': '120'}
        with self.assertRaises(api.RateLimited) as caught:
            api._read(session, URL, 20, lambda: False)
        self.assertEqual(caught.exception.retry_after, 120)
        session.get.side_effect = api.requests.ConnectionError('secret shared album URL')
        with self.assertRaises(api.AlbumError) as caught:
            api.fetch_album(session, api.Album(URL))
        self.assertNotIn('secret', str(caught.exception))

    def test_real_decode_at_requested_resolution_without_referer(self):
        image = BytesIO()
        Image.new('RGB', (40, 20), 'red').save(image, format='JPEG')
        session, _ = self.response(data=image.getvalue())
        frame = api.fetch_frame(session, PHOTOS[0], (80, 60))
        self.assertEqual(frame.shape, (60, 80, 4))
        self.assertTrue(session.get.call_args.args[0].endswith('=w80-h60'))
        self.assertNotIn('Referer', session.get.call_args.kwargs['headers'])


class AlbumControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'albums.json'
        self.path.write_text(json.dumps({'albums': [{'url': URL}, {'url': URL + '2', 'title': 'Override'}]}))
        self.albums = SharedAlbums(self.path, (80, 60))
        self.albums._load(0)
        self.albums.set_active(True)

    def load_photos(self, urls=PHOTOS):
        with patch('visualizer.albums.controller.fetch_album', return_value=('Automatic title', urls)), \
                patch('visualizer.albums.controller.time.monotonic', return_value=100):
            self.albums._execute(Mock(), ('album', self.albums.generation, self.albums.albums[self.albums.index]))

    def load_frame(self, url):
        frame = np.ones((60, 80, 4), dtype=np.uint8)
        with patch('visualizer.albums.controller.fetch_frame', return_value=frame):
            self.albums._execute(Mock(), ('photo', self.albums.generation, url))
        return frame

    def test_album_selection_wraps_titles_and_stale_results_are_discarded(self):
        self.load_photos()
        self.assertEqual(self.albums.title, 'Automatic title')
        old_generation = self.albums.generation
        self.albums.button('up', 101)
        self.assertEqual(self.albums.index, 1)
        self.load_photos()
        self.assertEqual(self.albums.title, 'Override')
        old_frame = self.load_frame(self.albums._wanted()[0])
        saved = dict(self.albums.ready)
        with patch('visualizer.albums.controller.fetch_frame', return_value=old_frame):
            self.albums._execute(Mock(), ('photo', old_generation, PHOTOS[0]))
        self.assertEqual(self.albums.ready.keys(), saved.keys())
        for url in saved:
            self.assertIs(self.albums.ready[url], saved[url])
        self.albums.button('down', 102)
        self.assertEqual(self.albums.index, 0)
        self.assertEqual(self.albums.ready, {})
        self.assertIsNone(self.albums.snapshot(102)[0])

    def test_prefetch_is_bounded_timer_waits_for_decode_and_label_expires(self):
        self.load_photos()
        current, following = self.albums._wanted()
        self.assertIsNone(self.albums.snapshot(1000)[0])  # Loading does not skip pictures.
        frame = self.load_frame(current)
        self.load_frame(following)
        self.assertIs(self.albums.snapshot(1001)[0], frame)
        self.assertEqual(self.albums.state.next_photo_at, 1031)
        self.assertIn('Automatic title', self.albums.snapshot(1002.99)[3])
        self.assertIsNone(self.albums.snapshot(1003)[3])
        self.assertIsNot(self.albums.snapshot(1031)[0], frame)
        self.assertEqual(self.albums.state.next_photo_at, 1061)
        self.assertLessEqual(len(self.albums.ready), 2)
        self.albums.button('right', 1032)
        self.assertLessEqual(len(self.albums.ready), 2)
        self.albums.button('left', 1033)
        self.assertEqual(self.albums._wanted()[0], following)

    def test_each_complete_cycle_reshuffles_without_a_boundary_repeat(self):
        self.load_photos()
        first = []
        for _ in PHOTOS:
            first.append(self.albums._wanted()[0])
            self.albums.button('right', 101)
        second = []
        for _ in PHOTOS:
            second.append(self.albums._wanted()[0])
            self.albums.button('right', 102)
        self.assertCountEqual(first, PHOTOS)
        self.assertCountEqual(second, PHOTOS)
        self.assertNotEqual(first[-1], second[0])

    def test_rate_limit_retains_photo_and_failed_album_can_be_skipped(self):
        self.load_photos()
        current = self.albums._wanted()[0]
        with patch('visualizer.albums.controller.fetch_frame', side_effect=api.RateLimited('Rate limited', 120)), \
                patch('visualizer.albums.controller.time.monotonic', return_value=100):
            self.albums._execute(Mock(), ('photo', self.albums.generation, current))
        self.assertEqual(self.albums.retry_at, 220)
        self.assertEqual(self.albums._wanted()[0], current)
        self.assertNotIn(current, self.albums.failed)
        self.albums.button('down', 101)
        self.assertIsNone(self.albums._job(101))
        self.assertIsNotNone(self.albums._job(220))

    def test_invalid_reload_keeps_valid_album_and_frames(self):
        self.load_photos()
        frame = self.load_frame(self.albums._wanted()[0])
        self.path.write_text('{')
        self.albums._load(101)
        self.assertIs(self.albums.snapshot(101)[0], frame)
        self.assertEqual(len(self.albums.albums), 2)

    def test_bad_images_do_not_stall_a_later_shuffled_cycle(self):
        self.load_photos()
        self.albums.failed.update(PHOTOS[:3])
        self.albums.state.photo_order = [0, 1, 2, 3]
        self.albums.state.photo_index = 0
        self.albums.snapshot(101)
        self.assertEqual(self.albums._wanted()[0], PHOTOS[3])
        self.load_frame(PHOTOS[3])
        self.albums.snapshot(102)
        with patch('visualizer.state.random.shuffle', side_effect=lambda order: order.sort()):
            self.assertIsNotNone(self.albums.snapshot(132)[0])
        self.assertEqual(self.albums._wanted()[0], PHOTOS[3])

    def test_worker_stays_offline_until_active_and_discards_hidden_result(self):
        worker = SharedAlbums(self.path, (80, 60))
        entered, release = threading.Event(), threading.Event()
        def fetch(*args):
            entered.set()
            release.wait(2)
            return 'Title', PHOTOS
        with patch('visualizer.albums.controller.fetch_album', side_effect=fetch) as fetched:
            worker.start()
            try:
                self.assertFalse(entered.wait(.05))
                fetched.assert_not_called()
                worker.set_active(True)
                self.assertTrue(entered.wait(2))
                worker.set_active(False)
                release.set()
            finally:
                worker.close()
            self.assertEqual(worker.ready, {})
            self.assertEqual(worker.urls, ())
            self.assertEqual(fetched.call_count, 1)


class AlbumRenderingTests(unittest.TestCase):
    def test_caches_frames_and_restores_unmodified_photo_after_title(self):
        screen = AlbumScreen((320, 180))
        photo = np.zeros((180, 320, 4), dtype=np.uint8)
        view = (photo, 'Summer', '', '1/5 Summer')
        overlay = screen.frame(view)
        self.assertIs(screen.frame(view), overlay)
        self.assertTrue(overlay.any())
        self.assertFalse(photo.any())
        self.assertIs(screen.frame((photo, 'Summer', '', None)), photo)
        self.assertEqual(screen.frame((None, 'Albums', 'Loading…', None)).shape, photo.shape)


if __name__ == '__main__':
    unittest.main()
