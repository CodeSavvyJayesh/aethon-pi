#!/usr/bin/env bash
# Turns the Pi into a Spotify Connect speaker called "Aethon" (needs Premium).
# Run once:  bash spotify_setup.sh
set -euo pipefail
NAME="${1:-Aethon}"
say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

[ "$(id -u)" -eq 0 ] && { echo "Run as your normal user, not with sudo."; exit 1; }

say "1/4  Installing raspotify (librespot)"
sudo apt-get install -y curl >/dev/null
curl -sSL https://dtcooper.github.io/raspotify/install.sh | sudo sh

say "2/4  Settings: device name, Bluetooth output, good bitrate"
sudo tee /etc/raspotify/conf >/dev/null <<CONF
LIBRESPOT_NAME="$NAME"
LIBRESPOT_BACKEND="pulseaudio"
LIBRESPOT_BITRATE="320"
LIBRESPOT_INITIAL_VOLUME="60"
LIBRESPOT_DEVICE_TYPE="speaker"
LIBRESPOT_DISABLE_AUDIO_CACHE=
CONF

say "3/4  Run it as $USER so it can use the Bluetooth speaker"
sudo mkdir -p /etc/systemd/system/raspotify.service.d
sudo tee /etc/systemd/system/raspotify.service.d/aethon.conf >/dev/null <<OVR
[Service]
User=$USER
Group=$USER
Environment=XDG_RUNTIME_DIR=/run/user/$(id -u)
Environment=PULSE_SERVER=unix:/run/user/$(id -u)/pulse/native

# Debian ka raspotify unit bahut sakht sandbox me chalta hai - wo ALSA ke liye
# theek hai, par hum PipeWire ke pulse socket pe bhej rahe hai aur wo in teen
# cheezon ki wajah se nahi dikhta:
#   PrivateUsers  - UID badal deta hai, to socket "kisi aur ka" lagta hai
#   ProtectHome   - /home aur /run/user chhupa deta hai
#   ProtectSystem - baaki sab read-only kar deta hai
# Inke bina librespot "PulseAudioSink Connection refused" de kar mar jaata hai,
# systemd use 10 s baad restart karta hai, aur Spotify me device aata-jaata
# rehta hai. Gaana chalta hua dikhta hai par sunai kuch nahi deta.
PrivateUsers=false
ProtectHome=false
ProtectSystem=false
PrivateTmp=false
OVR

# raspotify system service hai, PipeWire user service. Bina lingering ke
# /run/user/<uid> sirf tab banta hai jab aap SSH se ghuse ho - boot pe nahi.
# Isliye reboot ke baad music chup ho jaata. (systemd unit me "Linger=yes"
# likhna bekaar hai, wo valid directive hi nahi hai - loginctl hi karta hai.)
sudo loginctl enable-linger "$USER"

sudo systemctl daemon-reload
sudo systemctl enable --now raspotify
sleep 3
systemctl is-active raspotify && echo "raspotify running"

say "4/4  Done"
cat <<MSG

Next, one time only:
  1. Phone aur Pi ek hi WiFi pe rakho.
  2. Phone me Spotify kholo, kuch bhi play karo, fir "Connect to a device" me
     "$NAME" chuno. Gaana ab speaker pe bajega.
  3. Fir Pi pe Spotify login karo (README: Music section):
       .venv/bin/python aethon_pi.py --spotify-login <CLIENT_ID> <CLIENT_SECRET>
     aur test:
       .venv/bin/python aethon_pi.py --spotify-status
       .venv/bin/python aethon_pi.py --play "tum hi ho"

Log dekhna ho to: journalctl -u raspotify -n 30 --no-pager
MSG
