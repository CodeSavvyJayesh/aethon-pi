# AETHON Pi – smart speaker setup (from zero)

You say **"Hey Jarvis"** → chime → you ask anything → Aethon answers on your Bluetooth speaker → you can ask a follow-up without the wake word → after 8 quiet seconds it chimes and goes back to sleep.

"Hey Jarvis" is a ready-made wake word so everything works on day one. A custom **"Hey Aethon"** wake word can be trained later and dropped in (step 10).

---

## 0. What you need to buy / have

| Item | Notes |
|---|---|
| Raspberry Pi 5 (4 GB) or Pi 4 (2 GB+) | Either works. Pi 5 is snappier. |
| Official power supply | Pi 5: 27 W USB-C. Pi 4: 15 W USB-C. Cheap chargers cause random reboots. |
| microSD card 32 GB, A1/A2 class | SanDisk / Samsung. |
| USB microphone | Any small USB mic or USB conference mic. Avoid the ReSpeaker HAT – its driver breaks on new Pi kernels. |
| Bluetooth speaker | Any. |
| Case with heatsink / fan | Recommended, it runs 24/7. |
| On your laptop | microSD card reader, WiFi name + password, a Gemini API key from https://aistudio.google.com/apikey |

No monitor or keyboard needed for the Pi. You control it from your laptop over WiFi.

---

## 1. Flash the SD card (on your laptop)

1. Install **Raspberry Pi Imager**: https://www.raspberrypi.com/software/
2. Put the microSD card in your laptop, open Imager.
3. **Device** → your Pi model. **OS** → *Raspberry Pi OS (other)* → **Raspberry Pi OS Lite (64-bit)**. **Storage** → your SD card.
4. Click **Next** → **Edit settings** (customisation):
   - Hostname: `aethon`
   - Username: `aethon`, and a password you will remember
   - WiFi: your WiFi name + password, country `IN`
   - Locale: timezone `Asia/Kolkata`
   - **Services** tab → **Enable SSH** → *Use password authentication*
5. Save → Yes → wait for write + verify to finish.
6. Put the card in the Pi, plug in the power. Wait **2–3 minutes** for the first boot.

## 2. Connect to the Pi from your laptop

Open PowerShell on Windows:

```powershell
ssh aethon@aethon.local
```

Type `yes` the first time, then your password. You are now typing **on the Pi**.

If `aethon.local` does not work: open your WiFi router's page (usually http://192.168.1.1), find the device called `aethon`, and use its IP: `ssh aethon@192.168.1.xx`.

Update the Pi once:

```bash
sudo apt update && sudo apt full-upgrade -y && sudo reboot
```

Wait a minute, SSH in again.

## 3. Copy this folder to the Pi

From **PowerShell on your laptop** (not inside SSH), in the folder that contains `aethon-pi`:

```powershell
scp -r aethon-pi aethon@aethon.local:~/
```

## 4. Install everything

Back in the SSH window:

```bash
cd ~/aethon-pi
bash install.sh
sudo reboot
```

Takes 5–15 minutes. It installs audio + Bluetooth + Python packages, downloads the wake word, creates your settings file and the background service.

## 5. Add your API key

```bash
nano ~/.config/aethon/aethon.env
```

Paste your key after `GEMINI_API_KEY=` (right-click pastes in PowerShell). Save: `Ctrl+O`, `Enter`, exit: `Ctrl+X`.

The key only lives in this file on the Pi (only your user can read it). Never put it in the code or send it to anyone.

## 6. Pair the Bluetooth speaker

Put the speaker in pairing mode (usually hold its BT button until it blinks fast), then:

```bash
cd ~/aethon-pi
./bt_speaker.sh scan
```

Find your speaker's name in the list and copy its MAC (looks like `41:42:A1:B2:C3:D4`):

```bash
./bt_speaker.sh pair 41:42:A1:B2:C3:D4
./bt_speaker.sh status
```

Status should show `Connected: yes` and a `bluez_output...` default sink. The MAC is saved automatically, and Aethon reconnects the speaker by itself if it is switched off and on again.

## 7. Test sound in and out

```bash
cd ~/aethon-pi
.venv/bin/python aethon_pi.py --test-speaker     # you should hear two chimes
.venv/bin/python aethon_pi.py --test-mic         # talk for 4 s, it plays you back
```

`--test-mic` also prints your mic loudness. If talking shows less than ~800, lower `SPEECH_RMS` in the settings file.

Not working? `.venv/bin/python aethon_pi.py --list-devices` shows all devices; put the right one in `MIC_DEVICE=` / `SPEAKER_DEVICE=` in the settings file.

## 8. First real run

```bash
.venv/bin/python aethon_pi.py
```

Say **"Hey Jarvis"** → chime → "what's the weather in Mumbai today?" → answer on the speaker. Ask a follow-up straight away. Say "bye" or stay quiet 8 s → it sleeps. `Ctrl+C` to stop.

Handy: `--no-wake` (press Enter instead of wake word) and `-v` (detailed log).

