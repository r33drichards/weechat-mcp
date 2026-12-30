#!/bin/sh
# Render the HAProxy config from environment and start HAProxy.
#
# Required env (one of):
#   TLS_PEM_B64   base64 of the combined PEM (certificate chain + key)
#                 for the public staging hostname. Never logged.
#   TLS_PEM_URL   URL to download the base64 bundle from at boot.
#                 Takes precedence over TLS_PEM_B64 when both are set.
#                 Exists because the host's dashboard paste path has
#                 damaged this value in transit before: a URL is a
#                 harmless string an operator can set without ever
#                 handling the secret itself.
# Optional env:
#   TLS_PEM_B64_SHA256
#                 expected SHA-256 of the downloaded bundle file
#                 (only used with TLS_PEM_URL). Boot aborts on a
#                 mismatch, so a wrong or truncated download can
#                 never silently replace the known-good bundle.
#                 Ignored (with a warning) when refresh mode is on:
#                 a renewed bundle necessarily has a new hash, so a
#                 static pin and auto-renewal are mutually exclusive.
#                 Refresh mode validates cryptographically instead.
#   TLS_BUNDLE_TOKEN
#                 bearer token sent as an Authorization header when
#                 fetching TLS_PEM_URL (boot and refresh fetches).
#                 For token-gated bundle endpoints; never logged.
#   TLS_REFRESH_SECONDS
#                 when > 0, enable refresh mode: a background loop
#                 re-fetches TLS_PEM_URL every N seconds and reloads
#                 HAProxy (master-worker SIGUSR2, existing
#                 connections drain on the old worker) only when the
#                 fetched bundle is BOTH different from the running
#                 one AND fully valid (see validate_bundle). A bad
#                 or unchanged fetch changes nothing; the running
#                 certificate keeps serving. Default 0 (off): the
#                 historical boot-only behaviour, byte for byte.
#   TLS_EXPECTED_HOSTNAME
#                 required in refresh mode: the leaf certificate's
#                 SAN must contain exactly this DNS name.
#   TLS_MIN_DAYS_LEFT
#                 refresh-mode validation rejects a bundle whose
#                 leaf expires within this many days (default 7),
#                 so a nearly-dead cert is never rotated in.
#   TLS_CA_BUNDLE path to the trust bundle for refresh-mode chain
#                 verification (default /etc/haproxy/ca-bundle.crt:
#                 the image's public roots plus the Let's Encrypt
#                 staging intermediates, which the public bundle
#                 does not carry; see staging-ca-anchors.pem).
#   LISTEN_PORT   port HAProxy binds (default 8443). The Railway TCP
#                 Proxy must be pointed at this same port.
#   BRIDGE_HOST   private-networking name of the bridge service
#                 (default weechat-mcp-staging.railway.internal)
#   BRIDGE_PORT   port the bridge listens on inside its service
#                 (the PORT variable of the bridge service; required)
set -eu

LISTEN_PORT="${LISTEN_PORT:-8443}"
BRIDGE_HOST="${BRIDGE_HOST:-weechat-mcp-staging.railway.internal}"
TLS_REFRESH_SECONDS="${TLS_REFRESH_SECONDS:-0}"
TLS_MIN_DAYS_LEFT="${TLS_MIN_DAYS_LEFT:-7}"
TLS_CA_BUNDLE="${TLS_CA_BUNDLE:-/etc/haproxy/ca-bundle.crt}"
PEM_PATH=/etc/haproxy/tls.pem

REFRESH_ON=0
if [ "$TLS_REFRESH_SECONDS" != "0" ]; then
    REFRESH_ON=1
    : "${TLS_PEM_URL:?TLS_PEM_URL is required in refresh mode}"
    : "${TLS_EXPECTED_HOSTNAME:?TLS_EXPECTED_HOSTNAME is required in refresh mode}"
    if [ -n "${TLS_PEM_B64_SHA256:-}" ]; then
        echo "entrypoint: WARNING: TLS_PEM_B64_SHA256 is set but refresh mode is on; the static pin is ignored (renewed bundles have new hashes) and bundles are validated cryptographically instead" >&2
    fi
