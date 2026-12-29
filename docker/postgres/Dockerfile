FROM pgvector/pgvector:pg16 AS patroni
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3]==4.1.5' 'psycopg2-binary==2.9.11'
ENV PATH="/opt/patroni/bin:${PATH}" PATRONICTL_CONFIG_FILE=/etc/patroni.yml
COPY patroni.yml /etc/patroni.yml
COPY init.sql bootstrap.sql /opt/
COPY --chmod=755 start.sh bootstrap.sh /opt/
ENTRYPOINT ["/opt/start.sh"]

FROM haproxy:3.2-alpine AS proxy
USER root
RUN apk add --no-cache postgresql16-client
COPY haproxy.cfg /usr/local/etc/haproxy/haproxy.cfg
COPY --chmod=755 ready.sh /opt/ready.sh
USER haproxy
