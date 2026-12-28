# haproxy-staging — TCP-proxy + TLS terminator proof (staging only)

Staging half of the fix for the Boat Codex event stream dying every
900 s under Railway's HTTP edge cap. A Railway **TCP Proxy** (raw TCP,
no HTTP edge in the path) points at this HAProxy service; HAProxy
terminates TLS with a publicly trusted certificate and forwards over
Railway private networking to the staging bridge's existing HTTP port.
The bridge does not change. See
`~/workspace/codex-boat-spike/WS-TCP-PROXY-ROUTES-20261228.md` for the
full analysis.

Public staging hostname: `codex-staging.vapid-toast.uk`
(zone held in Robert's Cloudflare account; certificate obtained by
DNS-01, since the TCP proxy's assigned high port rules out HTTP-01).

## Create the service (Railway dashboard, project `irc`)

1. New service → GitHub repo `r33drichards/weechat-mcp`, branch
   `staging-events-robustness`, **root directory**
   `deploy/haproxy-staging`. Name it `haproxy-staging`.
2. Variables:
   - `TLS_PEM_URL` — **preferred**: a URL the entrypoint downloads
     the base64 bundle from at boot, so the secret itself never has
     to be pasted into this dashboard (a previous paste arrived
     damaged). Pair it with `TLS_PEM_B64_SHA256`, the expected
     SHA-256 of the downloaded bundle file; boot aborts on a
     mismatch. When set, it takes precedence over `TLS_PEM_B64`.
   - `TLS_PEM_B64` — base64 combined PEM for
     `codex-staging.vapid-toast.uk` (prepared alongside this proof;
     ask Muse for the current file location — never commit it).
     Only needed when `TLS_PEM_URL` is unset.
   - `BRIDGE_PORT` — the `PORT` value of the existing
     `weechat-mcp-staging` service (see that service's Variables tab).
   - `BRIDGE_HOST` — optional, defaults to
     `weechat-mcp-staging.railway.internal`.
   - `LISTEN_PORT` — optional, defaults to `8443`.
3. Networking → TCP Proxy: add a proxy for application port `8443`
   (or the `LISTEN_PORT` value). Railway assigns a public
   `*.proxy.rlwy.net:<port>` endpoint. Note the assigned port — it is
   part of the final URL and changes if the proxy is recreated.
4. DNS (Cloudflare, zone `vapid-toast.uk`): CNAME
   `codex-staging` → the assigned `*.proxy.rlwy.net` host,
   **DNS only (grey cloud)** — Cloudflare's own proxy must not sit in
   this path.
5. The client-facing endpoint is then
   `https://codex-staging.vapid-toast.uk:<assigned-port>/mcp`.

## Proof

Run `~/workspace/codex-boat-spike/tcp_proof_client.py` (modes
`lifetime` and `break`) against that endpoint. Pass bars are in
`~/workspace/codex-boat-spike/STAGING-EVENTS-ROBUSTNESS-20261228.md`.

Production is a separate step and needs Robert's separate go: the same
shape in front of `weechat-mcp-codex`, a production hostname/cert, and
a one-line URL change in the live sandbox.
