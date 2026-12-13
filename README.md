# Spotify Visualizer

A Spotify Connect receiver with a spectrum analyzer, synced lyrics, Google Photos slideshow, and AVV departure timetable for Raspberry Pi Zero 2 W running Raspberry Pi OS Lite. HDMI audio and hardware-scaled graphics work without a desktop.

Development requirements and implementation notes are in [requirements.md](requirements.md).

## Raspberry Pi Setup

Install Raspberry Pi OS Lite using Raspberry Pi Imager:

- Configure a username, Wi-Fi, and SSH.
- Connect an HDMI display with audio support.
- Connect using `ssh <username>@pi.local`.

Install dependencies:

```bash
sudo apt update
sudo apt install -y git curl build-essential python3 python3-venv python3-pip \
    alsa-utils libdrm-dev libopenblas0-pthread fonts-dejavu-core v4l-utils
```

Clone the project:

```bash
cd ~
git clone https://github.com/buttweld/spotify-visualizer.git
cd spotify-visualizer
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/build_kms.py
```

Install [Raspotify](https://github.com/dtcooper/raspotify) following its official installation instructions. Set the following in `/etc/raspotify/conf` (choose a Spotify Connect device name):

```ini
LIBRESPOT_NAME="RPiZero"
LIBRESPOT_BITRATE=320
LIBRESPOT_BACKEND="pipe"
LIBRESPOT_DEVICE="/run/spotify-vis/audio.pcm"
LIBRESPOT_FORMAT=S16
```

Create the audio pipe (replace `<username>` with the Raspberry Pi user):

```bash
sudo tee /etc/tmpfiles.d/spotify-vis.conf >/dev/null <<'EOF'
d /run/spotify-vis 0770 root <username> -
p /run/spotify-vis/audio.pcm 0660 root <username> -
EOF
sudo systemd-tmpfiles --create /etc/tmpfiles.d/spotify-vis.conf
```

Allow Raspotify to access the pipe:

```bash
sudo systemctl edit raspotify
```

Add:

```ini
[Service]
ReadWritePaths=/run/spotify-vis
PrivateUsers=yes
```

Test the visualizer in one terminal:

```bash
cd ~/spotify-visualizer
sudo .venv/bin/python spotify_visualizer.py
```

In another terminal, restart Raspotify and play music using Spotify Connect:

```bash
sudo systemctl restart raspotify
```

## Automatic Startup on Boot

Create `/etc/systemd/system/spotify-visualizer.service` (replace `<username>`):

```ini
[Unit]
Description=Spotify HDMI Spectrum Visualizer
Wants=sound.target
After=systemd-tmpfiles-setup.service sound.target

[Service]
Type=simple
User=<username>
Group=<username>
SupplementaryGroups=audio video render
AmbientCapabilities=CAP_NET_ADMIN
WorkingDirectory=/home/<username>/spotify-visualizer
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-/etc/raspotify/conf
ExecStartPre=/usr/bin/test -p /run/spotify-vis/audio.pcm
ExecStart=/home/<username>/spotify-visualizer/.venv/bin/python /home/<username>/spotify-visualizer/spotify_visualizer.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Add startup ordering to the same Raspotify override (keep its `[Service]` settings):

```ini
[Unit]
Requires=spotify-visualizer.service
After=spotify-visualizer.service
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now spotify-visualizer.service
sudo systemctl enable --now raspotify.service
```

Check status and logs:

```bash
systemctl status spotify-visualizer raspotify
journalctl -u spotify-visualizer -b -n 50 --no-pager
journalctl -u raspotify -b -n 50 --no-pager
```

## Screens and controls

The four screens are **Idle / QR → Spectrum → Slideshow → Departures**. Startup shows Idle. Music starting in Idle opens Spectrum; after 120 seconds of inactivity, the slideshow starts. Idle also moves to the slideshow after 120 seconds. Audio continues in every screen.

Enable HDMI-CEC on your TV to use its remote:

| Button | Idle / Spectrum | Slideshow | Departures |
| --- | --- | --- | --- |
| OK | Next screen | Next screen | Next screen |
| Left / Right | Lyrics delay −50 / +50 ms | Previous / next photo | Previous / next page |
| Up / Down | Spectrum delay ±20 ms | Photo interval ±5 seconds | Refresh now |

Photos play once each in a shuffled order, then reshuffle for the next cycle. Left/Right follows that order. The slideshow defaults to 30 seconds, with a minimum of 5 seconds. Delay and interval labels appear for two seconds after adjustment.

## Configuration

Edit `visualizer/config.py`, then restart the service. Defaults:

- Idle, photos and departures: **1920 × 1080**.
- Spectrum and lyrics: **480 × 270**, hardware-scaled to the fixed **1920 × 1080** HDMI output.
- Spectrum: **24 FPS**, 51 bands, 28 segments, **300 ms** visual delay.
- Lyrics: **Ubuntu Regular, 14 px**, without antialiasing; up to two rows above the spectrum.
- Lyrics delay: **0 ms** for songs without a saved setting; remote adjustments use **50 ms** steps.
- Song info and missing-lyrics message: **5 seconds** (`SONG_INFO_SECONDS`).
- Idle timeout: **120 seconds**. Slideshow interval: **30 seconds**.

Negative lyric delay shows words earlier; positive delay shows them later. Adjustments are saved per song and restored automatically, including after restarts. Spectrum delay affects only the bars.

Build the native helper on the Pi after changes to `native/kms_plane.c`:

```bash
.venv/bin/python scripts/build_kms.py
```

## AVV departures setup

No API key is needed. From the project folder, create your private stop configuration:

```bash
mkdir -p user
cp -n examples/stops.json user/stops.json
```

Edit `user/stops.json`. The example includes Senkelbach, Rathausplatz, Jakobertor (line 33) and Augsburg Hauptbahnhof (regional trains only). Each stop has its own `entries` count:

```json
{
  "stops": [
    {"name": "Jakobertor", "entries": 3, "transport": ["bus"]},
    {"name": "Mozarthaus", "entries": 5, "lines": ["2"], "transport": ["tram"]},
    {"name": "Augsburg Hauptbahnhof", "entries": 6, "transport": ["regional_train"]}
  ]
}
```

`entries` is the number of departure rows, not the number of distinct routes. Omit `lines` or `transport` (or use `[]`) to include all. Transport options: `tram`, `bus`, `regional_train`, `suburban_train`, `metro`, `train`, `ferry`, `cable_car`. Stop names are resolved in Augsburg. The file is Git-ignored and reread on each refresh.

In `visualizer/config.py`, `DEPARTURES_REFRESH` is currently **60 seconds**. The `DEPARTURES_*` settings control resolution, text sizes, font, color, spacing and default entry count. Larger boards use additional pages. Left/Right changes pages; Up/Down refreshes departures; OK changes screens. Automatic paging is currently disabled (`DEPARTURES_PAGE_SECONDS = 0`); set a positive duration to enable it. AVV polling pauses while this screen is hidden and refreshes immediately on return. Cached times remain marked offline after a failed request.

The public AVV endpoint is not a guaranteed API. [Implementation notes](requirements.md#avv-departures) describe filtering and refresh behavior.

## Synced lyrics setup

Lyrics come from [LRCLIB](https://lrclib.net/). No API key or Spotify Web API credentials are needed. Raspotify must use librespot **0.5 or newer**.

### Install the event hook

On the Pi, install the hook where the Raspotify service can execute it:

```bash
cd ~/spotify-visualizer
sudo install -m 755 scripts/librespot_event.py /usr/local/bin/spotify-vis-event
```

Edit `/etc/raspotify/conf`:

```bash
sudo nano /etc/raspotify/conf
```

Add or uncomment this setting, then save the file:

```ini
LIBRESPOT_ONEVENT="/usr/local/bin/spotify-vis-event"
```

Installing the script alone does not enable lyrics: this setting tells Raspotify to run it. If you already use another event hook, arrange for it to also call this script.

The hook and visualizer share `/run/spotify-vis`. Keep the directory ownership and Raspotify override from **Raspberry Pi Setup** above, including `ReadWritePaths=/run/spotify-vis` and `PrivateUsers=yes`.

### Restart and verify

Restart the visualizer first, then Raspotify:

```bash
sudo systemctl restart spotify-visualizer.service
sudo systemctl restart raspotify.service
```

Reconnect through Spotify Connect and play a song. Check the lyrics logs:

```bash
sudo journalctl -u spotify-visualizer -u raspotify -b --since '5 minutes ago' --no-pager | grep -i lyric
```

Look for `Lyrics: listening for librespot hooks`, followed by track metadata and a lyrics lookup or cache hit. If no track events arrive, verify the installed script and active setting:

```bash
ls -l /usr/local/bin/spotify-vis-event /run/spotify-vis/lyrics.sock
sudo grep -nE '^[[:space:]]*LIBRESPOT_ONEVENT=' /etc/raspotify/conf
```

After restarting only the visualizer, change tracks or restart Raspotify to refresh the song information. Reinstall the hook whenever `scripts/librespot_event.py` changes.

### Display and cache

The upper row briefly shows **Title - Artist - Album**. Delay adjustments temporarily share that row. If timed lyrics are unavailable, the lower row briefly shows `(no synced lyrics available)`.

Lyrics are kept indefinitely in `.cache/lyrics/` and work offline once cached. Song delays are saved separately in `.cache/lyrics/delays/`. To reset lyrics while keeping song delays, stop the service and delete only `.cache/lyrics/*.json`. Deleting the entire directory removes both.

See [requirements.md](requirements.md#synced-lyrics) for implementation details and advanced settings.

## Google Photos setup

Google Photos is optional. Existing photos resume automatically; selecting new photos requires authorization and internet access.

### Create credentials

1. Create or select a project in [Google Cloud Console](https://console.cloud.google.com/).
2. Enable **Google Photos Picker API** (`photospicker.googleapis.com`).
3. Choose **User data** in the credentials wizard. This allows a person to grant photo access through OAuth. **Application data** uses a service account, which Google Photos does not support.
4. Configure **Google Auth Platform → Branding** with the app name and contact emails.
5. Under **Audience**, choose **External**, keep status **Testing**, then **Test users → Add users**. Add the Google email address you will use for Photos and save.
6. Under **Data Access**, add `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`.
7. Under **Clients**, create a **Desktop app** client and **Download JSON**.
8. Copy the complete downloaded file to the Pi as `~/spotify-visualizer/credentials-google-photos.json`. A client ID ending in `.apps.googleusercontent.com` alone is not the JSON file.

For example, from Windows PowerShell, using your actual download filename and Pi username:

```powershell
scp "$HOME\Downloads\YOUR_DOWNLOADED_FILE.json" buttweld@pi.local:~/spotify-visualizer/credentials-google-photos.json
```

### Authorize once

From your computer, connect with SSH port forwarding:

```bash
ssh -L 8080:127.0.0.1:8080 buttweld@pi.local
```

`-L` forwards your computer's port 8080 to the Pi's callback listener. Keep this SSH session open. At the Pi prompt, run:

```bash
cd ~/spotify-visualizer
.venv/bin/python demos/google_photos_demo.py --authorize
```

Open the printed link in the browser **on that same computer**, not your phone. Sign in with the test-user account. For your own unverified app, choose **Advanced → Go to [app name] (unsafe)** if shown, then approve access. If authorization times out, rerun the command.

Success saves `.google-photos-token.json`. The tunnel is no longer needed. Run authorization as the visualizer service user; see [ownership troubleshooting](requirements.md#operations-and-troubleshooting) if an earlier demo ran under `sudo`.

### Select photos

On the Idle screen, scan the QR code with your phone, use the same Google account, select photos, and tap **Done**. Photos download and the slideshow starts. Videos are skipped. An empty, cancelled, or expired selection keeps the previous photos.

Photos remain locally until deleted. To clear all downloaded selections, stop the app and run:

```bash
sudo systemctl stop spotify-visualizer
rm -rf -- .cache/google-photos-*
sudo systemctl start spotify-visualizer
```

Credentials, tokens and `.cache/` are Git-ignored. If copying files between machines, exclude them from the transfer. See [retention and deletion notes](requirements.md#data-retention-and-deletion) for storage details and Google policy references.

## Updating and troubleshooting

To update a Git checkout, run on the Pi:

```bash
cd ~/spotify-visualizer
sudo systemctl stop spotify-visualizer
git pull --ff-only
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/build_kms.py
sudo install -m 755 scripts/librespot_event.py /usr/local/bin/spotify-vis-event
sudo systemctl start spotify-visualizer
```

The native helper must be built on the Pi; do not copy compiled binaries from another machine. Configuration-only changes do not need rebuilding.

Check `journalctl -u spotify-visualizer -f` for errors and spectrum FPS. If audio is missing, check `aplay -l` and `AUDIO_DEVICE`. Enable TV HDMI-CEC for remote control. Additional configuration, demos, and tests are documented in [requirements.md](requirements.md).
