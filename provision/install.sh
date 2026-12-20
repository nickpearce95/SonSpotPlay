#!/bin/sh
# SonSpotPlay installer for Debian 13 (trixie) on a Dell Wyse 3040 or any x86_64 box.
# Run from a clone of the repo:  sudo ./provision/install.sh [options]
#
#   --accept-soloist-terms   record that you have read Spotify's Soloist terms
#                            (required before the Soloist binary can be downloaded)
#   --cloudflared            also install cloudflared from Cloudflare's apt repo
#   --spotconnect            also install the SpotConnect fallback (left disabled)
#   --no-system-tweaks       skip journald/zram/watchdog/unattended-upgrades/ssh changes
#
# Safe to re-run: it upgrades code and units and keeps your config, key and consent.
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd)
ACCEPT_TERMS=0
WITH_CLOUDFLARED=0
WITH_SPOTCONNECT=0
SYSTEM_TWEAKS=1
for arg in "$@"; do
    case "$arg" in
        --accept-soloist-terms) ACCEPT_TERMS=1 ;;
        --cloudflared) WITH_CLOUDFLARED=1 ;;
        --spotconnect) WITH_SPOTCONNECT=1 ;;
        --no-system-tweaks) SYSTEM_TWEAKS=0 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
[ "$(uname -m)" = "x86_64" ] || echo "warning: not x86_64; Soloist also ships arm64 builds" >&2
step() { printf '\n==> %s\n' "$*"; }

step "Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends \
    python3 python3-aiohttp pulseaudio pulseaudio-utils lame binutils \
    curl ca-certificates unattended-upgrades zram-tools openssh-server systemd-timesyncd
# nobody logs in to a desktop here: stop per-user PulseAudio from ever starting
systemctl --global mask pulseaudio.service pulseaudio.socket >/dev/null 2>&1 || true

step "Service user"
if ! id sonspotplay >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/sonspotplay --shell /usr/sbin/nologin sonspotplay
fi
install -d -o sonspotplay -g sonspotplay -m 0750 /var/lib/sonspotplay

step "Code and tools"
install -d -m 0755 /opt/sonspotplay
# stage the new code and check it imports before replacing what's running; the old
# copy stays as sonspotplay.prev for a one-line rollback
STAGE=/opt/sonspotplay/.staging
rm -rf "$STAGE"
install -d -m 0755 "$STAGE"
cp -R "$REPO/sonspotplay" "$STAGE/"
find "$STAGE" -name '__pycache__' -prune -exec rm -rf {} +
if ! PYTHONPATH="$STAGE" python3 -P -c 'import sonspotplay.__main__'; then
    rm -rf "$STAGE"
    echo "The new bridge code doesn't import; nothing was changed." >&2
    exit 1
fi
if [ -d /opt/sonspotplay/sonspotplay ]; then
    rm -rf /opt/sonspotplay/sonspotplay.prev
    mv /opt/sonspotplay/sonspotplay /opt/sonspotplay/sonspotplay.prev
fi
mv "$STAGE/sonspotplay" /opt/sonspotplay/sonspotplay
rmdir "$STAGE"
chmod -R a+rX,go-w /opt/sonspotplay
for tool in soloist-update soloist-run sonspotplay-health sonspotplay-switch \
            spotconnect-install sonspotplay-set-api-key sonspotplay-report; do
    install -m 0755 "$REPO/tools/$tool" /usr/local/bin/$tool
done

step "Configuration"
install -d -m 0755 /etc/sonspotplay /etc/sonspotplay/pulse
install -m 0644 "$REPO/deploy/pulse/sonspotplay.pa" /etc/sonspotplay/pulse/sonspotplay.pa
if [ ! -f /etc/sonspotplay/sonspotplay.toml ]; then
    install -m 0644 "$REPO/deploy/config/sonspotplay.toml.example" /etc/sonspotplay/sonspotplay.toml
    NEED_CONFIG=1
else
    NEED_CONFIG=0
fi
[ -f /etc/sonspotplay/health.env ] || printf '# HC_URL=https://hc-ping.com/<uuid>\n' > /etc/sonspotplay/health.env
# the ping URL is a secret (anyone with it can fake an "all fine"); the health unit
# gets it through LoadCredential=, so only root needs to read the file
chmod 0600 /etc/sonspotplay/health.env

if [ "$ACCEPT_TERMS" -eq 1 ]; then
    date -u +"accepted %Y-%m-%dT%H:%M:%SZ" > /etc/sonspotplay/soloist-consent
fi
if [ ! -f /etc/sonspotplay/soloist-consent ]; then
    cat >&2 <<'EOF'

Soloist is Spotify's own binary, downloaded from Spotify's CDN under Spotify's
terms. Read them, then re-run with --accept-soloist-terms (or create
/etc/sonspotplay/soloist-consent yourself).
EOF
fi

