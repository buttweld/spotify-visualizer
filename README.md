# Spotify Visualizer

Spotify Connect receiver with a spectrum analyzer, synced lyrics, Google Photos slideshow and AVV departures. Runs on Raspberry Pi Zero 2 W with Raspberry Pi OS Lite, HDMI audio and no desktop.

## Screens and controls

**Idle / QR → Spectrum → Slideshow → Departures**. OK cycles screens. Startup shows Idle; music starting there opens Spectrum. After 120 seconds without playback, Spectrum moves to Photos. Idle also times out after 120 seconds.

Enable HDMI-CEC on the TV for remote control:

| Button | Idle / Spectrum | Slideshow | Departures |
| --- | --- | --- | --- |
| Left / Right | Lyrics delay −50 / +50 ms | Previous / next photo | Previous / next page |
| Up / Down | Spectrum delay ±20 ms | Photo interval ±5 seconds | Refresh now |
| 0 | Toggle Pi HDMI output | Toggle Pi HDMI output | Toggle Pi HDMI output |

Buttons **1–9** play matching local videos in `eggs/`, such as `egg_1_example.mp4`; OK stops a video. Photos resume from the saved selection and shuffle after each full cycle. Spotify remains available in every screen and while HDMI is off.

## Raspberry Pi setup

Install Raspberry Pi OS Lite using Raspberry Pi Imager. Configure Wi-Fi, SSH and a username, then connect with `ssh <username>@pi.local`. Replace `<username>` below with your Pi username.

Install dependencies and the project:

```bash
sudo apt update
sudo apt install -y git curl build-essential python3 python3-venv python3-pip \
    alsa-utils libdrm-dev libopenblas0-pthread fonts-dejavu-core v4l-utils ffmpeg
cd ~
git clone https://github.com/buttweld/spotify-visualizer.git
cd spotify-visualizer
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/build_kms.py
sudo install -m 755 scripts/librespot_event.py /usr/local/bin/spotify-vis-event
```

