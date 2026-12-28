#!/bin/sh
set -eu
cd /data
# Redis and Sentinel rewrite their own configuration after a promotion.
# Seed each volume once. Never reset a promoted node to its original role.
config=/data/node.conf
if [ ! -s "$config" ]; then
    case "$1" in
        sentinel-*)
            cat > "$config.tmp" <<CONF
port 26379
protected-mode no
dir /data
sentinel resolve-hostnames yes
sentinel announce-hostnames yes
sentinel announce-ip $1
sentinel monitor jobcopilot redis 6379 2
sentinel down-after-milliseconds jobcopilot 5000
sentinel failover-timeout jobcopilot 30000
sentinel parallel-syncs jobcopilot 1
CONF
            ;;
        redis|redis-*)
            cat > "$config.tmp" <<CONF
dir /data
protected-mode no
save ""
appendonly yes
appendfsync everysec
replica-announce-ip $1
repl-backlog-size 64mb
min-replicas-to-write 1
min-replicas-max-lag 3
CONF
            if [ "$1" != redis ]; then
                echo 'replicaof redis 6379' >> "$config.tmp"
            fi
            ;;
        *) exit 1 ;;
    esac
    mv "$config.tmp" "$config"
fi
case "$1" in
    sentinel-*) exec docker-entrypoint.sh redis-server "$config" --sentinel ;;
    *) exec docker-entrypoint.sh redis-server "$config" ;;
esac
