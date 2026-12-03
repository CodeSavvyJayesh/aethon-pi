#!/usr/bin/env bash
# Makes the Pi fully standalone: everything starts by itself on power-on.
#   bash finish_setup.sh
set -uo pipefail
say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
ok()  { printf '   \033[1;32m[ok]\033[0m %s\n' "$*"; }
bad() { printf '   \033[1;31m[--]\033[0m %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] && { echo "Run as your normal user, not with sudo."; exit 1; }

say "1/6  Keep user services running without a login"
sudo loginctl enable-linger "$USER" && ok "linger on"

say "2/6  Bluetooth on at boot"
sudo rfkill unblock bluetooth || true
sudo sed -i 's/^#\?AutoEnable=.*/AutoEnable=true/' /etc/bluetooth/main.conf || true
sudo systemctl enable --now bluetooth >/dev/null 2>&1 && ok "bluetooth service enabled"
bluetoothctl power on >/dev/null 2>&1 || true
MAC="$(grep -E '^BT_SPEAKER_MAC=' "$HOME/.config/aethon/aethon.env" 2>/dev/null | cut -d= -f2 | tr -d '"')"
if [ -n "$MAC" ]; then
  bluetoothctl trust "$MAC" >/dev/null 2>&1
  ok "speaker $MAC trusted (Aethon reconnects it by itself)"
else
  bad "no speaker saved in settings"
fi

say "3/6  Audio services"
systemctl --user enable --now pipewire pipewire-pulse wireplumber >/dev/null 2>&1
for s in pipewire pipewire-pulse wireplumber; do
  systemctl --user is-active --quiet "$s" && ok "$s" || bad "$s not running"
done

say "4/6  Spotify speaker (librespot)"
if [ -f "$HOME/.config/systemd/user/librespot.service" ]; then
  systemctl --user enable --now librespot >/dev/null 2>&1
  systemctl --user is-active --quiet librespot && ok "librespot" || bad "librespot not running"
else
  bad "librespot user service missing (run: bash spotify_fix.sh)"
fi

say "5/6  Aethon itself"
systemctl --user enable --now aethon >/dev/null 2>&1
sleep 6
systemctl --user is-active --quiet aethon && ok "aethon running" || bad "aethon not running"
journalctl --user -u aethon -n 12 --no-pager | sed 's/^/   /'

say "6/6  What is linked"
[ -f "$HOME/.config/aethon/aethon.env" ] && grep -q '^GEMINI_API_KEY=A' "$HOME/.config/aethon/aethon.env" && ok "Gemini key" || bad "Gemini key missing"
[ -f "$HOME/.config/aethon/phone.json" ] && ok "phone linked (calls / WhatsApp)" || bad "phone not linked (--phone-pair)"
[ -f "$HOME/.config/aethon/spotify.json" ] && ok "Spotify linked (voice music)" || bad "Spotify not linked (--spotify-login, needs the laptop once)"

cat <<MSG

Ab Pi khud chalega. Power on karo, speaker on rakho, ek minute me teen chime
bajengi - matlab Aethon ready hai. Laptop ki zarurat nahi.

Test: power cable nikaal ke wapas lagao, 1-2 minute ruko, fir bolo "Hey Jarvis".

Kabhi dekhna ho (laptop se, optional):
  systemctl --user status aethon
  journalctl --user -u aethon -f
MSG
