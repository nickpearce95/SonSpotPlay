# SonSpotPlay

Spotify Connect workaround for Sonos' rubbish support of Play:1 with Spotify.

Some older Sonos speakers (Play:1 pairs on S2 here) keep failing with *"Couldn't
play X, the connection to Spotify was lost"* while newer speakers on the same
network are fine. SonSpotPlay sidesteps the speaker's own Spotify integration: a
small Linux box runs **Spotify Soloist** (Spotify's official headless Connect
client), captures its audio, and streams it to the speaker as a plain MP3 radio
stream over the local network. In the Spotify app you just pick
**"Kitchen (bridge)"** instead of the speaker.

Built for a £20 Dell Wyse 3040 (Atom x5-Z8350, 2 GB RAM, 8 GB eMMC) running
Debian 13. Any x86_64 Linux box with systemd should work.

## How it works

```
Spotify app ──Connect──▶ soloist ──PCM──▶ private PulseAudio pipe-sink (FIFO)
                           │ local WebSocket (state, volume, track)
                           ▼
                     sonspotplay bridge ── reads FIFO at real time ──▶ lame (MP3)
                           │                                              │
                           │ UPnP :1400 (SetAVTransportURI, Play,         ▼
                           │ Stop, volume, topology)            HTTP :8097/stream/<n>.mp3
                           ▼                                    (+ ICY track titles)
                     Sonos room coordinator ◀───────── fetches the stream ┘
```

- **Play** in Spotify: Soloist reports `playing`/`buffering`, so the bridge starts a
  stream and tells the room's coordinator to play `x-rincon-mp3radio://<box>:8097/...`.
- **Pause / switch device**: the bridge stops the speaker (the pipe-sink never ends
  on its own).
- **Someone picks another source in the Sonos app**, or adds the room to another
  room's group: the bridge releases the Spotify session. **Pause on the speaker**:
  Spotify is paused too.
- **Volume** (`sync` mode): the Spotify slider and the Sonos volume follow each
  other. PulseAudio cancels Soloist's own attenuation exactly, so audio reaches the
  speaker at full resolution and the speaker does the turning down.
- **Stereo pairs and groups**: the room's coordinator is looked up from the Sonos
  topology, and re-checked every 30 seconds while playing (every 5 minutes when
  idle, and at once if the speaker stops answering). If one speaker of a pair drops
  out and the other takes over, the stream moves to it.
- **Self-healing**: the stream restarts if the speaker drops it or comes back from
  a reboot, the encoder dies, or audio stalls (at most 3 restarts in 2 minutes,
  then it pauses Spotify and records the error). A speaker that refuses to start
  is retried after 3, 6 and 9 seconds before Spotify is paused.

Soloist builds **expire 90 days** after their build date. `soloist-update` keeps a
fresh one installed. It checks daily, replaces the build when fewer than 21 days
are left or Spotify publishes a newer one, and keeps the previous build for
rollback. It validates every download first: Spotify's CDN only, ELF type, an
AVX-instruction check on CPUs without AVX, and a successful `--version` run as
the unprivileged service user.

When things go wrong it fails safe:

- **Failed downloads back off.** It waits 15 minutes, doubling up to 6 hours, so
  a build the box rejects can't turn into a download loop on the family's line.
- **A build that still runs is never blocked.** If a replacement can't be
  fetched, Soloist keeps starting on the build it has.
- **A bad update rolls back.** After a nightly update, Soloist must reconnect to
  the bridge within 2 minutes. If it doesn't, the previous build comes back and
  the new one is remembered, so it isn't installed again.
- **Problems show up.** `soloist-update status` and the health check report
  repeated failures.

