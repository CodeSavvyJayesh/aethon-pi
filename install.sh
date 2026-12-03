#!/usr/bin/env bash
# AETHON Pi installer – run once:  bash install.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
CONF_DIR="$HOME/.config/aethon"
ENV_FILE="$CONF_DIR/aethon.env"

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user (not with sudo). It asks for sudo itself."; exit 1
fi

say "1/6  System packages (audio, Bluetooth, Python)"
sudo apt-get update
sudo apt-get install -y \
  python3-venv python3-pip python3-dev \
  libportaudio2 portaudio19-dev alsa-utils \
  pipewire pipewire-pulse pipewire-alsa wireplumber libspa-0.2-bluetooth pulseaudio-utils \
  bluez adb avahi-utils

say "2/6  Audio server + keep it running without a login screen"
sudo usermod -aG audio,bluetooth "$USER" || true
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload || true
systemctl --user enable --now pipewire pipewire-pulse wireplumber || true
sudo systemctl enable --now bluetooth
sudo rfkill unblock bluetooth || true
sudo sed -i 's/^#\?AutoEnable=.*/AutoEnable=true/' /etc/bluetooth/main.conf || true
bluetoothctl power on || true
# Headless Pi: WirePlumber only enables Bluetooth audio for a logged-in screen
# session by default. Turn that off so the speaker works over SSH / as a service.
mkdir -p "$HOME/.config/wireplumber/wireplumber.conf.d"
cat > "$HOME/.config/wireplumber/wireplumber.conf.d/80-headless-bluetooth.conf" <<'WP'
wireplumber.profiles = {
  main = {
    monitor.bluez.seat-monitoring = disabled
  }
}
WP
systemctl --user restart pipewire pipewire-pulse wireplumber || true

say "3/6  Python environment"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip wheel
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"
"$APP_DIR/.venv/bin/pip" install --no-deps "openwakeword>=0.6.0"

say "4/6  Wake word models"
"$APP_DIR/.venv/bin/python" - <<'PY'
import openwakeword
openwakeword.utils.download_models(model_names=["hey_jarvis"])
print("wake word models ready")
PY

say "5/6  Settings file"
mkdir -p "$CONF_DIR"
if [ ! -f "$ENV_FILE" ]; then
  cp "$APP_DIR/aethon.env.example" "$ENV_FILE"
  echo "created $ENV_FILE"
else
  echo "kept existing $ENV_FILE"
fi
chmod 600 "$ENV_FILE"

say "6/6  Background service (not started yet)"
mkdir -p "$HOME/.config/systemd/user"
sed "s#__APP_DIR__#$APP_DIR#g" "$APP_DIR/aethon.service" > "$HOME/.config/systemd/user/aethon.service"
systemctl --user daemon-reload
chmod +x "$APP_DIR/bt_speaker.sh" "$APP_DIR/aethon_pi.py"

cat <<MSG

Done. Next:
  1. nano $ENV_FILE        -> paste your GEMINI_API_KEY
  2. ./bt_speaker.sh scan   -> find your speaker, then ./bt_speaker.sh pair <MAC>
  3. .venv/bin/python aethon_pi.py --test-speaker
  4. .venv/bin/python aethon_pi.py --test-mic
  5. .venv/bin/python aethon_pi.py           (say "Hey Jarvis")
  6. systemctl --user enable --now aethon   (start on every boot)
  7. Phone calls/messages: see "Phone" in README.md

If audio commands fail right now, reboot once (sudo reboot) – the new groups
and audio services start cleanly after a reboot.
MSG
