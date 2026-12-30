# Spotify Visualizer

Spotify Connect receiver with a spectrum analyzer, synced lyrics, Google Photos slideshows, AVV departures and scheduled Spotify alarms. Runs on Raspberry Pi Zero 2 W with Raspberry Pi OS Lite, HDMI audio and no desktop.

## Screens and controls

**Idle / QR → Spectrum → Slideshow → Departures → Shared albums**. OK cycles screens. Startup shows Idle; music starting there opens Spectrum. After 120 seconds without playback, Spectrum moves to Photos. Idle also times out after 120 seconds.

Enable HDMI-CEC on the TV for remote control:

| Button | Idle / Spectrum | Slideshow | Departures | Shared albums |
| --- | --- | --- | --- | --- |
| Left / Right | Lyrics delay −50 / +50 ms | Previous / next photo | Previous / next page | Previous / next photo |
| Up / Down | Spectrum delay ±20 ms | Photo interval ±5 seconds | Refresh now | Previous / next album |
| 0 | Toggle Pi HDMI output | Toggle Pi HDMI output | Toggle Pi HDMI output | Toggle Pi HDMI output |

Buttons **1–9** play matching local videos in `eggs/`, such as `egg_1_example.mp4`; OK stops a video. Photos resume from the saved selection and shuffle after each full cycle. Spotify remains available in every screen and while HDMI is off.

With [Spotify authorization](#spotify-alarm-and-remote-playback), **Play / Pause / Stop** work on every screen. Stop pauses and returns to the track's start; **Fast-forward / Rewind** play the next / previous song. These controls target the Pi only.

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
LIBRESPOT_SYSTEM_CACHE=/var/lib/raspotify
```

Choose your own `LIBRESPOT_NAME`. The event hook is required for lyrics and playback detection during silence; an existing hook must also call this script. Comment out any active `LIBRESPOT_DISABLE_CREDENTIAL_CACHE` and `LIBRESPOT_DISABLE_DISCOVERY` lines so the receiver can retain its login. These are presence flags: an empty value, `false` or `off` still enables them.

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

Edit `visualizer/config.py` for display sizes, fonts, colors and timing, then restart the service. Defaults: HDMI/Idle/photos/departures/albums **1920 × 1080**, spectrum **480 × 270 at 24 FPS**, Idle timeout **120 seconds**, photo interval **30 seconds**, departures refresh **60 seconds** while displayed. [Full configuration reference](requirements.md#configuration-reference).

Create private settings from the examples, preserving any older stops file:

```bash
mkdir -p user
if [ -f user/stops.json ] && [ ! -e user/config.json ]; then
    mv user/stops.json user/config.json
fi
cp -n examples/config.json user/config.json
cp -n examples/presets.json user/presets.json
cp -n examples/albums.json user/albums.json
```

Edit `user/config.json` using the [configuration example](examples/config.json). Each stop has `name`, `entries` and optional `lines`/`transport` filters. Stop names are resolved in Augsburg. Omit filters to include all; [transport options and paging](requirements.md#avv-departures).

Each `tv.schedule` entry specifies an enabled wake/off window, for example:

```json
{"enabled": true, "on": "07:00", "off": "08:00", "days": ["mon", "tue", "wed", "thu", "fri"]}
```

Keep the TV's CEC and automatic power options enabled. A schedule wakes into Departures and turns off at its end; ordinary Spotify playback delays shutdown, while alarm playback is paused. Times use `tv.timezone`, can cross midnight, and run daily if `days` is omitted. **Example schedules are disabled until enabled.**

`tv.idle_timeout_minutes` defaults to **30**: Idle, Photos, Departures and Shared albums shut down after that long without remote input, except during playback. Set `0` to disable. Spotify starts wake the TV; HDMI follows standby/input selection. [TV behavior](requirements.md#tv-power-and-scheduling).

TV/alarm settings reload within five seconds; stops reload with the next refresh. Edited schedules create a new alarm plan; restarting does not replay a completed window. Private `user/` files are Git-ignored and must be transferred separately.

## Spotify alarm and remote playback

Requires **Spotify Premium**, internet and a receiver that stays logged in:

1. In the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard/create), create an app, choose **Web API** if asked, and register **`http://127.0.0.1:8888/callback`**. Use the IP, not `localhost`.
2. Copy the **Client ID** to `spotify.client_id` in `user/config.json`. PKCE needs no client secret. Under **User Management**, allow the account you will use on the Pi.
3. With the Raspotify cache settings above applied, restart Raspotify, select the Pi in Spotify, play once and pause. Test another Raspotify restart without reconnecting from your phone; [receiver login troubleshooting](requirements.md#spotify-alarms-and-playback-controls).

From your computer, open the SSH tunnel:

```bash
ssh -L 8888:127.0.0.1:8888 <username>@pi.local
```

At the Pi prompt:

```bash
cd ~/spotify-visualizer
.venv/bin/python scripts/spotify_authorize.py
```

Open the printed link **on that computer**, approve playback access and keep the tunnel open until completion. Authorization is saved privately in `user/spotify-token.json` and refreshed automatically; the tunnel is only needed during authorization.

Edit `user/presets.json` using the [preset examples](examples/presets.json), replacing placeholder IDs. Use an album, playlist, artist, track URI, or `"uri": null` to resume. On the tested Raspotify build, bare-track starts fail; use an **album URI + zero-based `offset` + `"repeat": "track"`** for a single-song alarm. `shuffle`, `repeat` (`off`/`track`/`context`) and `volume_percent` accept `null` to preserve current settings. Rejected shuffle/repeat settings are logged while playback continues.

Set `alarm.enabled` to `true`, select `alarm.preset` by its exact name, and enable a TV schedule. Playback ends at the earlier of schedule end or `max_playback_minutes`; the alarm limit overrides the preset, `null` inherits it and `0` disables the early limit. If playback stops early, the TV still follows its schedule/inactivity timer.

`spotify.device_name` selects the exact receiver name, defaulting to the Idle screen's Connect name. `spotify.device_id` pins an ID and takes priority. Playback remote buttons also work with alarms disabled. [Settings and debug logs](requirements.md#spotify-alarms-and-playback-controls).

## Shared Google Photos albums

Edit Git-ignored `user/albums.json` with your album share links:

```json
{
  "interval_seconds": 30,
  "albums": [
    {"url": "https://photos.app.goo.gl/YOUR_LINK"},
    {"url": "https://photos.app.goo.gl/ANOTHER_LINK", "title": "Holidays"}
  ]
}
```

Titles are detected automatically; an optional `title` overrides them. OK cycles to **Shared albums**; Up/Down chooses an album, Left/Right changes photos. Each album reshuffles after every full cycle, and its name appears briefly when selected. Settings reload within five seconds while this screen is visible.

No Google authorization is needed for this screen. Links must work in a private browser window without signing in. Like [photoframe](https://github.com/Framkenstein/photoframe), this reads public share pages rather than an official API, so Google page changes can break it. Images load over the internet, with only the current and next frames kept in memory; loading pauses when the screen is hidden. Keep album links private and transfer `user/albums.json` separately to the Pi. The existing QR-selected, cached slideshow works independently.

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

On the Idle screen, scan the QR code with your phone, select photos using the same Google account and tap **Done**. New photos are added to your saved collection; empty or cancelled selections keep it unchanged. Testing-mode authorization may expire after seven days; rerun authorization when needed. Cached photos remain available.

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