Behaviour notes taken from [Music Assistant](https://github.com/music-assistant/server)'s
Soloist integration (Apache-2.0): the WebSocket protocol, starting on
`buffering`, and the volume compensation. The code here is a separate,
much smaller implementation.

## What you need

- A **Spotify Premium** account for the person who will create the API key.
- A **Spotify developer API key** for Soloist. See Spotify's Soloist documentation
  for how to create one. Treat it like a password.
- A Linux box on the same LAN as the speakers, wired if possible.
- A DHCP reservation on the router for the box. The speakers are found with a
  network search; if the router blocks that, reserve one speaker's address too
  and put it in the config (see [Configuration](#configuration)).

## Install (Debian 13)

1. Install Debian 13 (netinst, no desktop, SSH server ticked). On a **Wyse 3040**:
   - In the installer's expert mode, tick *"Force GRUB installation to the EFI
     removable media path"*. Otherwise the 3040 won't boot it.
   - In the BIOS, set *Power Management > AC Recovery = Power On* so the box
     comes back after a power cut.
2. Add your SSH key to your user's `~/.ssh/authorized_keys`.
3. On the box:

   ```bash
   sudo apt install -y git
   git clone https://github.com/nickpearce95/SonSpotPlay.git
   cd SonSpotPlay
   sudo ./provision/install.sh --accept-soloist-terms --cloudflared
   ```

   Only pass `--accept-soloist-terms` once you have read Spotify's Soloist terms.
   Add `--spotconnect` only if you want the fallback engine (see below).
4. Set the room name (and, only if the speaker search doesn't work on your
   router, a speaker IP):

   ```bash
   sudo nano /etc/sonspotplay/sonspotplay.toml
   ```

5. Store the API key (it is read from stdin, so it stays out of shell history):

   ```bash
   sudo sonspotplay-set-api-key
   ```

6. Start everything:

   ```bash
   sudo systemctl restart sonspotplay-pulse soloist sonspotplay
   ```

7. Open Spotify, pick **Kitchen (bridge)** from the device list, and press play.
   Open `http://<box-ip>:8097/` on a phone or laptop for the player page.

The player page shows what's playing, with play/pause, skip and volume, plus the
bridge's health: Spotify connection, speaker, stream, days left on the Spotify
client and the last problem. The controls work only while Spotify has picked the
bridge. Volume appears only in `sync` mode, because in `fixed` mode it's set in
the Sonos app. Anyone on the home network can use the page, just as anyone there
can use the Sonos app.

Re-running `install.sh` after a `git pull` upgrades the code and units, and keeps
your config, key and consent.

### What `install.sh` changes on the box

- **Packages**: `python3-aiohttp`, `pulseaudio`, `lame` and `binutils`. No pip and
  no containers.
- **Service user** `sonspotplay`. All services are sandboxed and memory-capped.
- **Logs in RAM** (journald volatile, 32 MB), except the bridge's own small log in
  `/var/log/sonspotplay`. Also zram swap, and the hardware watchdog
  (reboots if the system hangs).
- **Unattended security updates**, rebooting at 04:30 only when needed. The
  `cloudflared` package is included, so remote access doesn't age out.
- **Network time** (`systemd-timesyncd`). The Soloist update waits for it, and
  refuses to download while the clock is obviously unset.
- **On a Wyse**: blacklists `dw_dmac` (it hangs reboots) and keeps GRUB on the
  removable EFI path.
- **SSH**: keys only, applied only once an `authorized_keys` file exists.
- **Safe code updates**: the new bridge code must import before it replaces the
  running copy, which is kept in `/opt/sonspotplay/sonspotplay.prev`. The config
  is checked before services restart.

## Remote access and monitoring

- **Cloudflare Tunnel + Access** for SSH and the status page, with nothing opened
  on the router. See [deploy/cloudflared/README.md](deploy/cloudflared/README.md).
- **Health check** every 5 minutes (`sonspotplay-health`). It checks that:
  - the bridge and Soloist are connected;
  - the build has more than 14 days left, and updates aren't failing repeatedly;
  - the speakers answered in the last 15 minutes;
  - the disk isn't nearly full and the clock is synced.

  The bridge's last error is included in the report. Put a
  [healthchecks.io](https://healthchecks.io) ping URL in
  `/etc/sonspotplay/health.env` (root-only) as `HC_URL=https://...` to get an
  email when it fails or goes quiet.

## Day-to-day commands

```
sonspotplay-switch status                   # what's running
journalctl -u sonspotplay -u soloist -f     # live logs
curl -s localhost:8097/diagnostics.txt      # settings, speakers, recent events
sudo sonspotplay-report                     # everything in one file to copy off
curl -s localhost:8097/status.json          # bridge state as JSON
sudo soloist-update status                  # Soloist version / days left
sudo soloist-update force                   # fetch the latest build now
sudo soloist-update rollback                # back to the previous build
sudo sonspotplay-switch spotconnect         # fallback engine (see below)
sudo sonspotplay-switch soloist             # back to the main route
```

## Fallback: SpotConnect

If Soloist breaks (an expired build Spotify hasn't replaced, an API key problem),
`sonspotplay-switch spotconnect` swaps to
[SpotConnect](https://github.com/philippe44/SpotConnect)'s `spotupnp`. It is a
community Spotify Connect to UPnP bridge, installed by `--spotconnect` (or later
with `sudo spotconnect-install`) but left disabled. The installer prints the
download's SHA-256; pass it on later installs (`sudo spotconnect-install 0.21.4
<sha256>`) and a changed release file is refused. It uses an unofficial client that Spotify sometimes refuses, so treat
it as a stopgap. On first run it writes `/var/lib/spotconnect/spotupnp.xml`;
edit that file to enable only the room you want.

## Configuration

See [deploy/config/sonspotplay.toml.example](deploy/config/sonspotplay.toml.example).
The settings you might change:

| Setting | Meaning |
|---|---|
| `bridge.device_name` | Name in Spotify's device list |
| `sonos.room` | Sonos room name (stereo pairs and groups are handled) |
| `sonos.seed_hosts` | Optional speaker IP(s), for routers that block the speaker search |
| `sonos.volume_mode` | `sync` (slider controls the Sonos volume) or `fixed` |
| `sonos.max_volume` | Sonos volume that Spotify 100% maps to |
| `audio.bitrate_kbps` | MP3 bitrate (320 default) |
| `bridge.log_level` | `INFO`, or `DEBUG` to add every speaker call and Soloist event to the journal |
| `bridge.log_file` | Log kept across reboots (`/var/log/sonspotplay/bridge.log`); `""` turns it off |
| `bridge.allowed_hosts` | Extra names the player page may be opened by (see below) |

Check the file after editing it:

```bash
sudo PYTHONPATH=/opt/sonspotplay python3 -P -m sonspotplay --check-config
```

The installer runs the same check and won't restart anything if it fails. A
mistake that slips through (say a speaker IP in quotes but not in a list) stops
the bridge with a clear message in `journalctl -u sonspotplay`.

### Opening the player page

Open it by the box's IP address (`http://192.168.1.20:8097/`), by a one-word name
(`http://sonspotplay:8097/`), or by a name ending in `.local`, `.lan`, `.home`,
`.internal` or `.home.arpa`. Other names are refused with a 421 error. That
stops a website from reaching the bridge through a DNS trick ("DNS rebinding").
If your router gives the box another kind of name, add it to
`bridge.allowed_hosts`.

### Finding the speakers

With `seed_hosts` empty, the bridge searches the network for Sonos speakers
(SSDP, the standard UPnP search), asks one of them for the house
layout and finds the room in it. It remembers every speaker it saw, so one
changing address doesn't lose the room. If none answer, it searches again, at
most once a minute.

Some mesh routers don't pass that search between access points. If the log says
`Speaker search found nothing`, give the speaker a reserved address on the
router and list it in `seed_hosts`. One is enough; two or three is safer.

**SonosNet** (one Sonos product wired to the router, the rest meshing off it) works
the same way. The wired product bridges SonosNet onto your network, so every
speaker still gets an address from the router, answers the search and fetches the
stream over plain HTTP, wherever it sits. Plug the box into the router or the same
switch as the wired Sonos product. If speakers drop out or vanish from the Sonos
app, the usual SonosNet causes apply (a second wired Sonos product causing a loop,
or a router filtering multicast), and `seed_hosts` keeps the bridge working
while you fix it. Turning SonosNet off in the Sonos app (Settings, Networks)
needs no change here.

## Troubleshooting

The bridge logs to three places:

- **The journal** (`journalctl -u sonspotplay -u soloist`): everything, but held
  in RAM, so it's lost at a reboot or power cut.
- **`/var/log/sonspotplay/bridge.log`**: the same events from `INFO` up, kept
  across reboots, rotated at 1 MB (five files at most).
- **`http://<box-ip>:8097/diagnostics.txt`**, linked from the player page:
  settings, status, every speaker with its firmware version, and the last 400
  events. Someone at the house can open it and send it on.

For a full picture, run `sudo sonspotplay-report` on the box. It writes one file
with all of the above, the Soloist and system logs, kernel warnings (network
link drops), and whether each speaker answers from the box. The Soloist API key
is redacted if it appears anywhere.

What to look for:

| Problem | Log lines |
|---|---|
| Room silent when grouped | `Kitchen is grouped: …` lists the rooms with the leader first and each one's firmware. `Speaker … connected to stream` says which speaker fetched the stream. Only the group leader fetches it, and passes it on to the others. |
| Spotify drops the bridge | `Soloist connection closed after …`, `Soloist sign-in: NOT signed in`, `Spotify device change`, `Stopping: Spotify picked another device` |
| Wi-Fi trouble | `Slow reply: … took 3.1s`, `Speakers answering again after N failed call(s)`, `restarted or reconnected (boot count …)`, `Sonos lists vanished speakers`, `Speaker … fell behind` |
| Speaker moved address | `Speaker … changed IP`, `Speaker search found …` |
| Someone took over the speaker | `Speaker state …, on another source (…)` and `switched to another source; releasing Spotify`, or `Kitchen joined …'s group; releasing Spotify` |
| Music stops on its own | `no audio from Soloist`, `Encoder: …`, `speaker stopped unexpectedly; restarting stream`, `speaker lost our stream`, `group coordinator moved to …`, `too many restarts`, `giving up starting the stream` |
| Page controls do nothing | `Page control next from …: refused (Spotify hasn't picked the bridge)`, `Blocked /api/control/…` |

While playing, the bridge also logs one `Streaming …` line every 5 minutes:
who's listening, how much they've fetched, and when audio last arrived.

## Limits

- **Delay**: Sonos buffers radio streams, so play, skip and seek take about 2–4 s
  to be heard. Pause is quicker because the speaker is stopped directly.
- **Rooms**: one room per box as written. A second room needs a second Soloist
  instance and its own config.
- **Untested on hardware**: so far this has run only against the automated tests.
  - Real Soloist, real Sonos speakers and PulseAudio still need a trial on the
    actual box.
  - Unconfirmed: whether `soloist setup-api-key` honours `--data-dir`. This setup
    passes the key on the command line instead, so it is visible in `/proc` to
    local users.
- **Accepted risks for now** (hardening that needs a test on the real box):
  - The bridge and Soloist run as the same user, so a flaw in the bridge's web
    server would expose the API key and Spotify session.
  - The tunnel token: current cloudflared (2026.12) keeps it in a root-only file
    (`/etc/cloudflared/token`). Older releases put it in the unit file, which any
    local user can read; check with `systemctl cat cloudflared`.
  - The systemd units could be sandboxed further (`systemd-analyze security`).
  - There is no software watchdog for a hung bridge, although it does exit, and
    get restarted, if one of its background tasks dies.

## Development

```bash
uv venv && uv pip install aiohttp pytest
.venv/bin/python -m pytest -q
```

The tests cover:

- **Bridge state machine**, with fakes.
- **Protocols**: UPnP/SOAP and topology parsing, plus the Soloist WebSocket
  client against a local server.
- **Audio path**: ICY framing, and the real FIFO → lame → HTTP path.
- **Tools**: the updater (version parsing, ELF checks, rollback) and the health
  rules.
- **End-to-end**: a fake Soloist and a fake speaker that fetches the stream like
  a Play:1.

The audio tests need `lame` installed.

To work on the player page without the box, run the preview. It serves the real
page from a fake bridge with sample tracks:

```bash
.venv/bin/python dev/ui_preview.py        # http://127.0.0.1:8099/
```

Switch states with `/dev/scenario/<name>`: `playing`, `idle`, `offline-spotify`
or `trouble`.
