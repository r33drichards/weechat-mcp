FROM haproxy:3.2-alpine

USER root
# openssl is needed by the entrypoint's refresh-mode bundle
# validation (SAN / key-match / chain / expiry checks). The base
# image ships the OpenSSL libraries and the public CA bundle but
# no openssl command-line tool. ca-certificates is already in the
# base image; listing it keeps that guarantee explicit.
RUN apk add --no-cache openssl ca-certificates
COPY haproxy.cfg.template /usr/local/etc/haproxy/haproxy.cfg.template
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /etc/haproxy \
    && chown -R haproxy:haproxy /etc/haproxy

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
