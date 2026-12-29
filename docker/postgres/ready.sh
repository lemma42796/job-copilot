#!/bin/sh
set -eu
# A primary with no synchronous standby can serve SELECT but cannot commit.
export PGCONNECT_TIMEOUT=2
ready=$(PGPASSWORD=local-pg-admin psql -XAtq -h 127.0.0.1 -U postgres -d jobcopilot -v ON_ERROR_STOP=1 -c "
  SELECT NOT pg_is_in_recovery()
     AND current_setting('synchronous_commit') = 'on'
     AND EXISTS (SELECT FROM pg_stat_replication
                  WHERE state = 'streaming' AND sync_state IN ('quorum','sync'))
     AND (SELECT count(*) FROM pg_extension WHERE extname IN ('vector','pg_trgm')) = 2")
test "$ready" = t
