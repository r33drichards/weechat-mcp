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
# The Let's Encrypt staging hierarchy is not in the public CA
# bundle, so refresh-mode chain verification needs the staging
# intermediates as additional -partial_chain anchors. Build a
# combined trust bundle (public roots + staging anchors, which are
# public certificates) for the entrypoint's TLS_CA_BUNDLE default.
# Production does not do this: real LE chains verify against the
# public roots alone.
COPY staging-ca-anchors.pem /usr/local/etc/haproxy/staging-ca-anchors.pem
RUN chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /etc/haproxy \
    && cat /etc/ssl/certs/ca-certificates.crt /usr/local/etc/haproxy/staging-ca-anchors.pem > /etc/haproxy/ca-bundle.crt \
    && chown -R haproxy:haproxy /etc/haproxy

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
