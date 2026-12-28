FROM haproxy:3.2-alpine

USER root
COPY haproxy.cfg.template /usr/local/etc/haproxy/haproxy.cfg.template
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /etc/haproxy \
    && chown -R haproxy:haproxy /etc/haproxy

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