Install [Raspotify](https://github.com/dtcooper/raspotify) using its official instructions. Synced lyrics require librespot **0.5 or newer**. Edit `/etc/raspotify/conf`, adding or uncommenting:

```ini
LIBRESPOT_NAME="RPiZero"
LIBRESPOT_BITRATE=320
LIBRESPOT_BACKEND="pipe"
LIBRESPOT_DEVICE="/run/spotify-vis/audio.pcm"
LIBRESPOT_FORMAT=S16
LIBRESPOT_ONEVENT="/usr/local/bin/spotify-vis-event"
```

Choose your own `LIBRESPOT_NAME`. The event-hook setting is required for lyrics and playback detection during silent song passages. If you already use another hook, arrange for it to also call this script.

Create the shared audio pipe:

```bash
sudo tee /etc/tmpfiles.d/spotify-vis.conf >/dev/null <<'EOF'
d /run/spotify-vis 0770 root <username> -
p /run/spotify-vis/audio.pcm 0660 root <username> -
EOF
sudo systemd-tmpfiles --create /etc/tmpfiles.d/spotify-vis.conf
```

### Start automatically

Create `/etc/systemd/system/spotify-visualizer.service`:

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

Run `sudo systemctl edit raspotify` and add these sections. Keep any existing override settings:

```ini
[Unit]
Requires=spotify-visualizer.service
After=spotify-visualizer.service

[Service]
ReadWritePaths=/run/spotify-vis
PrivateUsers=yes
```

Enable and restart both services:

```bash
sudo systemctl daemon-reload
sudo systemctl enable spotify-visualizer raspotify
sudo systemctl restart spotify-visualizer
sudo systemctl restart raspotify
systemctl status spotify-visualizer raspotify
journalctl -u spotify-visualizer -u raspotify -b -n 50 --no-pager
```

Connect through Spotify and play a song. Check for HDMI audio, spectrum output and `Lyrics: track metadata accepted` in the log. [Troubleshooting](requirements.md#operations-and-troubleshooting).

## Configuration

Edit `visualizer/config.py` and restart the service. Main defaults:

- Idle, photos and departures: **1920 × 1080**; spectrum: **480 × 270 at 24 FPS**.
- Idle timeout: **120 seconds**; slideshow interval: **30 seconds**.
- Spectrum delay: **300 ms**; lyrics delay: **0 ms**, with remote adjustments saved per song.
- Departures refresh: **60 seconds**, only while displayed.

Fonts, colors, spacing and other settings are listed in the [configuration reference](requirements.md#configuration-reference).

### Stops and TV schedule

From the project directory, create your private settings file:

```bash
mkdir -p user
cp -n examples/stops.json user/stops.json
```

Edit `user/stops.json`, preserving any existing configuration. Each stop has its own departure count and optional filters:

```json
{
  "stops": [
    {"name": "Jakobertor", "entries": 4, "lines": ["33"], "transport": ["bus"]},
    {"name": "Augsburg Hauptbahnhof", "entries": 6, "transport": ["regional_train"]}
  ],
  "tv": {
    "idle_timeout_minutes": 30,
    "timezone": "Europe/Berlin",
    "schedule": [
      {"enabled": true, "on": "07:00", "off": "08:00", "days": ["mon", "tue", "wed", "thu", "fri"]}
    ]
  }
}
```

`entries` counts departure rows. Omit `lines` or `transport` to include all; [transport options and paging](requirements.md#avv-departures). Stop names are resolved in Augsburg. This file is Git-ignored; transfer it separately when updating the Pi.

Keep the TV's CEC control and automatic power options enabled. A schedule wakes the TV into Departures and turns it off at the end; shutdown waits for Spotify playback to finish. Times use 24-hour format, can cross midnight, and run every day if `days` is omitted. **The supplied schedule is disabled until you set `enabled` to `true`.**

Idle, Photos and Departures also shut the TV down after 30 minutes without remote input, except during playback. Set `idle_timeout_minutes` to `0` to disable this timer. Spotify playback wakes the TV; HDMI follows TV standby and input selection. [TV behavior and diagnostics](requirements.md#tv-power-and-scheduling).

TV settings reload within five seconds; stops reload on the next departures refresh. Changes to `visualizer/config.py` require a restart.

## Google Photos setup

Google Photos is optional. Cached photos play without authorization; selecting new photos requires internet access and Google sign-in.

### Create credentials

1. Create or select a project in [Google Cloud Console](https://console.cloud.google.com/).
2. Enable **Google Photos Picker API** (`photospicker.googleapis.com`).
3. Choose **User data** in the credentials wizard: OAuth lets you grant access to your photos. **Application data** uses a service account, which Google Photos does not support.
4. Under **Google Auth Platform → Branding**, enter the app name and contact emails.
5. Under **Audience**, choose **External → Testing**, then **Test users → Add users** and add your Google email address.
6. Under **Data Access**, add `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`.
7. Under **Clients**, create a **Desktop app** client and **Download JSON**.
8. Copy the complete JSON file to the Pi as `~/spotify-visualizer/credentials-google-photos.json`. A client ID ending in `.apps.googleusercontent.com` alone is not the JSON file.

From Windows PowerShell, replacing the filename and username:

```powershell
scp "$HOME\Downloads\YOUR_DOWNLOADED_FILE.json" "<username>@pi.local:~/spotify-visualizer/credentials-google-photos.json"
```

### Authorize and select photos

From your computer, open an SSH connection with port forwarding:

```bash
ssh -L 8080:127.0.0.1:8080 <username>@pi.local
```

`-L` forwards your computer's port 8080 to the Pi's authorization callback. Keep this terminal open. At the Pi prompt, run as your normal service user:

```bash
cd ~/spotify-visualizer
.venv/bin/python demos/google_photos_demo.py --authorize
```

Open the printed link in a browser **on that same computer**. Sign in with your test-user account. For your own unverified app, choose **Advanced → Go to [app name] (unsafe)** if shown, then approve access. Success saves `.google-photos-token.json`; the SSH tunnel is no longer needed.

On the Idle screen, scan the QR code with your phone, select photos using the same Google account and tap **Done**. Empty or cancelled selections keep your saved photos. Testing-mode authorization may expire after seven days; rerun authorization when needed. Cached photos remain available.

Credentials, tokens and photo caches stay local and are Git-ignored. [Retention and deletion](requirements.md#data-retention-and-deletion), [authorization troubleshooting](requirements.md#operations-and-troubleshooting).

## Updating

Run on the Pi:

```bash
cd ~/spotify-visualizer
sudo systemctl stop spotify-visualizer
git pull --ff-only
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/build_kms.py
sudo install -m 755 scripts/librespot_event.py /usr/local/bin/spotify-vis-event
sudo systemctl start spotify-visualizer
sudo systemctl restart raspotify
```

Build the native helper **on the Pi** after native source changes; do not transfer compiled binaries. For configuration-only changes, restart with `sudo systemctl restart spotify-visualizer`.

[requirements.md](requirements.md) contains detailed behavior, diagnostics, demos and verification commands.
