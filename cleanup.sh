#!/usr/bin/env bash
# cleanup.sh – Tear down everything created by setup.sh or docker-compose.
set -e

echo "=== Stopping and removing containers ==="
docker rm -f router_a router_b router_c 2>/dev/null || true

echo "=== Removing Docker networks ==="
docker network rm net_ab net_bc net_ac 2>/dev/null || true

echo "=== Removing built image ==="
docker rmi my-router 2>/dev/null || true

echo "Done."
