# Project requirements and maintenance notes

This file records the intended behavior and implementation details for future changes. Read it before changing audio, display transitions, KMS rendering, Spotify alarms or Google Photos storage. [README.md](README.md) covers installation, normal use and API setup; `requirements.txt` lists Python dependencies.

## README maintenance

- Preserve the README's simple, practical style. Keep feature descriptions, controls, configuration summaries and other informative sections short and easy to scan.
- Keep installation, setup and update instructions explicit and detailed enough to follow on a fresh Pi. Include prerequisites, exact commands, file paths, settings to add or uncomment, service permissions, restart order and a short verification step where needed. Do not shorten away steps required to enable a feature, such as setting `LIBRESPOT_ONEVENT` after installing its hook.
- Keep implementation details, event flows, edge cases, extended diagnostics and advanced configuration in this file. Link to the relevant section instead of repeating those details in the README. Avoid growing the README with the history of individual fixes.
- Document an update path that works from a fresh Git clone. `scripts/sync_to_rpi.sh` is an optional, Git-ignored local helper, not a distributed project script or prerequisite. Do not assume it exists or promise its behavior in public setup instructions. When describing source transfers, explicitly exclude credentials, tokens, caches and compiled binaries.
- Treat `visualizer/config.py` as the source of truth for current defaults. When defaults change, update the README's configuration summary, control increments and examples, plus the configuration reference here. Check rendering resolution separately from physical HDMI resolution, and keep idle timeout separate from slideshow interval.
- Current documented defaults are **480 × 270** for spectrum/lyrics, **1920 × 1080** for HDMI/Idle/photos, **0 ms** fallback lyrics delay, **50 ms** lyric-delay adjustments, **120 seconds** idle timeout and **30 seconds** slideshow interval. These values must follow future config changes rather than becoming a second source of truth.
- For documentation-only changes, check consistency with configuration and Markdown formatting; do not add or run application tests solely for wording changes.

## Accepted baseline

- Raspberry Pi Zero 2 W, Raspberry Pi OS Lite, HDMI audio and display, no desktop.
- Hardware KMS scaling is the supported display path.
- `SPECTRUM_SIZE = (480, 270)` achieves 24 FPS at about 12.4 MB/s on the user's Pi/TV.
- Occasional ALSA underruns are acceptable to the user. Do not change audio buffering, scheduling, or FFT architecture to address them unless requested.

## Screens and input

The TV's IR remote reaches the Pi through **HDMI-CEC**. Enable CEC on the TV and select the Pi's HDMI input. No separate IR receiver is required. The app registers as `SpotifyVis` through `cec-ctl`.

| Event | Display behavior |
| --- | --- |
| Startup | Idle QR screen, with a full 120-second timeout. |
| Playback starts while Idle is visible | Switch to Spectrum. |
| Spectrum has no non-silent PCM for `IDLE_TIMEOUT` | Switch to Google Photos. |
| Idle stays visible for `IDLE_TIMEOUT` | Switch to Google Photos, including when Idle was selected manually during playback. |
| Remote OK / Select | Cycle **Idle / QR → Spectrum → Slideshow → Departures → Shared albums → Idle / QR**. |
| Playback starts while Google Photos is visible | Keep Google Photos visible; audio plays normally. |

Playback detection uses PCM activity and librespot hooks, without Web API polling. Spotify Web API is used separately for alarms and remote playback commands. A silence gap of `PLAYBACK_ACTIVE_WINDOW` (default 0.5 seconds) permits a new playback-start event. Selecting Idle during an ongoing stream leaves it visible until its timeout or a new playback start. Selecting Spectrum while already silent gives it a fresh timeout.

| Button | Idle / Spectrum | Google Photos |
| --- | --- | --- |
| OK / Select | Next screen | Next screen |
| Left | Decrease lyrics delay by 50 ms (earlier) | Previous photo, wrapping to the end |
| Right | Increase lyrics delay by 50 ms (later) | Next photo, wrapping to the start |
| Up | Increase spectrum delay by 20 ms | Increase photo interval by 5 seconds |
| Down | Decrease spectrum delay by 20 ms | Decrease photo interval by 5 seconds, minimum 5 seconds |

Spectrum delay ranges from 0–2000 ms and affects only the animation. `spectrum delay: +300 ms` appears for two seconds after adjustment. Left/Right adjusts signed lyrics delay in 50 ms steps with no artificial zero limit; `lyrics delay: +0 ms` appears for two seconds after adjustment. Both delay labels use bundled Ubuntu Regular without antialiasing and share the upper lyric row (or the same top label position on Idle). The most recent adjustment overrides the other label; an older label does not reappear when it expires. Delay labels never reserve additional spectrum space. The slideshow defaults to **30 seconds**. Changing the interval shows `Interval: 30 s` at the top left for **two seconds**; each adjustment restarts the label timer. The label is hidden during ordinary playback and startup. Photo navigation and interval adjustments restart the photo timer. Held-button repeats are ignored. Spectrum delay and photo interval reset to configured defaults on restart; lyrics delay is saved per song.

Audio ingestion, ALSA output, and FFT work stay in their own thread. Google requests, cache validation, and photo decoding run in background workers. Switching screens keeps the same DRM display open and does not restart the audio player. Explicit TV power/input changes may stop HDMI clocks; see TV power and scheduling.

## TV power and scheduling

