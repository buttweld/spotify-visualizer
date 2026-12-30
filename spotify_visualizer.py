"""Raspotify FIFO -> HDMI audio + Winamp-style DRM spectrum visualization.

Expected Raspotify settings:
    LIBRESPOT_BACKEND="pipe"
    LIBRESPOT_DEVICE="/run/spotify-vis/audio.pcm"
    LIBRESPOT_FORMAT="S16"

Start this program before initiating Spotify Connect playback.
"""

from collections import deque
from contextlib import ExitStack
import os
import getpass
import re
import queue
import socket
import subprocess
import signal
import threading
import textwrap
import time
from datetime import datetime, timezone
import numpy as np
from drm_display import Screen
from PIL import Image, ImageDraw, ImageFont

from visualizer.audio import PCMInput, write_pcm
from visualizer.eggs import EggOverlay, EggPlayer
from hdmi_cec import monitor_cec
from visualizer.state import DisplayState, Mode
from visualizer.render import Output, Spectrum
from visualizer.kms import KmsError
from visualizer.tv import SettingsWorker, TVPower
from visualizer.spotify.controller import SpotifyController
from visualizer.spotify.api import PLAYBACK_BUTTONS
from visualizer.lyrics.controller import LyricsController
from visualizer.lyrics.render import FONT
from visualizer.photos.controller import PhotoLibrary, PhotoFrames
from visualizer.photos.render import instruction_frame
from visualizer.departures.controller import Departures
from visualizer.departures.render import DepartureScreen
from visualizer.albums.controller import SharedAlbums
from visualizer.albums.render import AlbumScreen

from visualizer.config import *

WINDOW = np.hanning(FFT_SIZE).astype(np.float32)
FREQ = np.fft.rfftfreq(FFT_SIZE, 1.0 / RATE)
EDGES = np.geomspace(40, 16000, BANDS + 1)
BINS = []
for i in range(BANDS):
    start = max(1, int(np.searchsorted(FREQ, EDGES[i])))
    end = max(start + 1, int(np.searchsorted(FREQ, EDGES[i + 1])))
    BINS.append((start, end))

# Bounded history of 38-value FFT results (~160 bytes per frame).
spectrum_history = deque(maxlen=max(4, int(max(VISUAL_DELAY, VISUAL_DELAY_MAX) * FPS) + 5))
zero_levels = np.zeros(BANDS, dtype=np.float32)
lock = threading.Lock()
stop = threading.Event()
last_audio_activity = time.monotonic() - IDLE_TIMEOUT
visual_delay = min(VISUAL_DELAY_MAX, max(0.0, VISUAL_DELAY))
visual_delay_info_until = 0.0


eggs = EggOverlay(EggPlayer(SPECTRUM_SIZE, FPS, RATE, CHANNELS), EGGS_DIR)
remote_events = queue.SimpleQueue()
cec_events = queue.SimpleQueue()
cec_commands = queue.Queue(maxsize=8)
hdmi_audio_enabled = threading.Event()


def handle_cec_press(button):
    """Keep CEC input responsive while the display handles queued actions."""
    remote_events.put(button)


def adjust_visual_delay(button):
    """Adjust spectrum timing once per Up/Down press outside the photo screen."""
    global visual_delay, visual_delay_info_until
    if button not in ("up", "down"):
        return
    adjustment = VISUAL_DELAY_STEP if button == "up" else -VISUAL_DELAY_STEP
    with lock:
        visual_delay = round(min(VISUAL_DELAY_MAX, max(0.0, visual_delay + adjustment)), 6)
        delay_ms = round(visual_delay * 1000)
        visual_delay_info_until = time.monotonic() + VISUAL_DELAY_INFO_TIMEOUT
    print(f"\nSpectrum delay: {delay_ms} ms", flush=True)


def visual_delay_info(now):
    """Return the temporary delay label. Caller must hold lock."""
    if now < visual_delay_info_until:
        return f"spectrum delay: {round(visual_delay * 1000):+d} ms"
    return None


