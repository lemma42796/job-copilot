#!/bin/sh
set -eu
# Patroni passes a superuser connection URI and sets PGPASSFILE.
exec psql -X -v ON_ERROR_STOP=1 -d "$1" -f /opt/bootstrap.sql
