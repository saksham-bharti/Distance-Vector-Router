#!/usr/bin/env bash
# test.sh – End-to-end convergence and failover test.
#
# Assumes docker-compose (or setup.sh) has already been run and the
# containers are running.  Run with:   bash test.sh
set -e

PASS=0
FAIL=0

check() {
  local label="$1"; shift
  if "$@" &>/dev/null; then
    echo "[PASS] $label"
    ((PASS++))
  else
    echo "[FAIL] $label"
    ((FAIL++))
  fi
}

separator() { echo ""; echo "===== $* ====="; echo ""; }

# ---------------------------------------------------------------------------
separator "Phase 1 – Build and start topology"
# ---------------------------------------------------------------------------
docker compose up -d --build
echo "Waiting 20 s for initial convergence..."
sleep 20

# ---------------------------------------------------------------------------
separator "Phase 2 – Verify kernel routing tables"
# ---------------------------------------------------------------------------
echo "--- Router A ---"
docker exec router_a ip route show

echo ""
echo "--- Router B ---"
docker exec router_b ip route show

echo ""
echo "--- Router C ---"
docker exec router_c ip route show

# Router A must know about net_bc (10.0.2.0/24) via Router B (10.0.1.2)
check "Router A knows net_bc" \
  docker exec router_a ip route show 10.0.2.0/24

# Router B must know about net_ac (10.0.3.0/24)
check "Router B knows net_ac" \
  docker exec router_b ip route show 10.0.3.0/24

# Router C must know about net_ab (10.0.1.0/24)
check "Router C knows net_ab" \
  docker exec router_c ip route show 10.0.1.0/24

# ---------------------------------------------------------------------------
separator "Phase 3 – Connectivity (ping)"
# ---------------------------------------------------------------------------
# Router A pings Router C across net_ac (direct, 1 hop)
check "A→C direct ping (10.0.3.2)" \
  docker exec router_a ping -c 3 -W 2 10.0.3.2

# Router A pings Router B across net_ab (direct, 1 hop)
check "A→B direct ping (10.0.1.2)" \
  docker exec router_a ping -c 3 -W 2 10.0.1.2

# Router A pings net_bc subnet via Router B
check "A→net_bc ping (10.0.2.1)" \
  docker exec router_a ping -c 3 -W 2 10.0.2.1

# ---------------------------------------------------------------------------
separator "Phase 4 – Failover: stop Router C"
# ---------------------------------------------------------------------------
echo "Stopping Router C..."
docker stop router_c

echo "Waiting 25 s for reconvergence (timeout=${TIMEOUT:-15} s + broadcast cycle)..."
sleep 25

echo "--- Router A routing table after C failure ---"
docker exec router_a ip route show

echo ""
echo "--- Router B routing table after C failure ---"
docker exec router_b ip route show

# After C is gone, net_ac (10.0.3.0/24) and net_bc (10.0.2.0/24) routes
# through C should be removed or replaced.
# Router A should no longer have a kernel route via 10.0.3.2 (C on net_ac).
if docker exec router_a ip route show | grep -q "10.0.3.0/24 via 10.0.3.2"; then
  echo "[FAIL] Router A still routes net_ac via dead Router C"
  ((FAIL++))
else
  echo "[PASS] Router A has removed stale route via Router C"
  ((PASS++))
fi

# ---------------------------------------------------------------------------
separator "Phase 5 – Router application routing table logs"
# ---------------------------------------------------------------------------
echo "--- Last 30 log lines from Router A ---"
docker logs --tail 30 router_a

echo ""
echo "--- Last 30 log lines from Router B ---"
docker logs --tail 30 router_b

# ---------------------------------------------------------------------------
separator "Phase 6 – Cleanup"
# ---------------------------------------------------------------------------
docker compose down
echo ""
echo "Results: ${PASS} passed, ${FAIL} failed."
