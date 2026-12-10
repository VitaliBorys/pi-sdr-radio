#!/bin/bash
# HTTPS for the FM page: Caddy in front of the service, with a real
# Let's Encrypt certificate for a name at deSEC (desec.io, free).
#
#   sudo ./https.sh myradio.dedyn.io
#
# Asks for the deSEC API token (not echoed; kept in /etc/caddy/desec.env,
# readable by root and Caddy only). Then https://myradio.dedyn.io/ is the
# page, at home and through a VPN; the name's A record at deSEC points to
# this machine's address in the home network.
#
# The certificate comes through DNS (Caddy puts a TXT record at deSEC for
# Let's Encrypt to see): nothing to open on the router, the Pi needn't be
# reachable from the internet. Caddy renews it by itself every ~60 days.
#
# MPD keeps playing http://<pi>:8001/fm: Caddy only adds a way in.
set -e

NAME="$1"
if [ -z "$NAME" ] || [ "$(id -u)" != 0 ]; then
    echo "usage: sudo $0 <name>.dedyn.io"
    exit 1
fi
PORT="${FM_PORT:-8001}"

case "$(uname -m)" in
    aarch64) ARCH=arm64 ;;
    armv7l) ARCH=armv7 ;;
    x86_64) ARCH=amd64 ;;
    *) echo "unknown machine $(uname -m)"; exit 1 ;;
esac

# --- Caddy with the deSEC module (Debian's caddy has no DNS modules)
if ! /usr/local/bin/caddy list-modules 2>/dev/null | grep -q dns.providers.desec; then
    echo "downloading Caddy with the deSEC module..."
    curl -fsSL -o /tmp/caddy \
        "https://caddyserver.com/api/download?os=linux&arch=$ARCH&p=github.com%2Fcaddy-dns%2Fdesec"
    install -m 755 /tmp/caddy /usr/local/bin/caddy
    rm -f /tmp/caddy
fi
/usr/local/bin/caddy version
/usr/local/bin/caddy list-modules | grep -q dns.providers.desec || { echo "no deSEC module in Caddy"; exit 1; }

id caddy >/dev/null 2>&1 ||
    useradd --system --home /var/lib/caddy --create-home --shell /usr/sbin/nologin caddy
mkdir -p /etc/caddy

# --- the token
if [ ! -s /etc/caddy/desec.env ] || [ -n "$NEW_TOKEN" ]; then
    read -rsp "deSEC API token (not shown): " TOKEN; echo
    [ -n "$TOKEN" ] || { echo "no token"; exit 1; }
    umask 077
    printf 'DESEC_TOKEN=%s\n' "$TOKEN" > /etc/caddy/desec.env
    umask 022
    chown root:caddy /etc/caddy/desec.env
    chmod 640 /etc/caddy/desec.env
fi

# --- the site
cat > /etc/caddy/Caddyfile <<EOF
# Written by pi-sdr-radio/https.sh
{
	# certificates through deSEC's DNS: nothing to open on the router
	acme_dns desec {
		token {env.DESEC_TOKEN}
	}
}

$NAME {
	reverse_proxy 127.0.0.1:$PORT {
		# a live stream: pass every piece on at once, don't gather it up
		flush_interval -1
	}
}
EOF
(set -a; . /etc/caddy/desec.env; /usr/local/bin/caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile >/dev/null)

cat > /etc/systemd/system/caddy.service <<'EOF'
[Unit]
Description=Caddy: HTTPS for the FM page
After=network-online.target
Wants=network-online.target

[Service]
User=caddy
Group=caddy
EnvironmentFile=/etc/caddy/desec.env
ExecStart=/usr/local/bin/caddy run --adapter caddyfile --config /etc/caddy/Caddyfile
ExecReload=/usr/local/bin/caddy reload --adapter caddyfile --config /etc/caddy/Caddyfile --force
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=on-failure
TimeoutStopSec=5s

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable caddy >/dev/null 2>&1
systemctl restart caddy
echo
echo "Caddy runs. The first certificate takes a minute or two; watch it with"
echo "  journalctl -u caddy -f"
echo "(\"certificate obtained successfully\"), then open https://$NAME/"
