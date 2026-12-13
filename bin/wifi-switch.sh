#!/bin/bash
# Phone hotspot reachable -> join it (internet: Claude + updates).
# Otherwise -> run own Wi-Fi AP_SSID (offline control page at http://10.42.0.1).
# While a phone is connected to the Pi's own Wi-Fi, it does not try (no drop-outs).
source "$(dirname "$0")/../config/wifi.conf"   # HOTSPOT_CON, HOTSPOT_SSID, AP_SSID
AP=install-ap
IF=wlan0
EVERY=20   # seconds between tries

current() { nmcli -t -f GENERAL.CONNECTION dev show $IF 2>/dev/null | cut -d: -f2-; }
connected() { [ "$(nmcli -g GENERAL.STATE dev show $IF 2>/dev/null | cut -d' ' -f1)" = 100 ]; }
ap_clients() { iw dev $IF station dump 2>/dev/null | grep -c '^Station'; }

# ask for the hotspot by name (works even when the iPhone is not advertising it)
nmcli con modify "$HOTSPOT_CON" 802-11-wireless.hidden yes 2>/dev/null

while true; do
  iw dev $IF set power_save off 2>/dev/null   # power saving makes the page stall
  cur=$(current)
  if connected && [ -n "$cur" ] && [ "$cur" != "$AP" ]; then
    :   # on the hotspot: nothing to do
  elif connected && [ "$cur" = "$AP" ] && [ "$(ap_clients)" -gt 0 ]; then
    :   # someone uses the Pi's own Wi-Fi: leave it alone
  else
    # own Wi-Fi with nobody on it, or stuck half-connected: try the hotspot, else own Wi-Fi
    [ -n "$cur" ] && nmcli dev disconnect $IF >/dev/null 2>&1 && sleep 2
    if nmcli --wait 15 con up "$HOTSPOT_CON" >/dev/null 2>&1; then
      echo "$(date +%T) joined hotspot $HOTSPOT_SSID"
    else
      nmcli con up $AP >/dev/null 2>&1 && echo "$(date +%T) hotspot not found, own Wi-Fi $AP_SSID up"
    fi
  fi
  sleep $EVERY
done
