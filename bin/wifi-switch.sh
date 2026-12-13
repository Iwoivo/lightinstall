#!/bin/bash
# Phone hotspot reachable -> join it (internet: Claude + updates).
# Otherwise -> run own Wi-Fi AP_SSID (offline control page at http://10.42.0.1).
# While a phone is connected to the Pi's own Wi-Fi, it does not try (no drop-outs).
source "$(dirname "$0")/../config/wifi.conf"   # HOTSPOT_CON, HOTSPOT_SSID, AP_SSID
AP=install-ap
IF=wlan0
EVERY=15   # seconds between checks

current() { nmcli -t -f GENERAL.CONNECTION dev show $IF 2>/dev/null | cut -d: -f2-; }
state()   { nmcli -g GENERAL.STATE dev show $IF 2>/dev/null | cut -d' ' -f1; }
ap_clients() { iw dev $IF station dump 2>/dev/null | grep -c '^Station'; }

# ask for the hotspot by name (works even when the iPhone is not advertising it); retry forever
nmcli con modify "$HOTSPOT_CON" 802-11-wireless.hidden yes connection.autoconnect yes \
  connection.autoconnect-retries 0 2>/dev/null

busy=0   # how many checks NetworkManager has been "connecting" without finishing
while true; do
  iw dev $IF set power_save off 2>/dev/null   # power saving makes the page stall
  cur=$(current); st=$(state)
  if [ "$st" = 100 ] && [ -n "$cur" ] && [ "$cur" != "$AP" ]; then
    busy=0   # on the hotspot: nothing to do
  elif [ "$st" = 100 ] && [ "$cur" = "$AP" ] && [ "$(ap_clients)" -gt 0 ]; then
    busy=0   # someone uses the Pi's own Wi-Fi: leave it alone
  elif [ -n "$cur" ] && [ "$st" -ge 40 ] 2>/dev/null && [ "$st" -lt 100 ] && [ $busy -lt 3 ]; then
    busy=$((busy+1))   # connecting right now: give it time, do not interrupt
  else
    busy=0
    [ -n "$cur" ] && nmcli dev disconnect $IF >/dev/null 2>&1 && sleep 2
    if nmcli --wait 25 con up "$HOTSPOT_CON" >/dev/null 2>&1; then
      echo "$(date +%T) joined hotspot $HOTSPOT_SSID"
    else
      nmcli con up $AP >/dev/null 2>&1 && echo "$(date +%T) hotspot not found, own Wi-Fi $AP_SSID up"
    fi
  fi
  sleep $EVERY
done
