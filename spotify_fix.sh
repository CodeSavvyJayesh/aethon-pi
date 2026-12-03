#!/usr/bin/env bash
# Runs librespot inside YOUR user session, so it can use the Bluetooth speaker.
# The raspotify system service can't reach it, which is why playback keeps pausing.
#   bash spotify_fix.sh            -> uses device name "Aethon"
#   bash spotify_fix.sh MyName     -> different name
set -euo pipefail
NAME="${1:-Aethon}"
say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
[ "$(id -u)" -eq 0 ] && { echo "Run as your normal user, not with sudo."; exit 1; }

BIN="$(command -v librespot || echo /usr/bin/librespot)"
[ -x "$BIN" ] || { echo "librespot not found. Run: bash spotify_setup.sh first"; exit 1; }

say "1/5  Stopping the system-wide raspotify service"
sudo systemctl disable --now raspotify 2>/dev/null || true

say "2/5  Checking which audio backends this librespot has"
BACKENDS="$("$BIN" --backend '?' 2>&1 || true)"
echo "$BACKENDS"
if echo "$BACKENDS" | grep -qi pulseaudio; then BACKEND=pulseaudio; else BACKEND=alsa; fi
echo "using backend: $BACKEND"

say "3/5  Making sure the audio server is up"
systemctl --user start pipewire pipewire-pulse wireplumber 2>/dev/null || true
sleep 2
pactl info | head -3 || true

say "4/5  Creating the user service"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/librespot.service" <<UNIT
[Unit]
Description=librespot (Spotify Connect) for $NAME
After=pipewire-pulse.service wireplumber.service network-online.target
Wants=pipewire-pulse.service wireplumber.service

[Service]
Type=simple
ExecStart=$BIN --name "$NAME" --bitrate 320 --backend $BACKEND --initial-volume 60 --device-type speaker --disable-audio-cache
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now librespot
sleep 4

say "5/5  Status"
systemctl --user is-active librespot && echo "librespot running as $USER"
journalctl --user -u librespot -n 15 --no-pager

cat <<MSG

Ab phone me Spotify kholo -> koi gaana chalao -> "Connect to a device" -> "$NAME".
Awaaz Bluetooth speaker se aani chahiye, aur pause nahi hona chahiye.

Live log dekhna ho to:  journalctl --user -u librespot -f
MSG
