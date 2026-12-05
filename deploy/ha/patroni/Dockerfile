# Postgres 17 (as in the single-server compose) run by Patroni. Patroni and its etcd v3 client pinned exactly;
# psycopg-binary 3.2.3 has no wheel for the Python 3.14 that postgres:17-alpine now ships; 3.2.13 does.
FROM docker.io/postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f
RUN apk add --no-cache python3 py3-pip \
 && pip install --no-cache-dir --break-system-packages "patroni[etcd3]==4.0.4" "psycopg[binary]==3.2.13"
USER postgres
ENTRYPOINT ["patroni", "/etc/patroni.yml"]
