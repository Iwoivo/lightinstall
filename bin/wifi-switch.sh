#!/bin/bash
# Phone hotspot visible -> join it (internet: Claude + updates).
# Otherwise -> run own Wi-Fi AP_SSID (offline control page at http://10.42.0.1).
# While a phone is connected to the Pi's own Wi-Fi, it does not scan (no drop-outs).
source "$(dirname "$0")/../config/wifi.conf"   # HOTSPOT_CON, HOTSPOT_SSID, AP_SSID
AP=install-ap
IF=wlan0

current() { nmcli -t -f GENERAL.CONNECTION dev show $IF 2>/dev/null | cut -d: -f2-; }
ap_clients() { iw dev $IF station dump 2>/dev/null | grep -c '^Station'; }
hotspot_seen() { nmcli -t -f SSID dev wifi list ifname $IF --rescan yes 2>/dev/null | grep -qxF "$HOTSPOT_SSID"; }

while true; do
  iw dev $IF set power_save off 2>/dev/null   # power saving makes the page stall
  cur=$(current)
  if [ -n "$cur" ] && [ "$cur" != "$AP" ]; then
    :   # connected to the hotspot: nothing to do
  elif [ "$cur" = "$AP" ] && [ "$(ap_clients)" -gt 0 ]; then
    :   # someone uses the Pi's own Wi-Fi: leave it alone
  else
    [ "$cur" = "$AP" ] && nmcli con down $AP >/dev/null 2>&1 && sleep 3
    if hotspot_seen && nmcli con up "$HOTSPOT_CON" >/dev/null 2>&1; then
      echo "joined hotspot $HOTSPOT_SSID"
    else
      nmcli con up $AP >/dev/null 2>&1 && echo "own Wi-Fi $AP_SSID up"
    fi
  fi
  sleep 30
done