step "systemd units"
install -m 0644 "$REPO/deploy/system/tmpfiles-sonspotplay.conf" /etc/tmpfiles.d/sonspotplay.conf
systemd-tmpfiles --create /etc/tmpfiles.d/sonspotplay.conf
for unit in "$REPO"/deploy/systemd/*.service "$REPO"/deploy/systemd/*.timer \
            "$REPO"/deploy/spotconnect/spotupnp.service; do
    install -m 0644 "$unit" /etc/systemd/system/
done
systemctl daemon-reload

if [ "$SYSTEM_TWEAKS" -eq 1 ]; then
    step "System tweaks (logs in RAM, zram, watchdog, auto-updates, Wyse fixes)"
    install -d /etc/systemd/journald.conf.d /etc/systemd/system.conf.d /etc/ssh/sshd_config.d
    install -m 0644 "$REPO/deploy/system/journald-sonspotplay.conf" /etc/systemd/journald.conf.d/sonspotplay.conf
    install -m 0644 "$REPO/deploy/system/watchdog-sonspotplay.conf" /etc/systemd/system.conf.d/sonspotplay-watchdog.conf
    install -m 0644 "$REPO/deploy/system/zramswap" /etc/default/zramswap
    install -m 0644 "$REPO/deploy/system/unattended-upgrades-sonspotplay.conf" /etc/apt/apt.conf.d/52sonspotplay
    systemctl restart systemd-journald
    systemctl enable --now zramswap.service >/dev/null 2>&1 || true
    systemctl enable --now unattended-upgrades.service >/dev/null 2>&1 || true

    if grep -qi "wyse" /sys/class/dmi/id/product_name 2>/dev/null; then
        install -m 0644 "$REPO/deploy/system/blacklist-dw-dmac.conf" /etc/modprobe.d/sonspotplay-dw-dmac.conf
        update-initramfs -u >/dev/null
        # keep GRUB updates writing the removable EFI path the Wyse firmware boots from
        echo "grub-efi-amd64 grub2/force_efi_extra_removable boolean true" | debconf-set-selections
        echo "Wyse detected: dw_dmac blacklisted, GRUB set to the removable EFI path."
        echo "Also set BIOS > Power Management > AC Recovery = Power On."
    fi

    # keys-only SSH, but only when someone can already log in with a key
    if ls /home/*/.ssh/authorized_keys >/dev/null 2>&1 && \
       [ -n "$(cat /home/*/.ssh/authorized_keys 2>/dev/null)" ]; then
        install -m 0644 "$REPO/deploy/system/sshd-sonspotplay.conf" /etc/ssh/sshd_config.d/50-sonspotplay.conf
        sshd -t && systemctl reload ssh
        echo "SSH: password logins disabled (key found)."
    else
        echo "SSH: no authorized_keys yet, leaving password login on. Add your key and re-run."
    fi
fi

if [ "$WITH_CLOUDFLARED" -eq 1 ]; then
    step "cloudflared"
    install -d -m 0755 /usr/share/keyrings
    curl -fsSL --proto '=https' https://pkg.cloudflare.com/cloudflare-main.gpg \
        -o /usr/share/keyrings/cloudflare-main.gpg
    echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
        > /etc/apt/sources.list.d/cloudflared.list
    apt-get update -q && apt-get install -y -q cloudflared
    echo "Now run the tunnel install command from the Cloudflare dashboard (see deploy/cloudflared/README.md)."
fi

if [ "$WITH_SPOTCONNECT" -eq 1 ]; then
    step "SpotConnect fallback (installed, left disabled)"
    /usr/local/bin/spotconnect-install
fi

step "Soloist"
if [ -f /etc/sonspotplay/soloist-consent ]; then
    /usr/local/bin/soloist-update ensure && /usr/local/bin/soloist-update status || true
fi
if [ ! -s /etc/sonspotplay/soloist-api-key ]; then
    echo "No Soloist API key yet. Create one (see README), then: sudo sonspotplay-set-api-key"
fi

step "Check the config"
if ! PYTHONPATH=/opt/sonspotplay python3 -P -m sonspotplay --check-config \
        --config /etc/sonspotplay/sonspotplay.toml; then
    echo "Fix /etc/sonspotplay/sonspotplay.toml, then re-run this installer." >&2
    echo "The previous bridge code is in /opt/sonspotplay/sonspotplay.prev if needed." >&2
    exit 1
fi

step "Enable services"
systemctl enable sonspotplay-pulse.service soloist.service sonspotplay.service \
    soloist-update.timer sonspotplay-health.timer >/dev/null
if [ "$NEED_CONFIG" -eq 1 ]; then
    echo "Edit /etc/sonspotplay/sonspotplay.toml (room name), then:"
    echo "  sudo systemctl restart sonspotplay-pulse soloist sonspotplay"
else
    systemctl restart sonspotplay-pulse.service soloist.service sonspotplay.service
fi
systemctl start soloist-update.timer sonspotplay-health.timer
echo
/usr/local/bin/sonspotplay-switch status
if [ -d /opt/sonspotplay/sonspotplay.prev ]; then
    echo "To undo this code update: sudo sh -c 'rm -rf /opt/sonspotplay/sonspotplay && mv /opt/sonspotplay/sonspotplay.prev /opt/sonspotplay/sonspotplay && systemctl restart sonspotplay'"
fi
echo "Done."
