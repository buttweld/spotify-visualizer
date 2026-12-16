"""Bounded FFmpeg video decoding and PCM replacement for local eggs."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import threading
import time

import numpy as np


EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}


def find_egg(directory, digit):
    if digit not in tuple(str(n) for n in range(10)):
        return None
    return next(iter(sorted(path for path in Path(directory).glob(f"egg_{digit}_*.*")
                            if path.is_file() and path.suffix.lower() in EXTENSIONS)), None)


class EggPlayer:
    """One decoder; video is paced and PCM shares the app's existing ALSA sink."""
    def __init__(self, size, fps, rate, channels):
        self.size, self.fps = size, fps
        self.rate, self.channels = rate, channels
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._process = None
        self._audio_fd = None
        self._audio_pending = bytearray()
        self.active = False
        self.frame = None

    def start(self, directory, digit):
        path = find_egg(directory, digit)
        if path is None:
            print(f"Egg: no video for button {digit} in {Path(directory).resolve()}", flush=True)
            return False
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            print("Egg: install ffmpeg (including ffprobe) to play local videos.", flush=True)
            return False
        self.close()
        self._stop = threading.Event()
        self.frame = np.zeros((self.size[1], self.size[0], 4), dtype=np.uint8)
        self.frame[:, :, 3] = 255
        self.active = True
        self._thread = threading.Thread(target=self._decode, args=(path,), daemon=True, name="egg")
        self._thread.start()
        return True

    def audio(self, spotify_pcm):
        """Keep Spotify progressing; replace its samples only while the egg runs."""
        with self._lock:
            if not self.active:
                return spotify_pcm
            size = len(spotify_pcm)
            if self._audio_fd is not None:
                try:
                    while len(self._audio_pending) < size:
                        data = os.read(self._audio_fd, size - len(self._audio_pending))
                        if not data:
                            break
                        self._audio_pending.extend(data)
                except BlockingIOError:
                    pass
            # Never split an interleaved sample frame after a partial pipe read.
            alignment = self.channels * 2
            count = min(size, len(self._audio_pending)) // alignment * alignment
            pcm = bytes(self._audio_pending[:count])
            del self._audio_pending[:count]
            return pcm + bytes(size - count)

    def _decode(self, path):
        read_fd = write_fd = None
        process = None
        try:
            # Probe off the display/audio threads; silent videos need no audio output.
            process = subprocess.Popen(
                ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                 "stream=index", "-of", "json", str(path.resolve())],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            with self._lock:
                self._process = process
            probe_output, _ = process.communicate(timeout=5)
            if self._stop.is_set():
                return
            if process.returncode:
                raise ValueError("ffprobe could not read video")
            has_audio = bool(json.loads(probe_output).get("streams"))
            if self._stop.is_set():
                return
            width, height = self.size
            command = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", str(path.resolve()),
                       "-map", "0:v:0", "-an", "-vf",
                       f"fps={self.fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
                       f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
                       "-threads", "1", "-pix_fmt", "bgra", "-f", "rawvideo", "pipe:1"]
            if has_audio:
                read_fd, write_fd = os.pipe()
                os.set_blocking(read_fd, False)
                command += ["-map", "0:a:0", "-vn", "-ac", str(self.channels), "-ar", str(self.rate),
                            "-f", "s16le", f"pipe:{write_fd}"]
            # Inherit stderr so decoder failures reach the service journal without a
            # potentially unbounded diagnostic pipe.
            process.stdout.close()
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       pass_fds=(() if write_fd is None else (write_fd,)))
            if write_fd is not None:
                os.close(write_fd)
                write_fd = None
            with self._lock:
                self._process = process
                self._audio_fd = read_fd
            frame_bytes = width * height * 4
            deadline = None
            while not self._stop.is_set():
                data = bytearray()
                while len(data) < frame_bytes:
                    chunk = process.stdout.read(frame_bytes - len(data))
                    if not chunk:
                        break
                    data.extend(chunk)
                if len(data) != frame_bytes:
                    break
                if deadline is None:
                    deadline = time.monotonic()
                if self._stop.wait(max(0, deadline - time.monotonic())):
                    break
                self.frame = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 4)
                deadline += 1 / self.fps
            if deadline is not None and not self._stop.is_set():
                self._stop.wait(max(0, deadline - time.monotonic()))
            if process.poll() not in (None, 0) and not self._stop.is_set():
                print(f"Egg: decoder failed for {path}; restoring screen/audio", flush=True)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Egg: cannot play {path}: {exc}. Install ffmpeg and check the video.", flush=True)
        finally:
            with self._lock:
                self._audio_fd = None
                self._audio_pending.clear()
                self.active = False
                self._process = None
            if process is not None:
                self._terminate(process)
                process.stdout.close()
            for fd in (read_fd, write_fd):
                if fd is not None:
                    os.close(fd)

    @staticmethod
    def _terminate(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def close(self):
        self._stop.set()
        with self._lock:
            process = self._process
            self.active = False
        if process is not None:
            self._terminate(process)
        if self._thread is not None:
            # A bounded probe may still be in flight; finish before reusing state.
            self._thread.join(timeout=6)
            self._thread = None


class EggOverlay:
    """Coordinate a temporary egg screen without changing the underlying mode."""
    def __init__(self, player, directory):
        self.player = player
        self.directory = directory
        self.visible = False

    @property
    def frame(self):
        return self.player.frame

    def _restore(self, state, now, activity, active_window):
        self.visible = False
        state.switch(state.mode, now)
        # Spotify may have started during the egg. Avoid switching a restored
        # Idle screen to Spectrum for an already ongoing stream.
        state.playback_active = now - activity < active_window

    def tick(self, state, now, activity, active_window):
        """Advance normal transitions, returning whether the screen needs repaint."""
        restored = self.visible and not self.player.active
        if restored:
            self._restore(state, now, activity, active_window)
        if not self.visible:
            state.tick(now, activity, active_window)
        return restored

    def handle_button(self, button, state, now, activity, active_window):
        """Consume egg controls; leave ordinary screen controls to the caller."""
        if self.visible:
            if button == "okay":
                self.player.close()
                self._restore(state, now, activity, active_window)
            return True
        if button in tuple(str(digit) for digit in range(1, 10)):
            self.visible = self.player.start(self.directory, button)
            return True
        return False

    def audio(self, pcm):
        return self.player.audio(pcm)

    def close(self):
        self.player.close()
        self.visible = False
