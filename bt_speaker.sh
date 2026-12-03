#!/usr/bin/env bash
# Bluetooth speaker helper
#   ./bt_speaker.sh scan            put the speaker in pairing mode first
#   ./bt_speaker.sh pair  MAC       pair + trust + connect + save to settings
#   ./bt_speaker.sh connect         reconnect the saved speaker
#   ./bt_speaker.sh status
set -uo pipefail
ENV_FILE="$HOME/.config/aethon/aethon.env"
saved_mac() { grep -E '^BT_SPEAKER_MAC=' "$ENV_FILE" 2>/dev/null | cut -d= -f2 | tr -d '"' ; }

default_sink() {
  sleep 2
  local sink
  sink=$(pactl list short sinks 2>/dev/null | awk '$2 ~ /^bluez/ {print $2; exit}')
  if [ -n "$sink" ]; then pactl set-default-sink "$sink" && echo "audio output -> $sink"
  else echo "no Bluetooth audio output yet – try: systemctl --user restart pipewire pipewire-pulse wireplumber"; fi
}

case "${1:-}" in
  scan)
    bluetoothctl power on >/dev/null
    echo "Scanning 20 s… (speaker must be in pairing mode, usually hold the BT button)"
    bluetoothctl --timeout 20 scan on >/dev/null
    bluetoothctl devices
    echo; echo "Now run: ./bt_speaker.sh pair <MAC from the list above>"
    ;;
  pair)
    MAC="${2:?usage: ./bt_speaker.sh pair XX:XX:XX:XX:XX:XX}"
    MAC="${MAC^^}"
    bluetoothctl power on >/dev/null
    bluetoothctl pairable on >/dev/null
    echo "Put the speaker in pairing mode now. Searching (max 30 s)…"
    # keep discovery running in the background while we pair, otherwise
    # BlueZ forgets the speaker and says "not available"
    bluetoothctl --timeout 40 scan on >/dev/null 2>&1 &
    SCAN=$!
    for _ in $(seq 1 30); do
      bluetoothctl devices | grep -qi "$MAC" && break
      sleep 1
    done
    bluetoothctl pair "$MAC"
    bluetoothctl trust "$MAC"
    for _ in 1 2 3; do
      bluetoothctl connect "$MAC" && break
      sleep 3
    done
    kill "$SCAN" 2>/dev/null
    if ! bluetoothctl info "$MAC" | grep -q "Connected: yes"; then
      echo "NOT connected. Check the speaker is on and in pairing mode, then run this again."
      exit 1
    fi
    if [ -f "$ENV_FILE" ]; then
      if grep -q '^BT_SPEAKER_MAC=' "$ENV_FILE"; then sed -i "s/^BT_SPEAKER_MAC=.*/BT_SPEAKER_MAC=$MAC/" "$ENV_FILE"
      else echo "BT_SPEAKER_MAC=$MAC" >> "$ENV_FILE"; fi
      echo "saved to $ENV_FILE"
    fi
    default_sink
    ;;
  connect)
    MAC="$(saved_mac)"; [ -z "$MAC" ] && { echo "no speaker saved – run pair first"; exit 1; }
    bluetoothctl connect "$MAC"
    bluetoothctl info "$MAC" | grep -q "Connected: yes" || { echo "NOT connected – is the speaker on?"; exit 1; }
    default_sink
    ;;
  status)
    MAC="$(saved_mac)"
    echo "saved speaker: ${MAC:-none}"
    [ -n "$MAC" ] && bluetoothctl info "$MAC" | grep -E 'Name|Connected|Trusted'
    echo; echo "audio outputs:"; pactl list short sinks 2>/dev/null || echo "(pipewire not running)"
    echo "default: $(pactl get-default-sink 2>/dev/null)"
    ;;
  *) sed -n '2,6p' "$0" ;;
esac