- Use `visualizer/tv.py` for immutable settings, a background local-settings loader, local-time schedule windows and the pure TV power policy. `tv` lives alongside `stops` in private `user/config.json`. Default `idle_timeout_minutes` is 30 (0 disables), timezone Europe/Berlin, no enabled schedules. Each schedule has `enabled`, `on`/`off` HH:MM and optional `days` (`mon`–`sun`, default all). Validate malformed values; retain last good settings and log errors without disrupting playback. Reload every five seconds independently of AVV API polling. On startup and settings changes, log the absolute file path, configured-zone local time, inactivity duration and active/next enabled schedule; explicitly log no enabled schedules or a missing file. Do not repeat this summary on unchanged reloads. Starting after a window has ended waits for the next matching day; no expired-window catch-up. Log when a schedule opens the timetable even if the TV is already on. Do not overwrite existing stops or enable sample times automatically.
- Schedules use wall-clock time in their configured IANA timezone; durations use monotonic time. Handle weekday selection, midnight-crossing windows (weekday refers to the start day), timezone/DST changes and overlapping windows. Starting/restarting within an enabled window catches up immediately. Wake once per continuous window, select Departures, send TV power-on/source-selection commands. Without an alarm, do not change the screen or interrupt current Spotify playback when a window starts during music. With an alarm enabled, select Departures even during music and start its configured preset. Scheduled off waits until Spotify finishes, then shuts down only if the Pi is still selected; it must not power off another input. User standby during a window is respected until the next window or new playback start. The inactivity timer can end a scheduled window early.
- In Idle, Photos, Departures and Shared albums, turn off the TV and HDMI after the configured no-input duration. Remote presses reset the timer; passive status/routing reports, automatic screen transitions and photo advances do not. Spotify playback and eggs continually reset/suppress inactivity. Spectrum itself is excluded; existing silence-based transition to Photos still works. Existing manual input/CEC power commands are user intent, not a reason to keep waking a TV during an ongoing stream after the user turned it off.
- Track TV power and Pi input selection separately. Start/restart with HDMI enabled while TV/input state is unknown, without sending a TV wake command. Keep it enabled through an On report that does not identify the selected input; confirmed standby, disconnection or another input ends this startup assumption. Probe TV power without claiming the source. Track selection passively from routing/active-source announcements; do not send Request Active Source, including at startup. The TCL capture confirms HDMI routing changes and TV Active Source at 0.0.0.0 for built-in home/apps; POLL does not identify a source change. Remember the last explicit source through standby/disconnection. A transition back to TV On restores HDMI only if that source was the Pi, without sending a TV wake/source claim. Also decode the TCL TV-to-Pi Power On Function (User Control Pressed 0x6d) for prompt restoration under the same remembered-source rule; do not treat it as a numeric egg or infer Pi selection when the last source was another HDMI input/home/apps. Repeated On reports must preserve the numeric-0 manual-off override. Physical-address changes and raw CEC messages come from the existing `hdmi_cec.py` PTY worker with `--show-raw`. Decode TV power reports/standby, routing changes/information, active-source and TV Set Stream Path. Ignore transmitted frames and non-TV power reports; do not mistake another device's standby command for TV standby. Preserve the last known physical address for explicit wake after hotplug, while marking the current selection unknown/off when disconnected. Ignore ambiguous routing ancestors. The TV can be on another input while the Pi keeps receiving Spotify.
- Numeric **0** takes priority over eggs and toggles only the Pi HDMI stream, leaving the TV powered so it can forward another 0 press. Remember the manual-off override across passive CEC status/source reports. A new Spotify start, schedule wake or explicit TV reselection restores output. Cancel pending wake/source claims on manual HDMI-off. Both the schedule off and inactivity timer still apply while the TV remains on the Pi input. No video is assigned to 0; videos use 1–9.
- Only a new Spotify playback start or enabled schedule sends Image View On. Send it first, allow TV boot/HPD/address recovery, poll power during boot, then announce Active Source after TV reports on. Wake intent lasts at most 60 seconds; claiming retries for at most 55 seconds. TV Routing Change, Routing Information or Set Stream Path selecting another input, or explicit standby, cancels the claim. Passive TV power queries normally run every 30 seconds, with a two-second interval during pending wake. Do not query power again immediately just because an On report arrived; after claiming the source wait the normal interval. Source tracking is event-driven and needs no periodic source queries or timeout suppression. Commands run in the CEC worker with a bounded three-second subprocess timeout; parse replies on the command handle as well as monitor frames. Successful cec-ctl output may omit `Tx, OK`; use exit status and explicit Tx/Rx/ioctl failure diagnostics rather than requiring that success string. Keep CEC registration alive while HDMI video is stopped. Queue actions from the main loop, never run CLI/network commands in the audio loop.
- Read hook-based `LyricsController.is_playing(now)` as well as PCM activity for wake/inactivity decisions, so silent song passages don't look paused. Use the existing librespot hook setup; do not add another Spotify API or alter lyric timing. When the Pi input is visible, preserve existing playback-triggered screen behavior. A playback start while HDMI is hidden wakes/selects the TV and opens Spectrum. The audio/FIFO/FFT worker starts before HDMI initialization and remains active while HDMI is off or initialization fails. Keep the FIFO drained at sample rate and discard inaudible PCM rather than accumulating stale audio; keep ALSA settings unchanged. Make writes interruptible through a nonblocking pipe and an HDMI-enabled event so an off/disconnected HDMI sink cannot block activity detection. Retry the existing audio sink on errors as before.
- Stop the actual HDMI stream using atomic CRTC `ACTIVE=0`, resume with `ACTIVE=1`, both through the existing DRM owner's fd (`kms_set_enabled`). Only these explicit power transitions allow modesets; ordinary frame commits remain plane-only at the same mode/resolutions and performance. Retain mode, connector and framebuffer resources through sleep; don't use legacy `vcgencmd`, another DRM owner or a black frame as power-off. Disable audio writes before HDMI power-off, enable only after successful power-on. Preserve one live owner across successful display switches/power cycles; retry initial DRM setup every two seconds without stopping Spotify if TV initialization fails. On startup initialize the existing HDMI pipeline on if possible, without issuing TV wake commands, then apply confirmed CEC power/input state.
- Skip rendering, photo advancement/decoding and AVV API polling while HDMI is hidden, including when an egg covers Departures. Preserve cached photos, current screen and lyrics state; reset the photo deadline on HDMI resume and show current song position. Keep listening for CEC while asleep. Expose diagnostics for TV/source changes, wake/standby reasons and HDMI stream transitions. A Pi/TV validation is required for actual sink handshake, audio recovery and overnight behavior; software tests cannot prove a particular TV reports all input changes or suppresses its own maintenance wakes.
- Verify parsing of raw/decoded cec-ctl traffic and adapter state changes, transmit/reply handling, no unsolicited wake/claim, source selection, manual standby during a stream, silent playback, schedule boundaries/weekdays/midnight/DST, overlap, disabled/invalid settings, inactivity reset/exemption, lost-display initialization recovery, nonblocking audio during HDMI-off and one worker/DRM lifecycle. Native tests verify ACTIVE-only power transactions, retained framebuffer/mode resources, failed power changes, suspended uploads and resumed uploads.