def render_delay_info(text, font_size=12):
    """Render a small BGRA label, cached by the display loop until it changes."""
    font = ImageFont.truetype(str(FONT), font_size)
    width = font.getbbox(text)[2] + 1
    image = Image.new("1", (width, max(24, font_size * 2)), 0)
    ImageDraw.Draw(image).text((0, 0), text, font=font, fill="white")
    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    patch = np.empty((image.height, width, 4), dtype=np.uint8)
    patch[:, :, :3] = rgb[:, :, ::-1]
    patch[:, :, 3] = 255
    return patch


def show_delay_info(canvas, patch, idle=False, clear=True, position=None):
    """Replace the delay line, including clearing it when the timer expires."""
    x, y = position if position is not None else (24, 144 if idle else 24)
    height, width = canvas.shape[:2]
    if y >= height or x >= width:
        return
    bottom = min(y + 24, height)
    if clear:
        canvas[y:bottom, x:] = BG
    if patch is not None:
        right = min(x + patch.shape[1], width)
        canvas[y:bottom, x:right] = patch[:bottom - y, :right - x]


def delayed_spectrum(now):
    """Return the newest eligible spectrum. Caller must hold lock."""
    cutoff = now - visual_delay
    # Keep older frames so increasing the delay can use them immediately.
    for timestamp, spectrum in reversed(spectrum_history):
        if timestamp <= cutoff:
            return spectrum
    return zero_levels


def local_ipv4():
    """Read the preferred LAN source IP without sending network traffic."""
    try:
        result = subprocess.run(
            ["ip", "-4", "route", "get", "1.1.1.1"],
            capture_output=True, text=True, timeout=2, check=True,
        )
        match = re.search(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})", result.stdout)
        if match:
            return match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        result = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            capture_output=True, text=True, timeout=2, check=True,
        )
        match = re.search(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})/", result.stdout)
        if match:
            return match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return "Not connected"


QR_PENDING_MENU = ("Scan to choose your photos", [
    "Preparing your QR code…", "Selected photos stay on this Pi until deleted.",
    "No selection? Your saved photos will continue.",
    "",
], None)


def draw_idle_screen(width, height, menu=QR_PENDING_MENU, connection_info=(), delay_text=None):
    """Idle is the photo-selection QR menu, including casting and SSH details."""
    title, lines, qr = menu
    wrapped = [part for line in lines for part in (textwrap.wrap(line, 62) or [""])]
    canvas = instruction_frame(title, (wrapped[:4] + list(connection_info))[:8], qr,
        size=(width, height), subtitle="SPOTIFY RECEIVER  /  SPECTRUM VISUALIZER /  GOOGLE PHOTOS SLIDE SHOW",
        footer="OK: next screen")
    if delay_text:
        overlay_photo_info(canvas, render_delay_info(delay_text))
    return canvas


def network_worker(updates):
    while not stop.is_set():
        user = os.environ.get("SUDO_USER") or getpass.getuser()
        ip = local_ipv4()
        updates.put([f"Spotify Connect: {DEVICE_NAME}",
                     f"SSH: {user}@{ip}", f"Hostname: {socket.gethostname()}"])
        stop.wait(IDLE_REFRESH)


def read_chunk(fifo, size):
    """Accumulate a complete audio chunk; never discard partial sample frames."""
    chunks = []
    remaining = size

    while remaining and not stop.is_set():
        data = fifo.read(remaining)
        if not data:
            return None  # Writer disconnected; discard incomplete final chunk.
        chunks.append(data)
        remaining -= len(data)

    return b"".join(chunks) if not stop.is_set() else None


