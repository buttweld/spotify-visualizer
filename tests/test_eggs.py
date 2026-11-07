import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from visualizer.eggs import EggPlayer, find_egg


class EggTests(unittest.TestCase):
    def test_numbered_file_lookup_is_sorted_and_ignores_nonvideos(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ('egg_1_z.mp4', 'egg_1_a.webm', 'egg_10_other.mp4', 'egg_1_0.txt'):
                Path(directory, name).touch()
            self.assertEqual(find_egg(directory, '1').name, 'egg_1_a.webm')
            self.assertIsNone(find_egg(directory, '2'))
            self.assertIsNone(find_egg(directory, '*'))

    def test_pcm_replaces_spotify_handles_partial_samples_and_restores(self):
        player = EggPlayer((48, 28), 24, 44100, 2)
        spotify = b'\x11' * 16
        self.assertEqual(player.audio(spotify), spotify)
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        try:
            player.active = True
            player._audio_fd = read_fd
            os.write(write_fd, b'\x22' * 6)
            self.assertEqual(player.audio(spotify), b'\x22' * 4 + bytes(12))
            os.write(write_fd, b'\x33' * 2)
            self.assertEqual(player.audio(spotify), b'\x22' * 2 + b'\x33' * 2 + bytes(12))
            self.assertEqual(player.audio(spotify), bytes(16))
            player.close()
            self.assertEqual(player.audio(spotify), spotify)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_missing_file_or_tools_preserves_audio_and_screen(self):
        player = EggPlayer((48, 28), 24, 44100, 2)
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(player.start(directory, '1'))
            Path(directory, 'egg_1_test.mp4').touch()
            with patch('visualizer.eggs.shutil.which', return_value=None):
                self.assertFalse(player.start(directory, '1'))
        self.assertFalse(player.active)
        self.assertIsNone(player.frame)
        self.assertEqual(player.audio(b'spotify'), b'spotify')

    def test_decoder_failure_unmutes_and_cleans_up(self):
        player = EggPlayer((48, 28), 24, 44100, 2)
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'egg_1_test.mp4').touch()
            with patch('visualizer.eggs.shutil.which', return_value='/usr/bin/ffmpeg'), \
                    patch('visualizer.eggs.subprocess.Popen', side_effect=OSError('decoder failed')):
                self.assertTrue(player.start(directory, '1'))
                player._thread.join(1)
            self.assertFalse(player.active)
            self.assertEqual(player.audio(b'spotify'), b'spotify')
            player.close()


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg not installed')
class RealDecoderTests(unittest.TestCase):
    def test_sound_silent_completion_and_early_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            for silent in (False, True):
                path = Path(directory, 'egg_1_test.mp4')
                command = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=red:s=96x54:r=24']
                if not silent:
                    command += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100']
                subprocess.run(command + ['-t', '0.5', '-c:v', 'mpeg4', str(path)], check=True)
                for early in (False, True):
                    player = EggPlayer((48, 28), 24, 44100, 2)
                    self.assertTrue(player.start(directory, '1'))
                    deadline = time.monotonic() + 5
                    heard = False
                    saw_video = False
                    while player.active and time.monotonic() < deadline:
                        heard |= any(player.audio(bytes(7352)))
                        saw_video |= player.frame is not None and bool(player.frame[:, :, :3].any())
                        if early and saw_video:
                            player.close()
                        time.sleep(1 / 24)
                    self.assertFalse(player.active, 'decoder did not complete')
                    player.close()
                    self.assertTrue(saw_video)
                    if not early:
                        self.assertEqual(heard, not silent)
                    self.assertEqual(player.audio(b'spotify'), b'spotify')
                    self.assertIsNone(player._process)
                    self.assertIsNone(player._audio_fd)
