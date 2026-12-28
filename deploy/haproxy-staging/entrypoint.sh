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

# Fingerprint the decoded PEM (a hash, never the contents) so the
# operator can confirm from the deploy logs alone that the value
# stored on the host matches the known-good bundle file byte for
# byte. A same-length paste corruption is invisible to the length
# checks above but changes this hash.
if command -v sha256sum >/dev/null 2>&1; then
    echo "entrypoint: TLS PEM sha256=$(sha256sum /etc/haproxy/tls.pem | cut -d' ' -f1)"
fi

# Validate the bundle block by block BEFORE the real config check.
# HAProxy's own loader error for a damaged chain certificate is a
# bare OpenSSL reason string (e.g. "too long" when a chain cert's
# DER length header disagrees with its block -- the failure that
# crash-looped this service on 2026-12-28 while the bundle file
# itself was valid: the value stored on the host had been altered
# in transit). Loading progressively larger prefixes of the chain
# against a throwaway config names the first bad block in the log.
validate_pem() {
    _dir=$(mktemp -d)
    awk -v dir="$_dir" '
        /-----BEGIN / { n++; f = sprintf("%s/block%02d.pem", dir, n) }
        { print > f }
    ' /etc/haproxy/tls.pem
    _key=""
    _certs=""
    for _f in "$_dir"/block*.pem; do
        if grep -q 'PRIVATE KEY' "$_f"; then
            _key="$_key $_f"
        else
            _certs="$_certs $_f"
        fi
    done
    # Stage files: leaf+key, leaf+chain[1]+key, ... full bundle.
    # Grow a running prefix of the certificate blocks and check
    # prefix+key after each addition; the first failing stage names
    # the damaged block.
    # shellcheck disable=SC2086
    set -- $_certs
    _total=$#
    _prefix="$_dir/prefix.pem"
    _stage="$_dir/stage.pem"
    : > "$_prefix"
    _i=0
    for _c in "$@"; do
        _i=$((_i + 1))
        cat "$_c" >> "$_prefix"
        cat "$_prefix" $_key > "$_stage"
        cat > "$_dir/check.cfg" <<EOF
global
    maxconn 256
defaults
    mode http
    timeout connect 10s
    timeout client 4h
    timeout server 4h
frontend check
    bind :18443 ssl crt $_stage
    default_backend check_backend
backend check_backend
    server s 127.0.0.1:8000
EOF
        if ! haproxy -c -f "$_dir/check.cfg" >"$_dir/out" 2>"$_dir/err"; then
            echo "entrypoint: TLS PEM validation failed at certificate block $_i of $_total:" >&2
            sed 's/^/entrypoint:   /' "$_dir/err" >&2
            echo "entrypoint: the bundle decoded on this host is damaged; re-set TLS_PEM_B64 from the known-good bundle file" >&2
            rm -rf "$_dir"
            return 1
        fi
    done
    rm -rf "$_dir"
    echo "entrypoint: TLS PEM validation passed ($_total certificates + key)"
}
validate_pem

sed -e "s/__LISTEN_PORT__/${LISTEN_PORT}/" \
    -e "s/__BRIDGE_HOST__/${BRIDGE_HOST}/" \
    -e "s/__BRIDGE_PORT__/${BRIDGE_PORT}/" \
    /usr/local/etc/haproxy/haproxy.cfg.template > /etc/haproxy/haproxy.cfg

haproxy -c -f /etc/haproxy/haproxy.cfg
exec haproxy -f /etc/haproxy/haproxy.cfg