def audio_worker():
    """Consume Spotify PCM, forward it to HDMI, and compute FFT levels."""
    chunk_bytes = HOP * CHANNELS * 2
    buffer = np.zeros(FFT_SIZE, dtype=np.float32)
    global last_audio_activity

    while not stop.is_set():
        player = None
        try:
            print("Opening shared HDMI audio output...", flush=True)
            with PCMInput(FIFO, stop, CHANNELS) as fifo:
                player = subprocess.Popen(
                    [
                        "aplay", "-q", "-D", AUDIO_DEVICE,
                        "-t", "raw", "-f", "S16_LE",
                        "-r", str(RATE), "-c", str(CHANNELS),
                        "-B", str(ALSA_BUFFER), "-F", str(ALSA_PERIOD),
                    ],
                    stdin=subprocess.PIPE,
                    bufsize=0,
                )
                os.set_blocking(player.stdin.fileno(), False)
                print("HDMI audio ready; waiting for Spotify or egg audio", flush=True)
                buffer.fill(0)

                while not stop.is_set():
                    chunk_started = time.monotonic()
                    pcm = read_chunk(fifo, chunk_bytes)
                    if pcm is None:
                        break

                    # Feed audio first. An ALSA write may block until there is room.
                    sent = write_pcm(player.stdin, eggs.audio(pcm), stop, hdmi_audio_enabled)
                    if not sent:
                        # With HDMI stopped there is no ALSA clock to pace input.
                        # Keep draining Spotify at its sample rate, never build a backlog.
                        stop.wait(max(0, HOP/RATE-(time.monotonic()-chunk_started)))

                    samples = np.frombuffer(pcm, dtype="<i2")
                    mono = samples.reshape(-1, CHANNELS).mean(axis=1)
                    mono = mono.astype(np.float32) / 32768.0
                    # Silence alone is not active playback. Update the
                    # timestamp while holding the same lock used by rendering.
                    rms = float(np.sqrt(np.mean(mono * mono)))
                    if rms > IDLE_RMS_THRESHOLD:
                        with lock:
                            last_audio_activity = time.monotonic()

                    n = min(len(mono), FFT_SIZE)
                    buffer[:-n] = buffer[n:]
                    buffer[-n:] = mono[-n:]

                    spectrum = np.abs(np.fft.rfft(buffer * WINDOW))
                    spectrum *= 2.0 / WINDOW.sum()
                    updated = np.empty(BANDS, dtype=np.float32)

                    for i, (a, b) in enumerate(BINS):
                        magnitude = float(np.max(spectrum[a:b]))
                        db = 20.0 * np.log10(max(magnitude, 1e-9))
                        updated[i] = np.clip(
                            (db - DB_MIN) / (DB_MAX - DB_MIN), 0.0, 1.0
                        )

                    with lock:
                        spectrum_history.append((time.monotonic(), updated))

        except (OSError, BrokenPipeError, ValueError) as exc:
            if not stop.is_set():
                print(f"Audio error: {exc}", flush=True)
                time.sleep(1)

        finally:
            if player is not None:
                if player.stdin is not None and not player.stdin.closed:
                    player.stdin.close()
                try:
                    player.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    player.terminate()
                    player.wait()

            with lock:
                spectrum_history.clear()
            buffer.fill(0)


