# Light installation

8 Hue bulbs around a column, controlled by a Raspberry Pi 5 + Sonoff ZBDongle Plus-E.
Runs offline, starts by itself on power-on.

## 1. Prepare the SD card (on your computer)
Raspberry Pi Imager → **Raspberry Pi OS Lite (64-bit)** → Edit settings:
- hostname: `lights`
- username + password
- Wi-Fi: **your phone hotspot** name + password, country
- Services: enable SSH

## 2. First start (phone hotspot ON)
Plug in the dongle (use a short USB extension cable), power on the Pi, wait 2 min. From a computer on the same hotspot:
```
ssh <user>@lights.local
git clone <this repo> lightinstall
cd lightinstall
sudo ./install.sh
```

## 3. Pair the bulbs (once)
1. Delete the bulbs in the Hue app, unplug the Hue Bridge.
2. Open `http://lights.local:8080` → **Permit join**.
3. Switch on one bulb at a time; rename it (e.g. `bulb_A`).

## 4. At the event: map the bulbs (2 min)
Control page → **Map bulbs** → tap a bulb (it flashes) → tap where it hangs → … → **Save map**.

## Addresses
| | |
|---|---|
| Control page (hotspot) | `http://lights.local` |
| Control page (Pi's own Wi-Fi `LightInstall`, pw `lights2026`) | `http://10.42.0.1` |
| Zigbee2MQTT | `:8080` |

## Change things
- Choreography: `shows/main.yaml` (picked up on the next loop)
- New patterns: `engine/patterns.py`, then `lights reload`
- Live: `lights --help`
- Test without bulbs: `python3 engine/app.py --dry-run --port 8000`

## Live control with Claude
On the Pi (hotspot on): install Claude Code, then run `claude remote-control` inside `lightinstall`
and open the session in the Claude app. See `CLAUDE.md`.
