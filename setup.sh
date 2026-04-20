#!/usr/bin/env bash
# setup.sh – Manual alternative to docker-compose.
# Creates networks, builds the image, and launches all three routers.
set -e

echo "=== Creating virtual networks ==="
docker network create --subnet=10.0.1.0/24 net_ab  2>/dev/null || echo "net_ab already exists"
docker network create --subnet=10.0.2.0/24 net_bc  2>/dev/null || echo "net_bc already exists"
docker network create --subnet=10.0.3.0/24 net_ac  2>/dev/null || echo "net_ac already exists"

echo ""
echo "=== Building router image ==="
docker build -t my-router .

echo ""
echo "=== Starting Router A (10.0.1.1 / 10.0.3.1) ==="
docker run -d --name router_a --privileged \
  --network net_ab --ip 10.0.1.1 \
  -e MY_IP=10.0.1.1 \
  -e NEIGHBORS=10.0.1.2,10.0.3.2 \
  my-router
docker network connect net_ac router_a --ip 10.0.3.1

echo "=== Starting Router B (10.0.1.2 / 10.0.2.1) ==="
docker run -d --name router_b --privileged \
  --network net_ab --ip 10.0.1.2 \
  -e MY_IP=10.0.1.2 \
  -e NEIGHBORS=10.0.1.1,10.0.2.2 \
  my-router
docker network connect net_bc router_b --ip 10.0.2.1

echo "=== Starting Router C (10.0.2.2 / 10.0.3.2) ==="
docker run -d --name router_c --privileged \
  --network net_bc --ip 10.0.2.2 \
  -e MY_IP=10.0.2.2 \
  -e NEIGHBORS=10.0.2.1,10.0.3.1 \
  my-router
docker network connect net_ac router_c --ip 10.0.3.2

echo ""
echo "All routers started.  Waiting 15 s for initial convergence..."
sleep 15

echo ""
echo "=== Kernel routing tables after convergence ==="
echo "--- Router A ---"
docker exec router_a ip route show
echo "--- Router B ---"
docker exec router_b ip route show
echo "--- Router C ---"
docker exec router_c ip route show
