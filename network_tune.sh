#!/usr/bin/env bash
# Smoother audio on a Pi 4 without an Ethernet cable.
#   bash network_tune.sh              -> tune only
#   bash network_tune.sh "WIFI5G" "PASS"  -> also move the Pi to your 5 GHz WiFi
set -uo pipefail
say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

say "1/4  Which band is the Pi on now"
iw dev wlan0 link | grep -E "SSID|freq|signal" || true
FREQ=$(iw dev wlan0 link | awk '/freq:/ {print $2}')
case "$FREQ" in
  2*) echo "   -> 2.4 GHz. This is the band Bluetooth also uses, so audio stutters." ;;
  5*) echo "   -> 5 GHz. Good, Bluetooth gets the 2.4 GHz band to itself." ;;
esac

say "2/4  Turning WiFi power saving off (it causes latency spikes)"
sudo iw dev wlan0 set power_save off 2>/dev/null && echo "   off for now"
CON=$(nmcli -t -f NAME,DEVICE connection show --active | awk -F: '$2=="wlan0"{print $1}' | head -1)
if [ -n "$CON" ]; then
  sudo nmcli connection modify "$CON" wifi.powersave 2 && echo "   off permanently for '$CON'"
fi

say "3/4  Move to 5 GHz (only if you passed a name and password)"
if [ $# -ge 2 ]; then
  sudo nmcli device wifi connect "$1" password "$2" && echo "   connected to $1"
  sleep 3
  iw dev wlan0 link | grep -E "SSID|freq" || true
else
  echo "   skipped. To do it: bash network_tune.sh \"MyWiFi_5G\" \"password\""
fi

say "4/4  Quick network check"
ping -c 10 -q 8.8.8.8 | tail -2

cat <<MSG

Aur do cheezein jo bahut farak daalti hain:
  * Mic ko Pi ke KAALE (USB 2.0) port me lagao, neele (USB 3.0) me nahi.
    USB 3 ports 2.4 GHz me shor karte hain aur Bluetooth kharab karte hain.
  * Speaker ko Pi se 1-3 meter ke andar rakho, beech me deewar na ho.

Uske baad: systemctl --user restart aethon
MSG