def main():
    if not os.path.exists(FIFO):
        raise FileNotFoundError(f"FIFO does not exist: {FIFO}")

    stop.clear()
    hdmi_audio_enabled.clear()
    tv_settings = SettingsWorker(USER_CONFIG)
    spotify = SpotifyController(tv_settings, SPOTIFY_PRESETS, SPOTIFY_TOKEN, ALARM_STATE, DEVICE_NAME)
    power = TVPower(time.monotonic())
    library = PhotoLibrary(PHOTO_CACHE, PHOTO_TOKEN, PHOTOS_SIZE, stop)
    photo_frames = PhotoFrames(PHOTOS_SIZE)
    departures = Departures(USER_CONFIG, DEPARTURES_REFRESH, DEPARTURES_ENTRIES,
                            request_limit=DEPARTURES_REQUEST_LIMIT)
    departure_screen = DepartureScreen()
    albums = SharedAlbums(ALBUMS_CONFIG, ALBUMS_SIZE, ALBUM_INTERVAL)
    album_screen = AlbumScreen(ALBUMS_SIZE)
    lyrics = LyricsController(LYRICS_EVENT_SOCKET, LYRICS_CACHE,
                              LYRICS_HTTP_TIMEOUT, LYRICS_RETRY_SECONDS, LYRICS_DELAY_MS,
                              LYRICS_DELAY_STEP_MS, SONG_INFO_SECONDS)
    audio_thread = threading.Thread(target=audio_worker, daemon=True, name="audio")
    cec_thread = threading.Thread(
        target=monitor_cec, args=(handle_cec_press, stop, CEC_DEVICE),
        kwargs={"on_event": cec_events.put, "commands": cec_commands}, daemon=True,
    )
    info_updates = queue.SimpleQueue()
    info_thread = threading.Thread(target=network_worker, args=(info_updates,), daemon=True)
    try:
        # Acquire DRM only when visible. Spotify and CEC must work even when
        # the TV is off at boot or a hotplug temporarily removes the display.
        with ExitStack() as displays:
            output = None
            hdmi_enabled = False
            next_hdmi_attempt = 0.0
            hdmi_error = None
            state = DisplayState(time.monotonic(), IDLE_TIMEOUT, PHOTO_INTERVAL, PHOTO_INTERVAL_STEP)
            spectrum = Spectrum(SPECTRUM_SIZE)
            connection_info = [f"Spotify Connect: {DEVICE_NAME}", "SSH: detecting network…"]
            lyrics.start()
            audio_thread.start()
            cec_thread.start()
            info_thread.start()
            tv_settings.start()
            spotify.start()
            departures.start()
            albums.start()
            library.start()
            library.select()

            paths = ()
            menu = QR_PENDING_MENU
            menu_revision = 0
            photos_revision = 0
            last_key = None
            previous_frame = time.monotonic()
            visible_mode = Mode.IDLE
            delay_label_kind = "spectrum"
            delay_changed_at = float("-inf")
            while not stop.is_set():
                now = time.monotonic()
                dt = min(now - previous_frame, .1)
                previous_frame = now
                with lock:
                    activity = last_audio_activity
                    target = delayed_spectrum(now)
                while True:
                    try:
                        event = cec_events.get_nowait()
                        previous_tv = (power.tv_on, power.selected, power.physical)
                        power.event(event, now)
                        if previous_tv != (power.tv_on, power.selected, power.physical):
                            print(f'TV CEC: {event}; power={power.tv_on}, Pi selected={power.selected}', flush=True)
                    except queue.Empty:
                        break
                playing = lyrics.is_playing(now) or now-activity < PLAYBACK_ACTIVE_WINDOW
                settings = tv_settings.snapshot()
                for action, reason in power.tick(now, datetime.now(timezone.utc), state.mode, playing, settings, eggs.visible):
                    if action == 'departures':
                        print('TV schedule: opening timetable', flush=True)
                        state.switch(Mode.DEPARTURES, now)
                    elif action == 'spectrum':
                        state.switch(Mode.SPECTRUM, now)
                    else:
                        print(f'TV {action}: {reason}', flush=True)
                        try:
                            cec_commands.put_nowait(action)
                        except queue.Full:
                            print('CEC command queue full; command discarded.', flush=True)
                if eggs.tick(state, now, activity, PLAYBACK_ACTIVE_WINDOW):
                    last_key = None
                while True:
                    try:
                        button = remote_events.get_nowait()
                    except queue.Empty:
                        break
                    if button == "0":
                        off = power.toggle_hdmi(now)
                        print(f'HDMI test toggle: {"off" if off else "on"}', flush=True)
                        if off:
                            # Cancel earlier wake requests before testing HDMI-off.
                            while True:
                                try:
                                    cec_commands.get_nowait()
                                except queue.Empty:
                                    break
                            cec_commands.put_nowait('cancel')
                        last_key = None
                        continue
                    power.user_input(now)
                    if button in PLAYBACK_BUTTONS:
                        spotify.command(button)
                        continue
                    if eggs.handle_button(button, state, now, activity, PLAYBACK_ACTIVE_WINDOW):
                        last_key = None
                        continue
                    if button == "okay":
                        state.cycle(now)
                    elif state.mode == Mode.PHOTOS:
                        state.photo_button(button, now)
                    elif state.mode == Mode.ALBUMS:
                        albums.button(button, now)
                    elif state.mode == Mode.DEPARTURES:
                        if button in ("up", "down"):
                            departures.request_refresh()
                        else:
                            departure_screen.button(button, now)
                    else:
                        adjust_visual_delay(button)
                        lyrics.adjust_delay(button, now)
                        if button in ("up", "down"):
                            delay_label_kind = "spectrum"
                            delay_changed_at = now
                        elif button in ("left", "right"):
                            delay_label_kind = "lyrics"
                            delay_changed_at = now
                with lock:
                    delay_text = visual_delay_info(now)
                lyrics_delay_text = lyrics.delay_info(now)
                if delay_label_kind == "lyrics":
                    delay_text = lyrics_delay_text
                if state.mode != visible_mode:
                    visible_mode = state.mode
                    last_key = None
                    if state.mode == Mode.IDLE:
                        # Never reuse an error from a completed selection while
                        # requesting a new QR code. Active sessions can be reused.
                        menu = QR_PENDING_MENU
                        menu_revision += 1
                        library.select()
                    if state.mode == Mode.DEPARTURES:
                        departure_screen.enter(now)
                    print(f"Screen: {state.mode.value}", flush=True)
                while True:
                    try:
                        connection_info = info_updates.get_nowait()
                        menu_revision += 1
                    except queue.Empty:
                        break
                while True:
                    try:
                        kind, value = library.events.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "photos":
                        paths = value
                        photos_revision += 1
                        state.set_photos(len(paths), now)
                    elif kind == "menu":
                        generation, updated_menu = value
                        if generation == library.generation:
                            menu = updated_menu
                            menu_revision += 1
                    elif kind == "selected" and paths and state.mode == Mode.IDLE and not eggs.visible:
                        state.switch(Mode.PHOTOS, now)
                desired_hdmi = power.visible
                if output is None and now >= next_hdmi_attempt:
                    try:
                        with ExitStack() as pending:
                            screen = pending.enter_context(Screen(device=DRM_DEVICE, width=HDMI_SIZE[0], height=HDMI_SIZE[1]))
                            candidate = pending.enter_context(Output(screen))
                            displays.enter_context(pending.pop_all())
                            output = candidate
                    except Exception as exc:
                        if str(exc) != hdmi_error:
                            print(f'HDMI initialization: {exc}; retrying while Spotify stays available.', flush=True)
                            hdmi_error = str(exc)
                        next_hdmi_attempt = now+2
                    else:
                        print(f'HDMI: {output.size}; idle {IDLE_SIZE}; spectrum {SPECTRUM_SIZE}; photos {PHOTOS_SIZE}; departures {DEPARTURES_SIZE}; albums {ALBUMS_SIZE}', flush=True)
                        hdmi_enabled = True
                        if desired_hdmi:
                            hdmi_audio_enabled.set()
                        last_key = None
                if output is not None and desired_hdmi != hdmi_enabled and now >= next_hdmi_attempt:
                    # Stop audio writes before removing HDMI clocks. Resume writes
                    # only after the same DRM owner has successfully restored output.
                    hdmi_audio_enabled.clear()
                    try:
                        output.set_enabled(desired_hdmi)
                    except KmsError as exc:
                        print(f'{exc}; retrying in two seconds.', flush=True)
                        next_hdmi_attempt = now+2
                    else:
                        hdmi_enabled = desired_hdmi
                        if hdmi_enabled:
                            hdmi_audio_enabled.set()
                            state.next_photo_at = now+state.interval
                        last_key = None
                departures.set_active(hdmi_enabled and desired_hdmi and state.mode == Mode.DEPARTURES and not eggs.visible)
                albums.set_active(hdmi_enabled and desired_hdmi and state.mode == Mode.ALBUMS and not eggs.visible)
                if not hdmi_enabled or not desired_hdmi:
                    last_key = None
                    stop.wait(.05)
                    continue
                if eggs.visible:
                    if eggs.frame is not None:
                        output.show(eggs.frame)
                elif state.mode == Mode.IDLE:
                    key = (state.mode, menu_revision, delay_text)
                    if key != last_key:
                        output.show(draw_idle_screen(*IDLE_SIZE, menu=menu,
                            connection_info=connection_info, delay_text=delay_text))
                        last_key = key
                    if paths:
                        photo_frames.get(state.ordered_photos(paths), state.photo_index)
                elif state.mode == Mode.SPECTRUM:
                    canvas = spectrum.render(target, dt, lyrics.line(now),
                                             lyrics.top_text(now, delay_text, delay_changed_at), lyrics.status(now))
                    output.show(canvas)
                elif state.mode == Mode.DEPARTURES:
                    boards, error, updated_at = departures.snapshot()
                    frame = departure_screen.frame(boards, error, monotonic=now, updated_at=updated_at)
                    key = (state.mode, id(frame))
                    if key != last_key:
                        output.show(frame)
                        last_key = key
                elif state.mode == Mode.ALBUMS:
                    frame = album_screen.frame(albums.snapshot(now))
                    key = (state.mode, id(frame))
                    if key != last_key:
                        output.show(frame)
                        last_key = key
                elif not paths:
                    key = (state.mode, "empty")
                    if key != last_key:
                        output.show(instruction_frame("No saved photos", [
                            "Press OK to cycle to the QR screen and choose photos.",
                        ], size=PHOTOS_SIZE, subtitle="SPOTIFY RECEIVER  /  SPECTRUM VISUALIZER /  GOOGLE PHOTOS SLIDE SHOW",
                           footer="OK: next screen"))
                        last_key = key
                else:
                    state.advance_photo(now)
                    ordered_paths = state.ordered_photos(paths)
                    frame = photo_frames.get(ordered_paths, state.photo_index)
                    interval_text = state.interval_info(now)
                    key = (state.mode, photos_revision, state.photo_index, id(frame), interval_text)
                    if frame is not None and key != last_key:
                        canvas = frame.copy()
                        if interval_text:
                            overlay_photo_info(canvas, render_delay_info(interval_text, 22))
                        output.show(canvas)
                        last_key = key
                    elif frame is None and ordered_paths[state.photo_index] in photo_frames.failed:
                        state.step_photo(1)
                        if len(photo_frames.failed.intersection(paths)) == len(paths):
                            paths = ()
                            state.set_photos(0, now)
                # The display never sleeps inside audio, photo download or decode work.
                stop.wait(max(0, (1 / FPS if eggs.visible or state.mode == Mode.SPECTRUM else .05) - (time.monotonic() - now)))
    except KeyboardInterrupt:
        print("\nStopping...", flush=True)
    finally:
        stop.set()
        hdmi_audio_enabled.clear()
        spotify.close()
        tv_settings.close()
        eggs.close()
        lyrics.close()
        departures.close()
        albums.close()
        library.close()
        photo_frames.close()
        for thread in (audio_thread, cec_thread, info_thread):
            if thread.ident is not None:
                thread.join(timeout=1)


def overlay_photo_info(canvas, patch):
    """Place a readable label on a copy, preserving the cached original frame."""
    h, w = canvas.shape[:2]
    x = min(24, max(0, w - 1))
    y = min(24, max(0, h - 1))
    bottom, right = min(h, y + patch.shape[0]), min(w, x + patch.shape[1])
    canvas[y:bottom, x:right] = patch[:bottom - y, :right - x]


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    main()