## 9. Start automatically on every boot

```bash
systemctl --user enable --now aethon
```

Useful commands:

```bash
systemctl --user status aethon        # is it running?
journalctl --user -u aethon -f        # live log (Ctrl+C to exit)
systemctl --user restart aethon       # after changing settings
systemctl --user stop aethon          # stop it (e.g. to run tests)
```

Now unplug the Pi, plug it back in, turn the speaker on → in about a minute it is ready. No laptop needed.

## 10. Later: your own "Hey Aethon" wake word

1. Open the openWakeWord training notebook (Google Colab) from https://github.com/dscripka/openWakeWord ("Training New Models").
2. Enter the phrase `hey aethon`, run it (about an hour, free GPU). Download `hey_aethon.onnx`.
3. Copy it to the Pi: `scp hey_aethon.onnx aethon@aethon.local:~/aethon-pi/`
4. In settings: `WAKE_MODEL=/home/aethon/aethon-pi/hey_aethon.onnx`, then `systemctl --user restart aethon`.

---

## Settings you will actually touch (`~/.config/aethon/aethon.env`)

| Setting | What it does |
|---|---|
| `AETHON_VOICE` | `Charon` male Aethon, `Aoede` female Zyra |
| `WAKE_THRESHOLD` | lower = wakes more easily; raise if it wakes by itself |
| `FOLLOWUP_SECS` | quiet seconds before it goes back to sleep |
| `END_OF_SPEECH_MS` | pause length that means "I'm done talking" |
| `VOLUME` | 0.3 – 1.5 |
| `AETHON_SEARCH` | 1 = Google Search for news / weather / scores |
| `LOG_TRANSCRIPTS` | 1 = show what was said in the log (off by default for privacy) |

Restart after any change: `systemctl --user restart aethon`.

## Troubleshooting

| Problem | Fix |
|---|---|
| `ssh: Could not resolve hostname` | Use the IP from your router instead of `aethon.local`. |
| No sound | `./bt_speaker.sh status`. If not connected: `./bt_speaker.sh connect`. If connected but silent: `systemctl --user restart wireplumber` then restart aethon. |
| First word of every answer cut off | Normal for some BT speakers after sleep; Aethon keeps the stream open to prevent it. Keep the speaker's own auto-off disabled if it has one. |
| Wakes up by itself | `WAKE_THRESHOLD=0.65` |
| Does not hear "Hey Jarvis" | Speak clearly toward the mic, `WAKE_THRESHOLD=0.35`, check `--test-mic` loudness. |
| It hears its own voice / talks to itself | Move the mic away from the speaker (1 m+). Aethon already mutes the mic while speaking. |
| `no Gemini model worked` | Check the API key and internet. Model names change over time – put a current Live model first in `AETHON_MODELS`. |
| "I can't reach your phone" | Run `python3 phone.py --diag` – it now names the real cause (different network / port changed / not paired / waiting for Allow). Most often Android has given Wireless debugging a **new random port**: it does that every time the switch is toggled or the phone reboots. Aethon now finds the new port by itself over mDNS (needs `avahi-utils`) or by scanning; if it still can't, read the current "IP address & Port" off the Wireless debugging screen and pair again. |
| Want to interrupt a long answer | Say "Hey Jarvis" while it talks – it stops and listens. |

## Files

| File | Purpose |
|---|---|
| `aethon_pi.py` | the assistant |
| `install.sh` | one-time installer |
| `bt_speaker.sh` | pair / connect / status for the speaker |
| `aethon.env.example` | settings template (real settings live in `~/.config/aethon/aethon.env`) |
| `aethon.service` | background service template |
| `requirements.txt` | Python packages |

---

## Phone: calls, WhatsApp, SMS (optional)

The speaker controls **your Android phone** over WiFi (wireless ADB), exactly like the desktop app. No PC needed.

One-time setup:

1. On the Pi: `sudo apt install -y adb`
2. On the phone: Settings → About phone → tap **Build number** 7 times → Developer options → turn on **Wireless debugging**. Phone and Pi must be on the same WiFi.
3. Tap **Pair device with pairing code**. It shows `IP:PORT` and a 6-digit code. On the Pi:
   `.venv/bin/python aethon_pi.py --phone-pair 192.168.1.50:41234 123456`
4. Back on the Wireless debugging main screen, note **IP address & Port** (a different port). On the Pi:
   `.venv/bin/python aethon_pi.py --phone-connect 192.168.1.50:37891`
5. Test: `.venv/bin/python aethon_pi.py --phone-status` and `--phone-find Aai` (numbers are masked).
6. Add `DEFAULT_COUNTRY_CODE=91` to the settings file and restart Aethon.

Say: "Hey Jarvis, Aai ko call karo" → it asks "Aai ko call karun, Sir?" → "haan" → the phone rings out. Or: "Rahul ko WhatsApp karo ki main 10 minute me aa raha hoon" → it reads the message back → "haan" → sent.

