#!/bin/sh
set -eu
export PATRONI_NAME="$(hostname)"
export PATRONI_RESTAPI_CONNECT_ADDRESS="$PATRONI_NAME:8008"
export PATRONI_POSTGRESQL_CONNECT_ADDRESS="$PATRONI_NAME:5432"
# Use a subdirectory so initdb and pg_rewind never rename a mount point.
chown postgres:postgres /var/lib/postgresql/data /var/run/postgresql
exec gosu postgres patroni "$PATRONICTL_CONFIG_FILE"