fi

# Fetch $1 (URL) into file $2, presenting the bundle token if set.
# Returns non-zero on any download error; never leaves a partial
# file behind at $2 on failure (wget -O truncates, so download to a
# temp name and move on success).
fetch_url() {
    _tmp="$2.tmp"
    if [ -n "${TLS_BUNDLE_TOKEN:-}" ]; then
        wget -q --header "Authorization: Bearer ${TLS_BUNDLE_TOKEN}" -O "$_tmp" "$1" || { rm -f "$_tmp"; return 1; }
    else
        wget -q -O "$_tmp" "$1" || { rm -f "$_tmp"; return 1; }
    fi
    mv "$_tmp" "$2"
}

# Download the bundle from TLS_PEM_URL and echo the base64 text.
# In boot (non-refresh) mode the optional SHA-256 pin is enforced.
obtain_b64_from_url() {
    _bundle_tmp=$(mktemp)
    if ! fetch_url "$TLS_PEM_URL" "$_bundle_tmp"; then
        echo "entrypoint: failed to download TLS bundle from TLS_PEM_URL" >&2
        rm -f "$_bundle_tmp"
        return 1
    fi
    # Log lines go to stderr: this function runs in a command
    # substitution whose stdout becomes TLS_PEM_B64.
    echo "entrypoint: TLS bundle downloaded from TLS_PEM_URL ($(wc -c < "$_bundle_tmp") bytes)" >&2
    if [ "$REFRESH_ON" = "0" ] && [ -n "${TLS_PEM_B64_SHA256:-}" ]; then
        _bundle_sha=$(sha256sum "$_bundle_tmp" | cut -d' ' -f1)
        if [ "$_bundle_sha" != "$TLS_PEM_B64_SHA256" ]; then
            echo "entrypoint: bundle sha256 mismatch: expected $TLS_PEM_B64_SHA256, downloaded $_bundle_sha" >&2
            rm -f "$_bundle_tmp"
            return 1
        fi
        echo "entrypoint: bundle sha256 verified" >&2
    fi
    cat "$_bundle_tmp"
    rm -f "$_bundle_tmp"
}

# Decode base64 text $1 into PEM file $2 (whitespace-tolerant; logs
# lengths only). Returns non-zero if the text is not valid base64 or
# the result lacks a CERTIFICATE or PRIVATE KEY block.
decode_b64() {
    printf '%s' "$1" | tr -d '[:space:]' | base64 -d > "$2" 2>/dev/null || return 1
    grep -q 'BEGIN CERTIFICATE' "$2" || return 1
    grep -q 'PRIVATE KEY' "$2" || return 1
}

# Validate the bundle at $1 block by block BEFORE the real config
# check. HAProxy's own loader error for a damaged chain certificate
# is a bare OpenSSL reason string (e.g. "too long" when a chain
# cert's DER length header disagrees with its block -- the failure
# that crash-looped this service on 2026-12-28 while the bundle file
# itself was valid: the value stored on the host had been altered in
# transit). Loading progressively larger prefixes of the chain
# against a throwaway config names the first bad block in the log.
validate_pem() {
    _pem="$1"
    _dir=$(mktemp -d)
    awk -v dir="$_dir" '
        /-----BEGIN / { n++; f = sprintf("%s/block%02d.pem", dir, n) }
        { print > f }
    ' "$_pem"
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
            echo "entrypoint: the bundle is damaged; re-publish it from the known-good source" >&2
            rm -rf "$_dir"
            return 1
        fi
    done
    rm -rf "$_dir"
    echo "entrypoint: TLS PEM validation passed ($_total certificates + key)"
}