References: [KMS CRTC ACTIVE and resource retention](https://www.kernel.org/doc/html/latest/gpu/drm-kms.html#standard-crtc-properties), [cec-ctl transport options](https://github.com/gjasny/v4l-utils/blob/master/utils/cec-ctl/cec-ctl.1.in).

## AVV departures

- Fourth independent mode: Idle / QR → Spectrum → Photos → Departures. Only Idle reacts to playback start; Departures stays selected until OK. Preserve the existing Idle/Spectrum timeouts, one DRM owner and single ALSA/audio worker. Departures has no automatic inactivity timeout. Numeric eggs work over this screen too. Left/Right pages the board; Up/Down requests a background refresh; neither direction adjusts lyrics/spectrum delays here. Manual requests wake the single refresh worker, coalesce during ongoing work, and do not run concurrent requests or block rendering/audio. Restart the automatic refresh interval after completion.
- Use the public AVV EFA JSON endpoints from `demos/avv_departures.py`; the demo now shares `visualizer/departures/api.py`. No API key, account or new dependency. Live AVV responses use `servingLine.motType` (tram 4, bus 5, regional rail 13, ICE 16); also accept the legacy `mot` field. Classify RE/RB/IRE/MEX labels/products as regional trains, never treat every train as regional. Respect estimated departure times where present, otherwise planned; exclude expired and cancelled entries. Regional-only filtering excludes ICE/IC and other transport modes.
- Keep JSON settings in Git-ignored `user/config.json`; distribute `examples/config.json`. Format each stop object and each schedule object on a single line, with scalar lists inline; preserve existing user values when adding settings. A top-level `stops` list contains plain name strings or objects with `name`, `entries` (1–100), optional `lines` and optional `transport` lists. `entries` counts rows after filtering and sorting, not unique line numbers. Missing filters/empty lists allow all. Line filters match the complete line label, ignoring case and whitespace. `train` includes regional and suburban rail; `regional_train` is narrower. Match Augsburg stop names via stop lookup, cache resolved IDs in memory, and remove cached IDs when names leave the configuration. Preserve user order and per-stop counts. Do not copy example settings over an existing user file.
- Read configuration and query stops sequentially in a background worker; a failed stop must not prevent refreshing the others. Publish thread-safe snapshots, retain old times on transient errors and mark them offline. Invalid config preserves the previous board with a visible configuration error. Missing/empty configuration displays setup guidance. HTTP uses bounded timeouts; shutdown stops polling and waits at most one second for the daemon worker. There is no persistent departures cache or token.
- Keep the departures worker inactive at startup. Poll only while Departures is visible, including pausing during an egg overlay. Wake and refresh immediately on returning, preserving in-memory rows and the last-updated label while waiting. Ignore manual refresh requests while hidden. An already-running HTTP request may finish; check visibility before each subsequent lookup/departure request so the remainder of a hidden cycle stops. Use the same single worker across screen changes.
- `DEPARTURES_REFRESH` is currently 60 seconds after completing a refresh cycle while visible. Fetch `DEPARTURES_REQUEST_LIMIT` candidates (default 100, at least the requested entry count, maximum configured limit 1000), then filter and sort before taking each stop's `entries`. Very restrictive filters may need a higher candidate limit. Reread JSON each cycle without restarting; changes to Python configuration require restart.
- Render a terminal board: one configurable dark orange (`#cc772d`) on black, DejaVu Sans Mono, no bold or color emphasis. Show AVV / DEPARTURES, HH:MM clock, stop names, filters and **Line / Destination / Departs / In** columns. Headers and contents share a configurable 32 px default. Show `Last Updated: HH:MM:SS` at bottom left in the page indicator font. Use Europe/Berlin time from the last completed refresh cycle with at least one successful stop request, including successful empty responses; keep it unchanged after failures or invalid configuration, and show `--:--:--` before first success. Include this value in the render cache key. Keep configuration errors between the timestamp and page indicator (or in the empty board area). No refresh interval, timezone label or tagline. Use Europe/Berlin internally. Layout by requested counts, split overflowing stops/rows onto additional pages, ellipsize long names/destinations and indicate continuation/page number. Automatic paging is currently disabled (`DEPARTURES_PAGE_SECONDS = 0`); positive values enable timed paging. Left/Right always works. Cache raster frames until visible rows/countdowns, clock minute, page or status change, and upload only changed frames; no periodic high-resolution repaint loop.
- Default source resolution is 1920 × 1080. Preflight all four configured source sizes on the same KMS overlay; native/ctypes pool capacity is four distinct sizes. Rebuild the native helper after this change. Keep existing accepted spectrum performance and audio settings.
- Departures live under `visualizer/departures/{api,settings,controller,render}.py`. Test settings validation/per-stop counts, live field parsing, regional versus ICE filtering, exact line filtering, lookup/refresh errors and stale retention, configuration reload, nonblocking snapshots/shutdown, four-stop layout, pagination/continuation, frame caching, and screen/egg lifecycle. Verify actual HDMI behavior on the Pi separately.

## Eggs

- Press a TV remote numeric button **1–9 once** to play the matching local video in `eggs/`. Match `egg_<number>_<description>.<extension>` (for example `egg_1_everyday_im_shuffling.mp4`); choose the first filename in sorted order if multiple files match. Numeric buttons trigger immediately on initial press, just like the other buttons. Held-button repeats are ignored; a release or repeat timeout permits another press.
- Keep decoder and temporary-screen coordination in `visualizer/eggs.py`, and shared PCM transport in `visualizer/audio.py`. The entry point only wires these into its existing audio, input and rendering loops; keep FFT processing and ALSA settings there unchanged.
- Decode with the system `ffmpeg` executable in background work. Render at `SPECTRUM_SIZE` and `FPS`, preserving aspect ratio with black borders, through the existing KMS overlay and fixed HDMI mode. Support common local video containers (MP4, MKV, WebM, MOV, AVI, M4V). Do not launch another DRM owner or ALSA player.
- Treat an egg as a temporary overlay over Idle, Spectrum or Photos. Freeze automatic screen transitions and slideshow advancement while it plays. Keep background lyrics, photo selection and Spotify ingestion running. OK stops the egg without cycling screens; natural completion and decoder errors also return to the previous screen. Resume its timers with a fresh timeout/interval and current lyrics/Spotify position. Other buttons are ignored during the egg.
- Continue draining Spotify PCM and computing its activity/FFT while replacing its HDMI samples with egg audio. Never pause Spotify or change its volume setting. Use the existing single ALSA stream, including when Spotify is silent/disconnected. On exit restore Spotify PCM immediately (subject to the existing ALSA buffer). Silent videos remain silent. Bound decoder buffers, terminate/reap the decoder on OK/shutdown, and restore normal audio after failures. Missing files or `ffmpeg` log an actionable diagnostic and leave the screen/audio unchanged.
- Install `ffmpeg` on both fresh installations and existing Pi checkouts, place local videos in `eggs/`, and restart the service. Video files are user-managed assets, not required source files.

## Synced lyrics

- Replace the static lyric experiment with **LRCLIB** timed lyrics driven by **librespot >= 0.5 event hooks**. Do not add Spotify Web API polling or change PCM-based screen transitions, the audio worker, ALSA buffering, FFT scheduling, KMS scaling, or HDMI mode.
- `scripts/librespot_event.py` is a short, standard-library-only `LIBRESPOT_ONEVENT` program. Forward only relevant metadata and playback fields, plus a monotonic timestamp, as a local Unix datagram to `/run/spotify-vis/lyrics.sock`. Never fetch lyrics inside the hook or wait for the visualizer. Missing/full sockets must not interrupt playback. The path can be overridden with `SPOTIFY_VIS_LYRICS_SOCKET` in both services.
- A background receiver handles events promptly while a separate single lookup worker performs cache I/O, HTTP and LRC parsing. Keep pending lookup work bounded to the latest track. Results belong to a track generation; ignore completed lookups from earlier generations, including repeat plays of the same track.
- `track_changed` supplies ID, title, primary artist (first newline-separated artist), album and duration. Start a fresh clock and clear old lyrics on a new track. `playing`, `paused`, `seeked` and `position_correction` re-anchor position from `POSITION_MS`; advance with monotonic time only while playing. Seek/correction must preserve paused state. Ignore events for other tracks and preload notifications. Clear lyrics on stop, end, unavailable or session disconnect; loading freezes/clears the old line. Clamp position to track duration. Returning from Photos uses the current position rather than replaying old lines.
- Metadata and playback hooks can use different Spotify IDs for the same song, as confirmed on the Pi. Associate the `loading` ID with the following `track_changed` metadata generation, and accept position/lifecycle events for either associated ID. With gapless playback (no `loading` hook), bind the first valid ordered `playing`/`paused` event to that metadata generation. Do not learn aliases from seeks, corrections or preload notifications; reject unrelated IDs once bound and clear associations on track/reset/session changes. Keep metadata IDs as cache and saved-delay keys, preserving existing files. Timestamp ordering and generation checks still apply.
- Lyrics timing is independent of `VISUAL_DELAY`. `LYRICS_DELAY_MS` defaults to 0 for songs without saved calibration; positive values delay lyrics, negative values advance them to compensate for the pipe/HDMI path. On pause retain the current lyric. Before the first timestamp, at timed blank entries, after stop, or while a lyrics lookup is pending, display no lyric. A completed lookup without timed lyrics uses the availability message below. Do not invent timings for plain lyrics or show adjacent entries.
- Save the latest Left/Right adjustment **per Spotify track ID** in versioned JSON under `LYRICS_CACHE/delays/`, using a hashed filename. Restore it whenever that song returns, including after an application restart, even if metadata or the downloaded LRCLIB record changes. Different track IDs retain independent delays. Songs without a valid saved setting use `LYRICS_DELAY_MS`; returning to the default is also an explicit saved value.
- Keep delay settings separate from downloaded lyrics, so LRCLIB refreshes cannot overwrite them and a song can be calibrated even without timed lyrics. Save atomically in a dedicated background worker, independent of HTTP lookup, keeping only the latest pending value per song. Apply adjustments immediately in memory; preserve pending changes across track switches, and flush pending saves during normal shutdown. Disk errors log an actionable message and retain the in-memory setting, retrying while running. Missing/corrupt settings fall back to the configured default. Ignore Left/Right lyric adjustment when there is no current song; never apply one song's setting to another. Late disk reads must not override a newer adjustment or a different track generation. Reset the temporary delay label on track changes.
- Query LRCLIB `/api/get` with title, artist, album and duration in seconds. Use a descriptive User-Agent, bounded HTTP timeouts, sequential requests with a short minimum interval, and respect `Retry-After` on 429/503. Do not guess from fuzzy search results. No API key is required. Transient failures retry in the background; they never stop audio or rendering.
- Keep one versioned JSON cache file per metadata signature in `LYRICS_CACHE` (default `.cache/lyrics`). Preserve successful timed lyrics indefinitely and reuse them offline; **no eviction, maximum size or automatic pruning**. Retain instrumental/plain-only/not-found results, but retry them on later playback after 24 hours so new timings can become available. Do not cache HTTP errors as not-found results. Atomic writes protect against interrupted saves; corrupt entries trigger refetch and cache-write errors do not discard a fetched lyric.
- Parse LRC fractional timestamps, multiple timestamp tags per entry, global `[offset:milliseconds]`, blank timed entries and optional enhanced word tags (strip word tags; display only whole entries). Ignore metadata and malformed lines; sort timestamps. Simultaneous entries are combined into one active block. Select the latest entry at or before the playback position.
- Keep **Ubuntu Regular**, bundled with its licence, white 1-bit glyphs on black, and configurable `LYRIC_FONT_SIZE` (14 native pixels by default). Cache the rendered text block until the active entry changes. Wrap by measured pixel width into **at most two rows**, horizontally centered in a compact shared text region. A single-row lyric occupies the lower row, leaving the upper row empty for most short entries. Split overlong words when necessary. If more than two rows are needed, ellipsize the second; never overwrite the spectrum. Font sizes too large for the reserved region are reduced only enough to fit two rows.
- Fix the layout to **lyrics above, spectrum below**, and remove the layout configuration option. Reserve only the actual height of two font rows plus their gap, capped at 20% of source height for unusually large fonts. Both delay labels temporarily overwrite the upper lyric row, including when a lyric wraps into that row; the lower lyric row stays visible. Restore the lyric text when the label expires. Use the remaining frame height for the spectrum; neither text length nor delay adjustments move or resize it.
- On an accepted `track_changed`, show **Title - Artist - Album** in the upper row for `SONG_INFO_SECONDS` (default 5 seconds), timed from the event, without restarting the timer when lyrics finish loading. Keep it to one row and ellipsize overflow. Use the same Ubuntu 1-bit text and existing two-row area. A newer track or delay adjustment replaces the banner; an overwritten banner does not reappear after the replacement expires. A new track banner takes precedence over an older delay label. Clear the banner on playback reset/stop/disconnect.
- After a lookup completes for the current track with no timed entries (including not-found, plain-only or instrumental responses and cache hits), display exactly **`(no synced lyrics available)`** in the lower row only until the same track-change deadline as song info (`SONG_INFO_SECONDS`). Lookup completion does not restart the timer; a result arriving after the deadline shows no message. Do not show this message while lookup is pending or retrying a network error. With timed lyrics, show no availability indicator, including before the first lyric and during timed blank sections. Keep the message to one row with ellipsis only if the font/frame is unusually large/small. Reject stale lookup results for availability as well as lyrics.
- Lyrics remain optional at runtime: if the event socket cannot be opened, log an actionable diagnostic and continue the visualizer. A visualizer restart needs fresh metadata and position hooks (change track, or restart Raspotify); do not restore an advancing playback clock from disk.
- Log the resolved cache directory at startup, first received hook, accepted/rejected track metadata, cache hits with absolute filenames and LRCLIB outcomes. Log lookup publication versus stale-result rejection, the first timed cue, restored song delay, and clock state after playback hooks (track ID, position known, playing flag and position/delay in milliseconds). Do not emit per-frame clock logs. After 30 seconds without hooks/usable metadata, log a one-time setup hint. Hook delivery failures go to stderr in the Raspotify journal while the hook still exits successfully; successful track-change forwarding is also logged. Do not log complete environments or lyrics text.

Setup must document the executable hook, `LIBRESPOT_ONEVENT`, the shared runtime directory and Raspotify service permissions. The existing `/run/spotify-vis` directory and Raspotify `ReadWritePaths` exception are reused. The socket is writable by hook processes; its parent directory restricts access. Do not enable blocking sink hooks. Lyrics metadata is sent to LRCLIB only on a cache miss; local cache entries remain until manually removed.

References: [librespot event fields and ordering](https://github.com/librespot-org/librespot/wiki/Events), [LRCLIB API and request requirements](https://lrclib.net/docs).

## Spotify alarms and playback controls

- Shared settings live in private `user/config.json`: `stops`, `tv`, `spotify` and `alarm`. `visualizer/settings.py` migrates a sibling `stops.json` only if `config.json` does not exist. Migration preserves every value and never merges over an existing config. Stop, schedule and preset objects each occupy one line. For fresh installs copy both examples; for upgrades preserve existing settings and add only the new sections. User files, tokens and `.cache/` remain Git-ignored.
- `spotify` accepts `client_id`, `redirect_uri` (default `http://127.0.0.1:8888/callback`), `device_name` and `device_id`. A configured ID takes priority; otherwise select exactly one unrestricted Connect device by name, falling back to `LIBRESPOT_NAME` or `raspotify (<hostname>)`, matching the Idle screen. If an explicit ID is absent from discovery, attempt transfer to that exact ID rather than failing the name lookup; confirm activation through the device list or the current player's matching active device. An ID cannot log in an offline receiver, and transfer failure still follows normal error/backoff handling. Never silently choose the account's active phone/speaker. Connect to the Pi once if Spotify does not list it. API calls use the device ID explicitly; automatic pause checks that the account is still playing on this Pi.
- Receiver login is independent of the alarm's Web API PKCE token. Raspotify's supplied config disables credential caching by default via an uncommented `LIBRESPOT_DISABLE_CREDENTIAL_CACHE=` flag. For unattended restart recovery, comment that flag, use a persistent `LIBRESPOT_SYSTEM_CACHE` such as the standard service's `/var/lib/raspotify`, retain discovery, then pair/play once from the same Spotify account and test another receiver restart. Keep cached receiver credentials private and do not print their contents. An HTTP 404 on `PUT /me/player` means transfer could not reach that receiver, before any preset URI was sent; inspect `journalctl -u raspotify.service -b -n 100 --no-pager` for login/cache/network errors, check service state/cache-directory permissions and verify the current device ID. Do not retry OAuth for the alarm as a substitute for receiver login. If discovery login does not persist on the installed librespot version, follow its documented receiver OAuth flow separately; never place the alarm's playback-control token into Raspotify as a streaming token.
- `alarm` accepts `enabled` (default false), `preset` (default `Resume`), and `max_playback_minutes` (default null). The chosen preset applies to all enabled TV windows. A null global limit inherits the preset limit; zero disables the early limit. Positive limits range up to 10080 minutes; the schedule end always wins. Changing presets/options affects the next alarm; disabling an active alarm pauses its playback. No enabled alarm or no active window means no background Spotify API polling.
- `user/presets.json` contains a `presets` list. Names must identify exactly one entry. Each entry has `name`, `uri` (track, album, playlist, artist, or null to resume), optional `shuffle` (boolean/null), `repeat` (`off`/`track`/`context`/null), `volume_percent` (0–100/null), `max_playback_minutes`, `position_ms` (nonnegative), and `offset` (zero-based album/playlist track index). Null shuffle/repeat/volume leave the current player setting unchanged. Omitted position restarts a specified URI from zero, while resume preserves the current position. Only the selected preset is validated, so unused example placeholders do not block Resume. Replace placeholders before selecting those presets. Artist playback uses a context URI directly.
- PKCE authorization runs explicitly via `scripts/spotify_authorize.py`, not on the render thread or through the Photos flow. It binds a loopback HTTP callback, validates OAuth state, exchanges the code with S256 PKCE and no client secret, and requests only `user-read-playback-state user-modify-playback-state`. Use the 8888 SSH tunnel and a browser on the same computer. Tokens are atomically saved with mode 0600; refresh retains the old refresh token when Spotify omits a replacement. A failed refresh reloads the file on the next attempt so reauthorization can recover without a restart. No authorization codes, tokens or raw response bodies are printed; API error reason/message fields are bounded and redacted.
- One background worker owns Web API I/O and a bounded remote queue. TV/local settings reload independently every five seconds. At an active schedule window, discover/activate the Pi, retain an already-active Pi session rather than transferring it again, apply volume, request playback, confirm the requested track/context on the Pi, then apply shuffle/repeat to the loaded preset. Retry records containing only a device ID refresh its active state before deciding whether transfer is needed. HTTP timeouts are bounded; 401 refreshes once, 429 respects Retry-After, other failures back off. API failures do not block audio, rendering or CEC handling. Network errors/rate limits may delay playback or pause; this is a personal network alarm, not a guaranteed offline alarm clock.
- Confirmation requires both the Pi device and the requested URI: track URI (including a relinked track's original URI), or album/playlist/artist context URI. Resume only requires playing on the Pi. The same check applies when reconciling an unconfirmed request from the journal, and optional shuffle/repeat settings are finalized before adopting that request. An old song already playing on the Pi cannot certify that a different alarm preset loaded. Spotify warns that execution order across Player endpoints is not guaranteed; serial HTTP success alone does not establish that the requested context is ready.
- Shuffle/repeat must not run before loading the requested preset: a receiver can reject shuffle with no usable context, even a redundant request to disable it. Read the loaded player state, skip settings already at the requested value, and apply changes afterward. If Spotify rejects an optional shuffle/repeat command with a player restriction, log the requested/observed setting and action disallows, retain audio playback, and continue; do not report the setting as applied. Authentication, rate-limit and transport errors still propagate to shared backoff. Shuffle affects subsequent ordering; the first song remains determined by the offset or Spotify's default, without a guaranteed random initial song.
- A player HTTP 403 with a restriction message is distinct from OAuth rejection. Do not prescribe reauthorization for that message alone. Log the requested URI and fetch one current player snapshot after a rejected play, including device, context, track playability/restrictions and action disallows. Preserve the original rejection if the diagnostic read fails. Do not automatically switch to another song or circumvent Spotify content/account restrictions. The sequencing changes address a race, not proof of the cause of every restriction error; verify the requested track in Spotify and inspect Raspotify's journal if rejection persists.
- On the tested Pi (Raspotify `0.48.4~librespot.v0.8.0-99b6088`, built 2026-10-22), bare-track `uris` requests returned player restriction HTTP 403 while the same song played manually and through album context. The working single-song preset uses an album URI, zero-based track offset, `shuffle: null` and `repeat: track`. Keep native track-URI support for compatible receivers, but do not assume that a receiver upgrade fixes this without checking its included changes. Album playback can continue to following songs if repeat is not applied.
- Successful Player PUT/POST responses are acknowledgements: accept the supported success statuses without requiring a JSON body. Spotify may return HTTP 200 with a non-JSON or non-object acknowledgement for shuffle and other commands. GET responses still require valid JSON objects when a body exists; command error statuses retain normal diagnostics and backoff. Playback/activation confirmation remains a separate state read.
- `.cache/spotify-alarm.json` atomically journals ownership and deadlines before requesting playback. A continuous or overlapping schedule window runs once, even after an early duration stop. Duration uses a monotonic deadline while running; a persisted wall-clock deadline preserves the remaining budget after restart. A restart does not replay a confirmed alarm or undo a manual pause, and an expired owned run is paused without replaying it. Only an unconfirmed play request is reconciled against the player before retrying. Do not delete the journal during an active alarm: it prevents duplicate starts and identifies playback that must be stopped. Normal service shutdown preserves this state and does not send an extra playback command.
- Match journal entries to the configured schedule identity (timezone, enabled on/off times and weekdays), then to the overlapping continuous window. Normalize slot/day order and duplicates. Editing that schedule creates a new alarm plan; old overlapping or overnight runs must not suppress it. Retire any unfinished owned run from the old plan before starting the new one. Use unique run IDs so edits with the same start time cannot inherit an old duration budget. Older journals without schedule identity are adopted only for exact start/end matches; all existing entries remain available for cleanup. Changing stops, inactivity, preset options or simply restarting must not rearm the current window. Diagnostics report how many overlapping entries from other plans were ignored.
- CEC `Play` (0x44), `Stop` (0x45), `Pause` (0x46), `Rewind` (0x48), and `Fast-forward` (0x49) are handled before screen-specific keys, including during eggs. Held repeats are suppressed. Play resumes on the Pi; pause affects only the Pi; stop pauses, confirms pause, then seeks to zero. Rewind/fast-forward request the previous/next song through the corresponding Spotify Player API endpoints; they do not seek within the track. Controls work with alarms disabled after the same Spotify authorization. Commands older than five seconds and excess queued commands are discarded to prevent delayed surprises after an outage.
- When the alarm ends, pause its Pi playback; existing TV logic then shuts down at the schedule end once playback hooks/PCM become inactive. A duration stop before the schedule ends leaves the TV under its usual schedule/inactivity policy. Moving playback to another device does not cause the alarm deadline to pause that device or switch playback back. Scheduled display wake still works when Spotify authorization fails.

For validation, authorize a Premium account and configure an enabled window a few minutes ahead with a short duration. Look for `TV schedule: opening timetable`, `Spotify alarm: playing` and `Spotify alarm: stopped`. Verify every URI type, Resume, shuffle/repeat/volume, early pause, schedule-end pause, service restart and all five remote buttons on each screen. `Spotify alarm:`/`Spotify remote:` describe failures; generic authorization 403s call for checking Premium, app allowlisting and scopes; player-restriction 403s call for inspecting the logged state and URI/context. Missing-device messages call for checking receiver login. Unit tests mock Spotify: actual account authorization and Pi/TV playback need hardware verification.

Spotify service diagnostics are always enabled. After installing an update, restart the service and capture its startup plus a playback attempt:

```bash
sudo systemctl restart spotify-visualizer
sudo journalctl -u spotify-visualizer.service -b -f -n 150 -o cat
```

| Log prefix | What it explains |
| --- | --- |
| `Spotify alarm:` | Loaded settings and paths, active schedule/window, saved journal status, preset validation, stop reason and retry delay. A saved `playing` or `stopped` run prevents another automatic start in that same window, even after a restart. |
| `Spotify device:` | Configured target, available device names/IDs, active/restricted flags, exact-match count and selected Pi. |
| `Spotify auth:` | Token load, refresh attempt, HTTP status, recognized OAuth error (such as `invalid_grant`), expiry and whether the refresh token rotated. |
| `Spotify API:` | One result line per request from the shared transport: method/endpoint, target device, attempt number, HTTP status, elapsed milliseconds and sanitized error reason/message. |
| `Spotify player:` | Transfer, activation confirmation, play/pause requests, confirmation/timeouts and changes to observed device, track/context, playing state and restrictions. |
| `Spotify remote:` | Button queueing, execution, ignored/expired commands and retry delays. |

Spotify log lines are written with their newline in one operation to reduce thread interleaving; alarm deadlines use the configured timezone. Playback confirmation and remote pause reuse the snapshots already obtained, avoiding duplicate state requests. Settings, schedule decisions, device lists and player snapshots log only on changes; failed retries are logged on every retry rather than suppressed. No extra API polling is added for logging. Playback snapshots come only from existing API calls, so a saved `playing` journal status is not a fresh claim that audio is currently playing. Logs include preset URIs and device names/IDs, but exclude tokens, callback codes, authorization headers and raw bodies. Keep the existing journal when collecting diagnostics so the original decision remains visible.

References: [app setup](https://developer.spotify.com/personal/documentation/web-api/concepts/apps), [PKCE](https://developer.spotify.com/personal/documentation/web-api/concepts/authorization-code-pkce-flow), [redirect URIs](https://developer.spotify.com/personal/documentation/web-api/concepts/redirect_uri), [playback](https://developer.spotify.com/personal/documentation/web-api/reference/start-a-users-playback), [next track](https://developer.spotify.com/personal/documentation/web-api/reference/skip-users-playback-to-next-track), [previous track](https://developer.spotify.com/personal/documentation/web-api/reference/skip-users-playback-to-previous-track).

## Configuration reference

Edit **`visualizer/config.py`**, then restart the service.

| Setting | Default / meaning |
| --- | --- |
| `EGGS_DIR` | `eggs/` local video directory; numeric buttons play matching videos on a single press. |
| `IDLE_SIZE` | `(1920, 1080)` logical Idle QR-menu resolution. |
| `SPECTRUM_SIZE` | `(480, 270)` logical Spectrum resolution. |
| `LYRIC_FONT_SIZE` | 14 native pixels, Ubuntu Regular without antialiasing. |
| `SONG_INFO_SECONDS` | 5 seconds for the track-change banner on the upper text row. |
| `LYRICS_DELAY_MS`, `LYRICS_DELAY_STEP_MS` | 0 ms fallback for songs without saved calibration; Left decreases / Right increases by 50 ms and saves per song. Positive delays lyrics, negative advances them. |
| `LYRICS_CACHE` | `.cache/lyrics`, indefinitely retained, no size limit. |
| `LYRICS_EVENT_SOCKET` | `/run/spotify-vis/lyrics.sock`; environment override `SPOTIFY_VIS_LYRICS_SOCKET`. |
| `LYRICS_HTTP_TIMEOUT` | 5 seconds each for connection/read operations. |
| `LYRICS_RETRY_SECONDS` | 30 seconds between transient-error retries; server backoff takes precedence. |
| `USER_CONFIG` | `user/config.json`, shared private stops, TV and Spotify alarm settings. |
| `SPOTIFY_PRESETS`, `SPOTIFY_TOKEN`, `ALARM_STATE` | `user/presets.json`, `user/spotify-token.json`, `.cache/spotify-alarm.json`. |
| `DEPARTURES_SIZE` | `(1920, 1080)`. |
| `DEPARTURES_REFRESH`, `DEPARTURES_ENTRIES` | 60 seconds after each refresh; default 4 rows per stop unless overridden in JSON. |
| `DEPARTURES_REQUEST_LIMIT`, `DEPARTURES_PAGE_SECONDS` | 100 candidates before filters; paging disabled (0), positive seconds enable. |
| `DEPARTURES_FONT`, `DEPARTURES_FONT_SIZE` | System DejaVu Sans Mono; 32 px for headers and rows. |
| `DEPARTURES_TITLE_SIZE`, `DEPARTURES_CLOCK_SIZE`, `DEPARTURES_FILTER_SIZE` | 32, 42, 23 px. |
| `DEPARTURES_COLOR`, `DEPARTURES_BACKGROUND` | One orange `#cc772d` on black `#080808`, no emphasis. |
| `DEPARTURES_MARGIN`, `DEPARTURES_ROW_GAP` | 80 px outer margin, 8 px extra row gap. |
| `DEPARTURES_HEADER_GAP`, `DEPARTURES_STOP_GAP` | 16 px below table-header separators; 8 px on each side of stop separators (including above the first stop). Included in page capacity. |
| `PHOTOS_SIZE` | `(1920, 1080)` logical slideshow resolution; also requested from Google for new downloads. |
| `ALBUMS_SIZE`, `ALBUMS_CONFIG`, `ALBUM_INTERVAL` | `(1920, 1080)`, private `user/albums.json`, 30 seconds; JSON `interval_seconds` overrides the album interval. |
| `HDMI_SIZE` | `(1920, 1080)` fixed physical output resolution. |
| `PHOTO_INTERVAL`, `PHOTO_INTERVAL_STEP` | 30 seconds initially; 5-second remote adjustments. |
| `PHOTO_TOKEN`, `PHOTO_CACHE` | `.google-photos-token.json` and `.cache/`, relative to the working directory. |
| `FIFO` | `/run/spotify-vis/audio.pcm`, Raspotify PCM pipe. |
| `AUDIO_DEVICE`, `DRM_DEVICE`, `CEC_DEVICE` | HDMI ALSA, DRM/KMS, and HDMI-CEC devices. |
| `RATE`, `CHANNELS`, `FPS`, `HOP` | PCM format, spectrum frame rate, and samples per FFT update. |
| `FFT_SIZE`, `BANDS`, `SEGMENTS` | 8192-point FFT, 51 bars, 28 blocks per bar. |
| `DB_MIN`, `DB_MAX`, `BASE_PALETTE` | Spectrum range and BGRA colors. |
| `BAR_FALLOFF`, `PEAK_HOLD`, `PEAK_FALLOFF` | Spectrum animation timing. |
| `ALSA_BUFFER`, `ALSA_PERIOD` | 60 ms playback buffer and 15 ms period. |
| `IDLE_TIMEOUT` | 120 seconds before automatic Photos transition. |
| `IDLE_RMS_THRESHOLD` | Minimum PCM RMS considered active playback. |
| `PLAYBACK_ACTIVE_WINDOW` | 0.5-second activity window for playback-start detection. |
| `IDLE_REFRESH` | 30 seconds between QR-menu network-information refreshes. |
| `DEVICE_NAME` | `LIBRESPOT_NAME`, otherwise `raspotify (<hostname>)`. |
| `VISUAL_DELAY`, `VISUAL_DELAY_STEP`, `VISUAL_DELAY_MAX` | Initial 300 ms spectrum delay, 20 ms adjustment, 2000 ms maximum. |
| `VISUAL_DELAY_INFO_TIMEOUT` | Two seconds for the delay label. |

Screen resolutions are source framebuffer resolutions. The hardware KMS overlay scales and centers each source within the fixed HDMI output; Python does not enlarge spectrum frames into 1080p images. The default 480 × 270 spectrum uploads 12.4 MB/s of source pixels at 24 FPS. The user confirmed this frame rate on the Pi/TV. The display hardware still scans out the physical HDMI mode.

Physical HDMI mode changes can reset the HDMI audio clock, so screen transitions update only the overlay plane's framebuffer and source/destination rectangles. They do not touch the connector, CRTC mode, primary plane or ALSA player. Set `HDMI_SIZE` to a mode supported by your TV. The KMS driver chooses scaling quality; nearest-neighbour is requested when its scaling-filter property offers it.

## KMS implementation

`visualizer/kms.py` loads `.cache/native/libkms_plane.so`, built from `native/kms_plane.c` using `scripts/build_kms.py`. Build on the target Pi; compiled binaries stay local and are excluded from sync. Rebuild after native source changes or architecture changes. No rebuild is needed for Python-only configuration changes.

The helper borrows the existing `drm-display` file descriptor and CRTC. It chooses an unused XRGB8888 overlay plane compatible with that CRTC and validates every unique configured source resolution using atomic test-only commits. The connector and CRTC mode stay fixed; no presentation commit permits a modeset.

Two persistently mapped buffers are allocated per unique source size. Uploads copy only source pixels, row by row using the actual DRM pitch. Synchronous atomic commits alternate buffers, so uploads do not modify the frame currently being scanned out. The primary framebuffer is cleared once at startup for black borders. Cleanup restores the overlay before releasing its buffers and closing the display owner.

Request nearest-neighbour scaling when the driver exposes it. Preserve aspect ratio and center the source. Missing/stale native binaries and unsupported plane configurations produce actionable errors instead of silently switching to software scaling.

Startup logs identify the selected overlay and tested source sizes. Spectrum logs report achieved FPS, source upload volume, and mean presentation time, including display-flip waits. These are diagnostics, not additional performance targets beyond the accepted baseline.

## Google Photos selection and cache

- Idle/startup is the dark QR menu, including Spotify Connect name, SSH target, hostname, and local-retention disclosure. There is no extra title screen or QR sub-screen inside the slideshow.
- Start selection in the background. Reuse an active session on returning to Idle; ignore events from older session generations. Deliberate cancellation must not produce an error flash.
- Sessions may finish while another screen is visible. Successful selection switches Idle to the slideshow; otherwise preserve the manually selected screen.
- Poll at Google's supplied interval and stop at its timeout. Retrieve all pages and filter out videos. Download photo bytes with bearer authentication at `PHOTOS_SIZE`.
- Validate all downloads before atomically publishing the latest-selection marker. Empty/video-only selections, cancellation, timeout, and selections with no usable downloads preserve the previous selection. If only some downloads fail, add the valid selected photos to the existing collection.
- Keep network requests, cache validation and image decoding outside the audio/display threads. Keep only the current and next decoded frames in memory.
- Merge new downloads before the existing photos in a fresh directory, using hard links to reuse saved bytes (copy if the filesystem cannot link). Publish the marker only after merging succeeds. Re-selecting a photo can add another copy to the playback list; no duplicate detection is performed. A cancelled or failed merge leaves the old marker and bytes intact.
- Resume `.cache/google-photos-latest.txt` automatically. It identifies a `.cache/google-photos-*/` directory containing numerically ordered `.photo` files. Earlier selections remain until deleted.
- Shuffle each complete slideshow cycle so every photo appears once before reshuffling. Avoid repeating the last photo of one cycle as the first of the next when more than one photo exists. Left/Right follows the shuffled order; moving forward past its end starts a new shuffled cycle. New selections start a fresh order. Cached file order on disk remains unchanged.
- Center photos with black borders, preserving orientation and aspect ratio. A photo navigation or interval adjustment resets the advance timer. The interval label appears for two seconds only after Up/Down, then clears even if the photo has not changed.

## Shared Google Photos albums

- The fifth screen is independent of Picker authorization, downloads and the saved-selection marker. `visualizer/albums/` reads public shared-album pages using the embedded image URL/dimensions approach described in [Framkenstein/photoframe](https://github.com/Framkenstein/photoframe/blob/main/scrape.py). This is an undocumented page format, not a supported Google API; albums must be link-shared and readable without login. No cookie, access-token or sign-in workaround is used.
- Private `user/albums.json` contains `albums`, a list of objects with required HTTPS `url` (`photos.app.goo.gl` or `photos.google.com/share/…`) and optional `title`. Auto-detect `og:title` when omitted, with an album-number fallback. Optional `interval_seconds` is 5–86400 seconds, default `ALBUM_INTERVAL` (30). Entries are single-line objects; distribute placeholders only in `examples/albums.json`. Never commit personal links.
- Up chooses the previous album; Down chooses the next, wrapping around. Left/Right navigates the selected album's shuffled photos. Every complete forward cycle reshuffles without repeating its boundary photo when possible. Briefly display album number/title for two seconds after loading or returning; do not reserve permanent overlay space. Preserve aspect ratio/orientation with black borders, using the existing photo renderer without changing Picker behavior.
- A separate background worker owns network requests, parsing, decoding and five-second configuration reloads. Refresh the selected album's metadata on selection and every six hours while visible. Bound response sizes and connect/read timeouts. No album network work starts while another screen, an egg, TV standby or another HDMI input hides it; discard late results from previous selections. Keep the current and next decoded frames only, without saving shared-album photos or URLs to disk. Offline use remains available through the existing Picker cache.
- The display loop only takes a snapshot and uploads changed frames. Start each photo timer after its frame becomes ready. Navigation and returning from hidden state reset the timer. Configuration errors retain the last valid settings/frame; empty or failed albums show instructions and allow navigation to other albums. Retry transient failures, skip undecodable images and honor rate-limit backoff across album switches. Log `Shared albums:` selection indexes, image counts and safe errors, without album links, signed image URLs or raw transport exceptions.
- Regression tests cover page parsing, URL/config validation, real image decoding, stale results, hidden-worker behavior, album navigation/shuffle, timed title overlays, memory bounds, rate limits and integration with the existing audio/DRM lifecycle. Verify HDMI/CEC on the Pi separately.

## Data retention and deletion

Downloaded Picker image URLs expire after approximately 60 minutes; the app saves photo bytes rather than URLs. Google's documented 60-minute media-caching rule explicitly applies to the **Library API only**. The Picker documentation reviewed does not state an equivalent fixed retention limit for downloaded photo bytes. This supports retaining explicitly selected photos for this personal slideshow, but is not an unconditional guarantee that indefinite retention is permitted for every application or distribution.

The app retains your selected photos locally until you delete them. It does not upload them to another service or use them for advertising or model training. Use of information received from Photos APIs follows Google's Limited Use requirements. Google's general Photos policies still require clear consent and disclosure, deletion controls, and secure storage, including encryption at rest for user data and tokens. This demo uses filesystem permissions, **not application-level encryption**. An encrypted filesystem/storage solution is needed to meet that requirement; these code changes alone do not establish full policy compliance for a distributed product.

References: [caching guidance](https://developers.google.com/photos/overview/best-practices#caching), [Picker media URLs](https://developers.google.com/photos/picker/guides/media-items), [Photos API data policy](https://developers.google.com/photos/support/api-policy).

To delete all downloaded selections and their marker, stop the app and run from the project directory:

```bash
sudo systemctl stop spotify-visualizer
rm -rf -- .cache/google-photos-*
sudo systemctl start spotify-visualizer
```

Delete `.cache/saved-photos` separately if you made the older manual backup. To disconnect Google access as well, revoke the app in your Google Account's third-party connections and remove `.google-photos-token.json`. Revoking Google access alone does not erase offline copies; delete the cache too. Earlier selections remain on disk until you remove them; allow enough disk space and remove unused directories as needed.

## Operations and troubleshooting

The service working directory must be the project root. Token and photo-cache ownership must match the service account. After a previous `sudo` demo run, fix existing paths before starting the regular-user service:

```bash
sudo chown -R "$(id -un):$(id -gn)" .cache
sudo chown "$(id -un):$(id -gn)" .google-photos-token.json
chmod 600 .google-photos-token.json
```

Use the service account instead of the current username if different. Testing-mode refresh credentials may expire after seven days; reauthorize if required. Offline cached photos remain usable.

A successful `Authorization saved` message followed by an SSH channel `Connection refused` may be an extra browser request after the temporary callback server closes. The SSH tunnel is needed only during authorization. If port 8080 is busy, use matching alternative ports in `ssh -L` and `--auth-port`.

If audio is missing, check `aplay -l` and `AUDIO_DEVICE`. For CEC, keep `CAP_NET_ADMIN`, enable CEC on the TV, and inspect `cec-ctl` output. For Photos HTTP 403, check the enabled Photos Picker API, scope, and test-user email. For KMS errors, rebuild the helper and check the requested sizes and plane availability. Stop other DRM renderers before running standalone demos.

To import an old manually saved `.cache/saved-photos` directory, while the app is stopped:

```bash
cp -a .cache/saved-photos .cache/google-photos-imported
printf '%s' 'google-photos-imported' > .cache/google-photos-latest.txt
```

### Lyrics checks and cache maintenance

After installation or a service restart, reconnect Spotify and play/change a track. A visualizer-only restart needs fresh metadata; change tracks or restart Raspotify. Reinstall the hook whenever `scripts/librespot_event.py` changes. Inspect delivery with:

```bash
sudo journalctl -u spotify-visualizer -u raspotify -b --since '5 minutes ago' --no-pager | grep -i lyric
ls -l /usr/local/bin/spotify-vis-event /run/spotify-vis/lyrics.sock
sudo grep -nE '^[[:space:]]*LIBRESPOT_ONEVENT=' /etc/raspotify/conf
```

Look for `Lyrics: listening for librespot hooks`, accepted track metadata and a lookup/cache hit. The hook must be installed and executable **and** configured as `LIBRESPOT_ONEVENT`; installation alone does not enable it. Preserve the shared `/run/spotify-vis` directory and the Raspotify service's `ReadWritePaths`/`PrivateUsers` settings.

The upper lyric row briefly shows Title - Artist - Album; delay adjustments share that row. The lower row briefly shows `(no synced lyrics available)` when appropriate. Downloaded lyrics remain in `.cache/lyrics/`, with per-song adjustments separately under `.cache/lyrics/delays/`. To reset downloaded lyrics without losing calibration, stop the visualizer and delete only `.cache/lyrics/*.json`. Removing the whole directory also removes saved delays.

### TV and schedule checks

After changing CEC/power code, test standby, remote power-on, another HDMI input, TV home/apps, Spotify wake, numeric-0 HDMI toggling and a short enabled timetable window. Watch:

```bash
journalctl -u spotify-visualizer -f
```

`TV settings` reports the loaded file, configured-zone local time and active/next enabled schedule; `TV schedule: opening timetable` marks a scheduled display switch. `TV CEC` reports selection/power changes, `TV wake`/`TV standby` give the reason and `HDMI stream` reports the actual output transition. A disabled schedule never runs. Starting after its off time waits until the next eligible day. The inactivity timeout also applies to a scheduled display.

HDMI starts on at service startup without sending a TV wake command. Confirmed standby or another selected source disables output. On remote TV power-on, restore the remembered Pi input even if TCL sends no fresh routing message. If the current source cannot be determined, selecting the Pi input or sending a remote button establishes visibility. Input changes follow passive announcements; only TV power is polled. HDMI audio received while hidden is consumed rather than queued, and resumes when the HDMI output resumes.

To inspect CEC traffic alongside the running app without registering a second playback device:

```bash
sudo cec-ctl -d /dev/cec0 --monitor --show-raw
```

The observed TCL uses Routing Change for HDMI inputs (Pi at 1.0.0.0) and Active Source 0.0.0.0 for its own interface/apps. CEC reporting varies by TV. See the power-policy section for the state rules and hardware validation limits.

## Source layout and demos

```text
spotify_visualizer.py          Audio worker and display orchestration
hdmi_cec.py                    TV remote transport and press detection
visualizer/
  eggs.py                     Background video decoding and temporary-screen controls
  audio.py                    Shared PCM input/output transport helpers
  config.py                   User-editable configuration
  tv.py                       TV schedule settings, CEC power/input policy
  settings.py                 Shared JSON migration and atomic writes
  spotify/
    settings.py               Account options and reusable alarm presets
    auth.py                   PKCE callback and private refresh-token storage
    api.py                    Device-targeted Spotify playback controls
    controller.py             Background alarms, deadlines and remote queue
    transport.py              Shared HTTP, error handling and safe service logs
  state.py                    Screen transitions and slideshow controls
  render.py                   Spectrum and stable HDMI output
  kms.py                      Python interface to the scaling overlay
  fonts/                      Bundled Ubuntu Regular and licence
  lyrics/
    events.py                 Playback metadata and monotonic clock
    lrc.py                    Timestamp parsing and active-entry selection
    api.py                    LRCLIB client and server backoff
    cache.py                  Persistent atomic lyrics cache and per-song delay settings
    controller.py             Background event receiver and lookup worker
    render.py                 Measured wrapping and 1-bit text blocks
  departures/
    api.py                    AVV EFA stop lookup and departure parsing
    settings.py               Private per-stop JSON configuration
    controller.py             Background refresh and offline snapshots
    render.py                 Terminal board, pagination and frame cache
  photos/
    api.py                    OAuth and Google Photos Picker API
    cache.py                  Downloads, validation, saved selection
    controller.py             Background sessions and image decoding
    render.py                 Photos and QR menu theme
    demo.py                   Standalone demo command implementation
  albums/
    api.py                    Public shared-page parsing and bounded image requests
    controller.py             Active-screen worker, album selection and shuffled playback
    render.py                 Cached frames and temporary album title
demos/
  avv_departures.py           Standalone terminal departure demo
  google_photos_demo.py        Authorization and standalone slideshow entry point
  hdmi_cec_demo.py             Standalone remote-event viewer
native/
  kms_plane.c                 Atomic KMS plane scaling and mapped buffers
scripts/
  build_kms.py                Target-native helper build and native tests
  spotify_authorize.py        Spotify PKCE authorization entry point
  librespot_event.py           Executable LIBRESPOT_ONEVENT entry point
examples/config.json          Versioned stops, TV and alarm settings
examples/presets.json         Versioned Spotify preset examples
examples/albums.json          Versioned shared-album configuration example
user/config.json              Git-ignored private stops, TV and Spotify settings
user/presets.json             Git-ignored private Spotify presets
user/albums.json              Git-ignored private Google Photos shared-album links
eggs/                         User-provided egg_<number>_<description> videos
tests/                        Hardware-independent regression tests
requirements.txt              All Python dependencies
requirements.md               Behavior, implementation and maintenance notes
```

`scripts/sync_to_rpi.sh` may exist locally but is excluded by `.gitignore`; it is not part of the tracked source layout. Update a Pi checkout with `git pull --ff-only`, or transfer source files while preserving local configuration and excluding private/runtime files. Build the KMS helper on the Pi after native changes.

The separate Photos demo still uses 1920 × 1080 and a one-second interval. Stop the visualizer first to release DRM:

```bash
sudo systemctl stop spotify-visualizer
sudo .venv/bin/python demos/google_photos_demo.py --resume
```

Without `--resume`, the demo offers a new QR selection. `--resume DIRECTORY` plays a specific cache directory. Press Ctrl+C to exit, then restart the visualizer service. For CEC diagnostics use `sudo .venv/bin/python demos/hdmi_cec_demo.py` while the visualizer is stopped.

## Verification

```bash
python3 -m unittest discover -s tests -v
python3 scripts/build_kms.py --test
```

Python tests cover state transitions, remote controls, overlay expiry, cache retention on failed selection, background decoding, API pagination/polling, and a single audio/display lifecycle. Native tests exercise the real upload/commit code using a fake atomic transaction sink, including pitch padding, double buffering, failed commits, and cleanup. They require a compiler and libdrm headers but no DRM device.

Lyrics checks cover LRC parsing and boundaries, play/pause/seek/correction/repeat timing, stale lookup rejection, hook datagram delivery without network access, timeout/backoff and corrupt/offline cache behavior, bounded worker shutdown, two-row wrapping, shared delay-label replacement/expiry and non-overlapping text/spectrum regions. On the Pi, exercise real track changes, pause/resume, forward/backward seeks, cached playback offline, and the fixed layout; adjust `LYRICS_DELAY_MS` only after listening on the actual HDMI path.

Per-song delay tests must cover independent songs, restart restoration, metadata changes for the same ID, missing/corrupt files, explicit default/zero values, adjustment before a slow disk read completes, track changes with pending writes, save failures, and saving while a lyrics HTTP lookup is blocked.

For display changes, validate on the Pi/TV: confirm hardware-scaling logs, check the configured source size, play music and cycle screens. Preserve the accepted playback behavior rather than treating an occasional underrun as a new defect.

Egg checks cover immediate numeric presses, held-repeat suppression, release/lost-release recovery, numbered file selection, PCM replacement/restoration, silent videos, decoder failures/cleanup, and return to each screen on OK/completion. On the Pi, verify video/sound synchronization and uninterrupted Spotify progress, including starting an egg without an active Spotify connection.
