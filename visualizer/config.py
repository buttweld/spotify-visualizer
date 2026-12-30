"""User-editable audio, display, remote, Photos and departures settings."""
import os
from pathlib import Path
import socket
import numpy as np

# ---------------- CONFIGURATION ----------------
FIFO = "/run/spotify-vis/audio.pcm"
AUDIO_DEVICE = "plughw:CARD=vc4hdmi,DEV=0"
DRM_DEVICE = "/dev/dri/card0"
CEC_DEVICE = "/dev/cec0"
EGGS_DIR = Path("eggs")

# Librespot's raw pipe output is normally 44.1 kHz, S16_LE, stereo.
RATE = 44100
CHANNELS = 2
FPS = 24
VISUAL_DELAY = 0.300  # seconds; delay spectrum only, not audio
VISUAL_DELAY_STEP = 0.020  # seconds per Up/Down press
VISUAL_DELAY_MAX = 2.000  # seconds; also determines spectrum history capacity
VISUAL_DELAY_INFO_TIMEOUT = 2.0  # seconds to show delay after an Up/Down press
HOP = round(RATE / FPS)
FFT_SIZE = 8192

ALSA_BUFFER = 60_000  # microseconds
ALSA_PERIOD = 15_000  # microseconds

IDLE_TIMEOUT = 120.0  # seconds without non-silent PCM
IDLE_RMS_THRESHOLD = 0.0002
IDLE_REFRESH = 30.0  # seconds between QR-menu network info refreshes
DEVICE_NAME = os.environ.get("LIBRESPOT_NAME", f"raspotify ({socket.gethostname()})")

BANDS = 51 #38
SEGMENTS = 28 #21

# Logical screen resolutions; a stable HDMI mode prevents audio resets.
IDLE_SIZE = (1920, 1080)
SPECTRUM_SIZE = (480, 270)
LYRIC_FONT_SIZE = 14  # pixels at SPECTRUM_SIZE; restart after changing
SONG_INFO_SECONDS = 5.0  # track-change banner on the upper text row
LYRICS_DELAY_MS = 0  # negative advances lyrics; positive displays them later
LYRICS_DELAY_STEP_MS = 50  # Left decreases / Right increases lyric delay
LYRICS_CACHE = Path(".cache/lyrics")  # retained indefinitely, no size limit
LYRICS_EVENT_SOCKET = Path(os.environ.get("SPOTIFY_VIS_LYRICS_SOCKET", "/run/spotify-vis/lyrics.sock"))
LYRICS_HTTP_TIMEOUT = 5  # seconds per connection/read operation
LYRICS_RETRY_SECONDS = 30  # transient-error retry interval; respect server backoff

# Departure-board text sizes and spacing are native pixels at DEPARTURES_SIZE.
DEPARTURES_SIZE = (1920, 1080)
USER_CONFIG = Path("user/config.json")
SPOTIFY_PRESETS = Path("user/presets.json")
SPOTIFY_TOKEN = Path("user/spotify-token.json")
ALARM_STATE = Path(".cache/spotify-alarm.json")
DEPARTURES_REFRESH = 60  # seconds between completed refresh cycles
DEPARTURES_ENTRIES = 4  # default; override with entries on each stop
DEPARTURES_REQUEST_LIMIT = 100  # candidates fetched before per-stop filtering
DEPARTURES_PAGE_SECONDS = 0  # automatic paging; 0 disables, Left/Right still works
DEPARTURES_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
DEPARTURES_FONT_SIZE = 32  # table headers and contents share this size
DEPARTURES_TITLE_SIZE = 32
DEPARTURES_CLOCK_SIZE = 42
DEPARTURES_FILTER_SIZE = 23
DEPARTURES_COLOR = "#cc772d"  # one color for all text and separators
DEPARTURES_BACKGROUND = "#080808"
DEPARTURES_MARGIN = 80
DEPARTURES_ROW_GAP = 8
DEPARTURES_HEADER_GAP = 16  # padding below the table-header separator
DEPARTURES_STOP_GAP = 8  # padding on each side of the stop separator

PHOTOS_SIZE = (1920, 1080)
ALBUMS_SIZE = (1920, 1080)
ALBUMS_CONFIG = Path("user/albums.json")
ALBUM_INTERVAL = 30  # seconds; override with interval_seconds in albums.json
HDMI_SIZE = (1920, 1080)
PHOTO_INTERVAL = 30  # seconds; remote Up/Down changes this by 5 seconds
PHOTO_INTERVAL_STEP = 5
PHOTO_TOKEN = Path(".google-photos-token.json")
PHOTO_CACHE = Path(".cache")
PLAYBACK_ACTIVE_WINDOW = 0.5  # silence gap that allows a new playback-start event

BAR_FALLOFF = 1.8
PEAK_HOLD = 0.20
PEAK_FALLOFF = 0.65

DB_MIN = -65.0
DB_MAX = 5.0

# BGRA reference palette, bottom to top
BASE_PALETTE = np.array([
    (8, 132, 24, 255),
    (0, 148, 41, 255),
    (8, 156, 49, 255),
    (16, 181, 57, 255),
    (16, 190, 50, 255),
    (16, 206, 41, 255),
    (33, 222, 148, 255),
    (41, 222, 189, 255),
    (33, 181, 214, 255),
    (24, 165, 222, 255),
    (8, 123, 198, 255),
    (0, 115, 214, 255),
    (0, 102, 214, 255),
    (0, 90, 214, 255),
    (16, 41, 206, 255),
    (16, 49, 239, 255),
], dtype=np.uint8)

PALETTE = np.column_stack([
    np.interp(
        np.linspace(0, 1, SEGMENTS),
        np.linspace(0, 1, len(BASE_PALETTE)),
        BASE_PALETTE[:, channel],
    )
    for channel in range(4)
]).astype(np.uint8)

BG = (0, 0, 0, 255)
PEAK_COLOR = (150, 150, 150, 255)


# Only settings are exported to the entry point.
__all__ = [name for name in globals() if name.isupper()]
