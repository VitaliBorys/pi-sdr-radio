#!/bin/bash
# HTTPS for the FM page: Caddy in front of the service, with a real
# Let's Encrypt certificate for a free name at dynv6 (dynv6.com) or deSEC
# (desec.io), told apart by the name:
#
#   sudo ./https.sh myradio.dynv6.net      (or myradio.dedyn.io)
#
# Asks for the provider's API token (not echoed; kept in /etc/caddy/dns.env,
# readable by root and Caddy only). Then https://myradio.dynv6.net/ is the
# page, at home and through a VPN; the name's IPv4 address at the provider
# is this machine's address in the home network.
#
# The certificate comes through DNS (Caddy puts a TXT record at the provider
# for Let's Encrypt to see): nothing to open on the router, the Pi needn't
# be reachable from the internet. Caddy renews it by itself every ~60 days.
#
# MPD keeps playing http://<pi>:8001/fm: Caddy only adds a way in.
set -e

NAME="$1"
if [ -z "$NAME" ] || [ "$(id -u)" != 0 ]; then
    echo "usage: sudo $0 <name>.dedyn.io"
    exit 1
fi
PORT="${FM_PORT:-8001}"

case "$NAME" in
    *.dedyn.io) DNS=desec;  DNS_CONF='desec {
		token {env.DNS_TOKEN}
	}' ;;
    *) DNS=dynv6; DNS_CONF='dynv6 {env.DNS_TOKEN}' ;;
esac

case "$(uname -m)" in
    aarch64) ARCH=arm64 ;;
    armv7l) ARCH=armv7 ;;
    x86_64) ARCH=amd64 ;;
    *) echo "unknown machine $(uname -m)"; exit 1 ;;
esac

# --- Caddy with the provider's module (Debian's caddy has no DNS modules).
# caddyserver.com builds one to order, for the modules it lists; the others
# (dynv6 among them) are built here with xcaddy, in a few minutes.
build_caddy() {
    local go_arch work
    case "$ARCH" in armv7) go_arch=armv6l ;; *) go_arch=$ARCH ;; esac
    if ! /usr/local/go/bin/go version >/dev/null 2>&1; then
        local v
        v=$(curl -fsSL 'https://go.dev/VERSION?m=text' | head -1)
        echo "installing $v (Debian's Go is too old for Caddy)..."
        curl -fsSL "https://go.dev/dl/$v.linux-$go_arch.tar.gz" | tar -C /usr/local -xz
    fi
    # On the card, not in /tmp: there /tmp lives in RAM, and a build of Caddy
    # wants a gigabyte or more. Cleared afterwards, failed or not.
    work=$(mktemp -d -p /var/tmp caddy-build.XXXX)
    trap 'chmod -R u+w "$work" 2>/dev/null; rm -rf "$work"' EXIT
    mkdir -p "$work/tmp"
    export PATH="/usr/local/go/bin:$work/bin:$PATH" GOPATH="$work/go" GOCACHE="$work/cache" \
        GOBIN="$work/bin" TMPDIR="$work/tmp" GOTMPDIR="$work/tmp"
    local free
    free=$(df -Pm /var/tmp | awk 'NR==2 {print $4}')
    [ "$free" -gt 2500 ] || { echo "only ${free} MB free on the card; a build wants ~2.5 GB"; exit 1; }
    echo "building Caddy with the $DNS module (a few minutes)..."
    go install github.com/caddyserver/xcaddy/cmd/xcaddy@latest
    (cd "$work" && xcaddy build --with "github.com/caddy-dns/$DNS" --output "$work/caddy")
    install -m 755 "$work/caddy" /usr/local/bin/caddy
}
if ! /usr/local/bin/caddy list-modules 2>/dev/null | grep -q "dns.providers.$DNS"; then
    echo "downloading Caddy with the $DNS module..."
    if curl -fsSL -o /tmp/caddy \
        "https://caddyserver.com/api/download?os=linux&arch=$ARCH&p=github.com%2Fcaddy-dns%2F$DNS" 2>/dev/null; then
        install -m 755 /tmp/caddy /usr/local/bin/caddy
    else
        echo "caddyserver.com doesn't build it"
        build_caddy
    fi
    rm -f /tmp/caddy
fi
/usr/local/bin/caddy version
/usr/local/bin/caddy list-modules | grep -q "dns.providers.$DNS" || { echo "no $DNS module in Caddy"; exit 1; }

id caddy >/dev/null 2>&1 ||
    useradd --system --home /var/lib/caddy --create-home --shell /usr/sbin/nologin caddy
mkdir -p /etc/caddy

# --- the token
if [ ! -s /etc/caddy/dns.env ] || [ -n "$NEW_TOKEN" ]; then
    read -rsp "$DNS API token (not shown): " TOKEN; echo
    [ -n "$TOKEN" ] || { echo "no token"; exit 1; }
    umask 077
    printf 'DNS_TOKEN=%s\n' "$TOKEN" > /etc/caddy/dns.env
    umask 022
    chown root:caddy /etc/caddy/dns.env
    chmod 640 /etc/caddy/dns.env
fi

# --- the site
cat > /etc/caddy/Caddyfile <<EOF
# Written by pi-sdr-radio/https.sh
{
	# certificates through the DNS provider: nothing to open on the router
	acme_dns $DNS_CONF
}

$NAME {
	reverse_proxy 127.0.0.1:$PORT {
		# a live stream: pass every piece on at once, don't gather it up
		flush_interval -1
	}
}
EOF
(set -a; . /etc/caddy/dns.env; /usr/local/bin/caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile >/dev/null)

cat > /etc/systemd/system/caddy.service <<'EOF'
[Unit]
Description=Caddy: HTTPS for the FM page
After=network-online.target
Wants=network-online.target

[Service]
User=caddy
Group=caddy
EnvironmentFile=/etc/caddy/dns.env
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