# Full cryptographic validation of the bundle at $1 (refresh mode).
# Every failure names its reason on stderr and returns non-zero;
# the caller keeps the running certificate in that case. Checks:
# leaf parses; leaf not expiring within TLS_MIN_DAYS_LEFT days;
# SAN contains exactly TLS_EXPECTED_HOSTNAME; private key matches
# the leaf; chain verifies against TLS_CA_BUNDLE.
validate_bundle() {
    _pem="$1"
    _dir=$(mktemp -d)
    awk -v dir="$_dir" '
        /-----BEGIN CERTIFICATE-----/ { n++; f = sprintf("%s/cert%02d.pem", dir, n) }
        /-----BEGIN .*PRIVATE KEY-----/ { f = sprintf("%s/key.pem", dir) }
        f { print > f }
    ' "$_pem"
    if [ ! -f "$_dir/cert01.pem" ] || [ ! -f "$_dir/key.pem" ]; then
        echo "entrypoint: validate: bundle lacks a certificate or key block" >&2
        rm -rf "$_dir"; return 1
    fi
    _leaf="$_dir/cert01.pem"
    # Remaining certificates form the untrusted chain (may be empty).
    : > "$_dir/chain.pem"
    for _c in "$_dir"/cert*.pem; do
        [ "$_c" = "$_leaf" ] || cat "$_c" >> "$_dir/chain.pem"
    done
    if ! openssl x509 -in "$_leaf" -noout -checkend $((TLS_MIN_DAYS_LEFT * 86400)) >"$_dir/exp" 2>&1; then
        echo "entrypoint: validate: leaf certificate expired or expiring within ${TLS_MIN_DAYS_LEFT} days" >&2
        rm -rf "$_dir"; return 1
    fi
    _sans=$(openssl x509 -in "$_leaf" -noout -ext subjectAltName 2>/dev/null \
        | tr ',' '\n' | sed 's/^ *//;s/ *$//' || true)
    _found=0
    for _san in $_sans; do
        [ "$_san" = "DNS:${TLS_EXPECTED_HOSTNAME}" ] && _found=1
    done
    if [ "$_found" != "1" ]; then
        echo "entrypoint: validate: SAN does not contain DNS:${TLS_EXPECTED_HOSTNAME}" >&2
        rm -rf "$_dir"; return 1
    fi
    _certpub=$(openssl x509 -in "$_leaf" -pubkey -noout 2>/dev/null | sha256sum | cut -d' ' -f1)
    _keypub=$(openssl pkey -in "$_dir/key.pem" -pubout 2>/dev/null | sha256sum | cut -d' ' -f1)
    if [ -z "$_certpub" ] || [ "$_certpub" != "$_keypub" ]; then
        echo "entrypoint: validate: private key does not match leaf certificate" >&2
        rm -rf "$_dir"; return 1
    fi
    # -partial_chain: the chain may terminate at any certificate in
    # the trust bundle, not only at a self-signed root. Real LE
    # chains end at a bundled root either way; this also tolerates
    # trust bundles that anchor at an intermediate.
    if ! openssl verify -partial_chain -CAfile "$TLS_CA_BUNDLE" -untrusted "$_dir/chain.pem" "$_leaf" >"$_dir/ver" 2>&1; then
        echo "entrypoint: validate: chain verification failed against $TLS_CA_BUNDLE:" >&2
        sed 's/^/entrypoint:   /' "$_dir/ver" >&2
        rm -rf "$_dir"; return 1
    fi
    rm -rf "$_dir"
    echo "entrypoint: validate: bundle fully valid for ${TLS_EXPECTED_HOSTNAME} (SAN, key match, chain, expiry >= ${TLS_MIN_DAYS_LEFT}d)"
}

# ------------------------------------------------------------------
# Boot: obtain, decode and validate the bundle, render the config.
# ------------------------------------------------------------------
if [ -n "${TLS_PEM_URL:-}" ]; then
    TLS_PEM_B64=$(obtain_b64_from_url)
fi
: "${TLS_PEM_B64:?TLS_PEM_B64 is required (base64 combined cert+key PEM), or set TLS_PEM_URL}"
: "${BRIDGE_PORT:?BRIDGE_PORT is required (the bridge service PORT)}"

