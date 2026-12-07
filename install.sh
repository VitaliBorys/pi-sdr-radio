#!/bin/sh
# Installs fm_radio.py as the systemd service fm-radio, running as the user
# who runs this script (sudo ./install.sh) from where the repository is.
# Settings: /etc/default/fm-radio (created once, kept on reinstall).
set -e
[ "$(id -u)" = 0 ] || { echo "run with sudo: sudo ./install.sh"; exit 1; }
USER_NAME=${SUDO_USER:-$USER}
DIR=$(cd "$(dirname "$0")" && pwd)

for tool in rtl_fm rtl_power sox; do
    command -v $tool >/dev/null || { echo "$tool missing: sudo apt install rtl-sdr sox"; exit 1; }
done
command -v redsea >/dev/null || echo "note: redsea not found, no RDS (see README)"
command -v ffmpeg >/dev/null || echo "note: ffmpeg not found, no MP3/AAC/FLAC for phones (sudo apt install ffmpeg)"
python3 -c "import numpy" 2>/dev/null || echo "note: numpy not found, mono (sudo apt install python3-numpy)"
id -nG "$USER_NAME" | grep -qw plugdev || { usermod -aG plugdev "$USER_NAME"; echo "added $USER_NAME to plugdev"; }

if [ ! -f /etc/default/fm-radio ]; then
    cat > /etc/default/fm-radio <<'CONF'
# fm-radio settings; after a change: sudo systemctl restart fm-radio
# FM_PORT=8001
# FM_GAIN=30
# The MPD that plays the stream (host or host:port): after a restart of
# this service, it is asked to play again if it was listening. Empty: off.
# FM_MPD=127.0.0.1:6600
CONF
    echo "wrote /etc/default/fm-radio"
fi

cat > /etc/systemd/system/fm-radio.service <<UNIT
[Unit]
Description=FM radio (RTL-SDR) as an HTTP stream
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
SupplementaryGroups=plugdev
EnvironmentFile=-/etc/default/fm-radio
ExecStart=/usr/bin/python3 $DIR/fm_radio.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now fm-radio
systemctl restart fm-radio
echo "fm-radio running as $USER_NAME from $DIR: journalctl -u fm-radio -f"
