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
- **Someone picks another source in the Sonos app**: the bridge releases the
  Spotify session. **Pause on the speaker**: Spotify is paused too.
- **Volume** (`sync` mode): the Spotify slider and the Sonos volume follow each
  other. PulseAudio cancels Soloist's own attenuation exactly, so audio reaches the
  speaker at full resolution and the speaker does the turning down.
- **Stereo pairs and groups**: the room's coordinator is looked up from the Sonos
  topology, and re-checked every 5 minutes.
- **Self-healing**: the stream restarts if the speaker drops it, the encoder dies,
  or audio stalls (bounded, then it pauses Spotify and records the error).

Soloist builds **expire 90 days** after their build date. `soloist-update` keeps a
fresh one installed. It checks daily, replaces the build when fewer than 21 days
are left or Spotify publishes a newer one, and keeps the previous build for
rollback. It validates every download first: Spotify's CDN only, ELF type, an
AVX-instruction check on CPUs without AVX, and a successful `--version` run as
the unprivileged service user.

Behaviour notes taken from [Music Assistant](https://github.com/music-assistant/server)'s
Soloist integration (Apache-2.0): the WebSocket protocol, starting on
`buffering`, and the volume compensation. The code here is a separate,
much smaller implementation.

## What you need

- A **Spotify Premium** account for the person who will create the API key.
- A **Spotify developer API key** for Soloist. See Spotify's Soloist documentation
  for how to create one. Treat it like a password.
- A Linux box on the same LAN as the speakers, wired if possible.
- A DHCP reservation on the router for the box and for at least one speaker.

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
   sudo ./provision/install.sh --accept-soloist-terms --cloudflared --spotconnect
   ```

   Only pass `--accept-soloist-terms` once you have read Spotify's Soloist terms.
4. Set the room and a speaker IP:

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
   Check `http://<box-ip>:8097/` for the status page.

Re-running `install.sh` after a `git pull` upgrades the code and units, and keeps
your config, key and consent.

### What `install.sh` changes on the box

- **Packages**: `python3-aiohttp`, `pulseaudio`, `lame` and `binutils`. No pip and
  no containers.
- **Service user** `sonspotplay`. All services are sandboxed and memory-capped.
- **Logs in RAM** (journald volatile, 32 MB), zram swap, and the hardware watchdog
  (reboots if the system hangs).
- **Unattended security updates**, rebooting at 04:30 only when needed.
- **On a Wyse**: blacklists `dw_dmac` (it hangs reboots) and keeps GRUB on the
  removable EFI path.
- **SSH**: keys only, applied only once an `authorized_keys` file exists.

## Remote access and monitoring

- **Cloudflare Tunnel + Access** for SSH and the status page, with nothing opened
  on the router. See [deploy/cloudflared/README.md](deploy/cloudflared/README.md).
- **Health check** every 5 minutes (`sonspotplay-health`). It checks that the
  bridge and Soloist are connected, that the build has more than 14 days left, and
  that the speakers answered in the last 15 minutes. Put a
  [healthchecks.io](https://healthchecks.io) ping URL in
  `/etc/sonspotplay/health.env` as `HC_URL=...` to get an email when it fails or
  goes quiet.

## Day-to-day commands

```
sonspotplay-switch status                   # what's running
journalctl -u sonspotplay -u soloist -f     # live logs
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
community Spotify Connect to UPnP bridge, installed by `--spotconnect` but left
disabled. It uses an unofficial client that Spotify sometimes refuses, so treat
it as a stopgap. On first run it writes `/var/lib/spotconnect/spotupnp.xml`;
edit that file to enable only the room you want.

## Configuration

See [deploy/config/sonspotplay.toml.example](deploy/config/sonspotplay.toml.example).
The settings you might change:

| Setting | Meaning |
|---|---|
| `bridge.device_name` | Name in Spotify's device list |
| `sonos.room` | Sonos room name (stereo pairs and groups are handled) |
| `sonos.seed_hosts` | Any speaker IP(s), used to discover the room |
| `sonos.volume_mode` | `sync` (slider controls the Sonos volume) or `fixed` |
| `sonos.max_volume` | Sonos volume that Spotify 100% maps to |
| `audio.bitrate_kbps` | MP3 bitrate (320 default) |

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