umask 077
# Tolerate whitespace introduced when the value was pasted into the
# host's variable editor: strip ALL whitespace before decoding (the
# base64 alphabet contains none). Log lengths only, never contents,
# so a mangled paste is diagnosable from the service logs.
if ! decode_b64 "$TLS_PEM_B64" "$PEM_PATH"; then
    echo "entrypoint: TLS bundle is not valid base64 or lacks a CERTIFICATE/PRIVATE KEY block (${#TLS_PEM_B64} chars)" >&2
    exit 1
fi
chmod 600 "$PEM_PATH"
echo "entrypoint: TLS PEM decoded (${#TLS_PEM_B64} base64 chars, $(wc -c < "$PEM_PATH") bytes)"

# Fingerprint the decoded PEM (a hash, never the contents) so the
# operator can confirm from the deploy logs alone that the value
# stored on the host matches the known-good bundle file byte for
# byte. A same-length paste corruption is invisible to the length
# checks above but changes this hash.
if command -v sha256sum >/dev/null 2>&1; then
    echo "entrypoint: TLS PEM sha256=$(sha256sum "$PEM_PATH" | cut -d' ' -f1)"
fi

validate_pem "$PEM_PATH"
if [ "$REFRESH_ON" = "1" ]; then
    validate_bundle "$PEM_PATH"
fi

sed -e "s/__LISTEN_PORT__/${LISTEN_PORT}/" \
    -e "s/__BRIDGE_HOST__/${BRIDGE_HOST}/" \
    -e "s/__BRIDGE_PORT__/${BRIDGE_PORT}/" \
    /usr/local/etc/haproxy/haproxy.cfg.template > /etc/haproxy/haproxy.cfg

haproxy -c -f /etc/haproxy/haproxy.cfg

if [ "$REFRESH_ON" = "0" ]; then
    exec haproxy -f /etc/haproxy/haproxy.cfg
fi

# ------------------------------------------------------------------
# Refresh mode: master-worker HAProxy plus a re-fetch loop. A
# reload swaps in a new worker for NEW connections; existing
# connections (the long-lived event stream) drain on the old
# worker and are never cut by a certificate rotation.
# ------------------------------------------------------------------
echo "entrypoint: refresh mode on: re-fetching $TLS_PEM_URL every ${TLS_REFRESH_SECONDS}s; reload only on a changed, fully valid bundle"
haproxy -W -db -f /etc/haproxy/haproxy.cfg &
HAPROXY_PID=$!

refresh_loop() {
    while sleep "$TLS_REFRESH_SECONDS"; do
        _cand=$(mktemp)
        _candpem=$(mktemp)
        if ! fetch_url "$TLS_PEM_URL" "$_cand"; then
            echo "refresh: fetch failed; keeping current certificate"
            rm -f "$_cand" "$_candpem"
            continue
        fi
        if ! decode_b64 "$(cat "$_cand")" "$_candpem"; then
            echo "refresh: fetched bundle is not valid base64/PEM; keeping current certificate"
            rm -f "$_cand" "$_candpem"
            continue
        fi
        chmod 600 "$_candpem"
        if [ "$(sha256sum "$_candpem" | cut -d' ' -f1)" = "$(sha256sum "$PEM_PATH" | cut -d' ' -f1)" ]; then
            echo "refresh: bundle unchanged"
            rm -f "$_cand" "$_candpem"
            continue
        fi
        if validate_pem "$_candpem" && validate_bundle "$_candpem"; then
            cp "$_candpem" "$PEM_PATH.new" && mv "$PEM_PATH.new" "$PEM_PATH"
            echo "refresh: new bundle installed (sha256=$(sha256sum "$PEM_PATH" | cut -d' ' -f1)); reloading HAProxy"
            kill -USR2 "$HAPROXY_PID"
        else
            echo "refresh: fetched bundle REJECTED; keeping current certificate"
        fi
        rm -f "$_cand" "$_candpem"
    done
}
refresh_loop &
REFRESH_PID=$!

trap 'kill -TERM "$HAPROXY_PID" 2>/dev/null; kill "$REFRESH_PID" 2>/dev/null; exit 0' TERM INT
wait "$HAPROXY_PID"
