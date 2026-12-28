#!/bin/sh
# Render the HAProxy config from environment and start HAProxy.
#
# Required env:
#   TLS_PEM_B64   base64 of the combined PEM (certificate chain + key)
#                 for the public staging hostname. Never logged.
# Optional env:
#   LISTEN_PORT   port HAProxy binds (default 8443). The Railway TCP
#                 Proxy must be pointed at this same port.
#   BRIDGE_HOST   private-networking name of the bridge service
#                 (default weechat-mcp-staging.railway.internal)
#   BRIDGE_PORT   port the bridge listens on inside its service
#                 (the PORT variable of the bridge service; required)
set -eu

: "${TLS_PEM_B64:?TLS_PEM_B64 is required (base64 combined cert+key PEM)}"
: "${BRIDGE_PORT:?BRIDGE_PORT is required (the bridge service PORT)}"
LISTEN_PORT="${LISTEN_PORT:-8443}"
BRIDGE_HOST="${BRIDGE_HOST:-weechat-mcp-staging.railway.internal}"

umask 077
# Tolerate whitespace introduced when the value was pasted into the
# host's variable editor: strip ALL whitespace before decoding (the
# base64 alphabet contains none). Log lengths only, never contents,
# so a mangled paste is diagnosable from the service logs.
printf '%s' "$TLS_PEM_B64" | tr -d '[:space:]' | base64 -d > /etc/haproxy/tls.pem || {
    echo "entrypoint: TLS_PEM_B64 is not valid base64 (${#TLS_PEM_B64} chars)" >&2
    exit 1
}
chmod 600 /etc/haproxy/tls.pem
if ! grep -q 'BEGIN CERTIFICATE' /etc/haproxy/tls.pem \
    || ! grep -q 'PRIVATE KEY' /etc/haproxy/tls.pem; then
    echo "entrypoint: decoded TLS_PEM_B64 lacks a CERTIFICATE or PRIVATE KEY block" >&2
    exit 1
fi
echo "entrypoint: TLS PEM decoded (${#TLS_PEM_B64} base64 chars, $(wc -c < /etc/haproxy/tls.pem) bytes)"

sed -e "s/__LISTEN_PORT__/${LISTEN_PORT}/" \
    -e "s/__BRIDGE_HOST__/${BRIDGE_HOST}/" \
    -e "s/__BRIDGE_PORT__/${BRIDGE_PORT}/" \
    /usr/local/etc/haproxy/haproxy.cfg.template > /etc/haproxy/haproxy.cfg

haproxy -c -f /etc/haproxy/haproxy.cfg
exec haproxy -f /etc/haproxy/haproxy.cfg
