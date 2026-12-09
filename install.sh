#!/bin/bash
# One-time setup on the Raspberry Pi (needs internet).   Run:  sudo ./install.sh
# Safe to run again: it never resets the Zigbee network or the bulb map.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
U="${SUDO_USER:-pi}"
AP_SSID="${AP_SSID:-LightInstall}"
AP_PASS="${AP_PASS:-lights2026}"
step() { echo -e "\n== $*"; }

step "packages"
apt-get update -q
apt-get install -y -q git curl mosquitto python3-venv iw avahi-daemon network-manager

step "MQTT broker (local only)"
cat > /etc/mosquitto/conf.d/local.conf <<EOF
listener 1883 127.0.0.1
allow_anonymous true
EOF
systemctl enable --now mosquitto && systemctl restart mosquitto

step "Node.js"
if ! node -v 2>/dev/null | grep -qE '^v(2[2-9]|[3-9][0-9])'; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y -q nodejs
fi

step "Zigbee2MQTT"
Z=/opt/zigbee2mqtt
if [ ! -d $Z ]; then
  git clone --depth 1 https://github.com/Koenkk/zigbee2mqtt.git $Z
  chown -R "$U": $Z
fi
corepack enable
sudo -u "$U" bash -c "cd $Z && COREPACK_ENABLE_DOWNLOAD_PROMPT=0 pnpm i --frozen-lockfile"
if [ ! -f $Z/data/configuration.yaml ]; then
  PORT=$(ls /dev/serial/by-id/* 2>/dev/null | grep -iE 'sonoff|zbdongle|silicon' | head -1 || true)
  [ -n "$PORT" ] || { PORT=/dev/ttyUSB0; echo "!! dongle not found, using $PORT - plug it in and edit $Z/data/configuration.yaml"; }
  sed "s#__SERIAL_PORT__#$PORT#" "$DIR/config/zigbee2mqtt.yaml" > $Z/data/configuration.yaml
  chown "$U": $Z/data/configuration.yaml
fi
usermod -aG dialout "$U"

step "engine"
sudo -u "$U" python3 -m venv "$DIR/.venv"
sudo -u "$U" "$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"
chmod +x "$DIR"/bin/*
ln -sf "$DIR/bin/lights" /usr/local/bin/lights
mkdir -p "$DIR/data" && chown "$U": "$DIR/data"

step "Wi-Fi switching"
if [ ! -f "$DIR/config/wifi.conf" ]; then
  CON=$(nmcli -t -f NAME,DEVICE con show --active | grep ':wlan0$' | cut -d: -f1 || true)
  SSID=$( [ -n "$CON" ] && nmcli -g 802-11-wireless.ssid con show "$CON" || true)
  [ -n "$SSID" ] || echo "!! Pi is not on Wi-Fi now: edit $DIR/config/wifi.conf with your hotspot"
  cat > "$DIR/config/wifi.conf" <<EOF
HOTSPOT_CON="$CON"      # saved connection name of your phone hotspot
HOTSPOT_SSID="$SSID"    # your phone hotspot name
AP_SSID="$AP_SSID"      # the Pi's own Wi-Fi
EOF
fi
nmcli con show install-ap >/dev/null 2>&1 || nmcli con add type wifi ifname wlan0 con-name install-ap \
  autoconnect no ssid "$AP_SSID" mode ap 802-11-wireless.band bg ipv4.method shared \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$AP_PASS"

step "services (start on power-on, restart on failure)"
svc() { cat > /etc/systemd/system/$1.service; }
svc zigbee2mqtt <<EOF
[Unit]
Description=Zigbee2MQTT
After=network.target mosquitto.service
[Service]
User=$U
WorkingDirectory=$Z
ExecStart=/usr/bin/node index.js
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF
svc lightinstall <<EOF
[Unit]
Description=Light installation engine
After=zigbee2mqtt.service
[Service]
User=$U
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python engine/app.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
svc wifi-switch <<EOF
[Unit]
Description=Hotspot / own Wi-Fi switching
After=NetworkManager.service
[Service]
ExecStart=$DIR/bin/wifi-switch.sh
Restart=always
[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/lightinstall-update.service <<EOF
[Unit]
Description=Pull updates from GitHub
[Service]
Type=oneshot
ExecStart=$DIR/bin/update.sh
EOF
cat > /etc/systemd/system/lightinstall-update.timer <<EOF
[Unit]
Description=Check GitHub for updates every minute
[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now zigbee2mqtt lightinstall wifi-switch lightinstall-update.timer

IP=$(hostname -I | awk '{print $1}')
echo -e "\nDone.
  Control page:      http://$(hostname).local   or  http://$IP
  Pair bulbs:        http://$IP:8080   (Zigbee2MQTT)
  Pi's own Wi-Fi:    $AP_SSID / $AP_PASS  ->  http://10.42.0.1
  Logs:              journalctl -u lightinstall -f"