Good to know:
- Every call and message needs your spoken "haan / yes" – this is enforced in code.
- The call happens on the phone; talk on the phone (or its speakerphone).
- WhatsApp / SMS sending taps the Send button on the phone, so the phone must be unlocked (or have no screen lock while at home).
- If the phone restarts, Wireless debugging may switch off – turn it on again; Aethon finds the new port by itself.
- Contacts are looked up live and never saved; full numbers are never logged. Emergency numbers are never dialled by the speaker.

---

## Music: Spotify (needs Premium)

The Pi itself becomes a Spotify Connect speaker called **Aethon**, so songs play on the same Bluetooth speaker. Then Aethon controls it by voice: "gaana bajao", "Tum Hi Ho lagao", "Arijit ke gaane", "volume kam karo", "next", "band karo".

### 1. Make the Pi a Spotify speaker

```bash
cd ~/aethon-pi
bash spotify_setup.sh
```

Then on your phone (same WiFi): open Spotify → play anything → **Connect to a device** → pick **Aethon**. The song should come out of the Bluetooth speaker. This is also what logs the Pi in - Spotify no longer allows username/password logins for this.

### 2. Get API keys (so Aethon can control it by voice)

1. Open https://developer.spotify.com/dashboard and log in with your Spotify account.
2. **Create app**: name `Aethon Speaker`, any description.
3. **Redirect URI**: `http://127.0.0.1:8080/callback` (exactly this), Web API checked, Save.
4. Copy the **Client ID** and **Client secret**.

### 3. Link it (one time)

On your laptop, open a tunnel so the browser can reach the Pi:

```powershell
ssh -L 8080:localhost:8080 aethon@192.168.1.117
```

Inside that SSH window:

```bash
cd ~/aethon-pi
.venv/bin/python aethon_pi.py --spotify-login <CLIENT_ID> <CLIENT_SECRET>
```

It prints a link - open it in your laptop browser, press **Agree**. The page says "Aethon is connected to Spotify".

Test:

```bash
.venv/bin/python aethon_pi.py --spotify-status
.venv/bin/python aethon_pi.py --play "tum hi ho"
```

Restart Aethon; the log should say `spotify: ON`.

### Good to know

- While Aethon answers you, the music volume drops to 20% and goes back up afterwards.
- `SPOTIFY_DEVICE` in the settings file must match the librespot name (`Aethon` by default).
- If Spotify says no device: `systemctl status raspotify`, and re-pick the speaker once in the phone Spotify app.
- raspotify/librespot is an open-source client, not made by Spotify. It works well, but a Spotify change can break it; then it is an update of that package, not of Aethon.

---

## Running with no laptop at all

```bash
bash finish_setup.sh
```

This turns on everything that must survive a power cut: linger, Bluetooth at boot, the audio services, librespot (Spotify speaker) and Aethon itself. It ends with a checklist of what is linked.

After that: plug the Pi in, switch the speaker on, wait about a minute for **three rising chimes** - that means Aethon is listening. No laptop, no SSH.

The laptop is only needed again for: copying new files, or the one-time Spotify login.

## If the voice breaks up

On a Pi 4 the WiFi and the Bluetooth share one antenna, so a busy 2.4 GHz band makes the answer stutter.

```bash
bash network_tune.sh                      # turns WiFi power-save off, shows the band
bash network_tune.sh "MyWiFi_5G" "pass"   # also moves the Pi to 5 GHz
```

Other things that matter, in order of impact:

1. Put the mic in a **black USB 2.0 port**, not a blue USB 3.0 one - USB 3 radiates noise right in the Bluetooth band.
2. Keep the speaker within a few metres, no wall in between.
3. Give the audio a bigger cushion in the settings file: `AUDIO_PREROLL_MS=600`, `AUDIO_LATENCY=0.5`.
4. An Ethernet cable fixes it completely, if you ever want to use one.

The log tells you which problem you have:

| Log line | Meaning |
|---|---|
| `audio from Google is arriving late (…s gap)` | network / interference - use the steps above |
| `audio underruns: N` | the speaker ran dry - raise `AUDIO_PREROLL_MS` |

`MIC_GATE` (settings file) uploads mic audio only around speech, which keeps WiFi traffic low. Set it to `0` to go back to uploading everything.

## All files

| File | Purpose |
|---|---|
| `aethon_pi.py` | the assistant |
| `persona.py` | Aethon / Zyra personality (same text as the desktop app) |
| `phone.py`, `phone_tools.py` | calls, WhatsApp, SMS through your Android phone |
| `music.py`, `music_tools.py` | Spotify search and playback control |
| `install.sh` | one-time installer |
| `bt_speaker.sh` | pair / connect / status for the Bluetooth speaker |
| `spotify_setup.sh`, `spotify_fix.sh` | make the Pi a Spotify Connect speaker |
| `network_tune.sh` | WiFi / Bluetooth smoothness |
| `finish_setup.sh` | make everything start on boot |
| `aethon.env.example` | settings template |
| `aethon.service`, `requirements.txt` | service unit, Python packages |
