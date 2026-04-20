import socket
import json
import threading
import time
import os
import subprocess

# ---------------------------------------------------------------------------
# Configuration – supplied via environment variables so Docker can inject them
# ---------------------------------------------------------------------------
MY_IP      = os.getenv("MY_IP", "127.0.0.1")
NEIGHBORS  = [n for n in os.getenv("NEIGHBORS", "").split(",") if n]
PORT       = 5000

UPDATE_INTERVAL = 5   # seconds between periodic broadcasts
TIMEOUT         = 15  # seconds of silence before a neighbor is considered dead
INFINITY        = 16  # RIP-style unreachable metric

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
# routing_table: { "subnet/prefix": [distance, "next_hop_ip"] }
#   distance == 0  and  next_hop == "0.0.0.0"  → directly connected
routing_table    = {}
table_lock       = threading.Lock()

# Maps source-IP → timestamp of last received packet
neighbor_last_seen: dict[str, float] = {}
seen_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Initialization helpers
# ---------------------------------------------------------------------------

def get_connected_subnets() -> dict:
    """
    Query the kernel for directly-connected routes (proto kernel) so we can
    seed the routing table with cost-0 entries for every attached subnet.
    """
    subnets: dict = {}
    try:
        result = subprocess.run(
            ["ip", "route", "show", "proto", "kernel"],
            capture_output=True, text=True
        )
        for line in result.stdout.strip().splitlines():
            if not line:
                continue
            # Typical line: "10.0.1.0/24 dev eth0 proto kernel scope link src 10.0.1.1"
            subnet = line.split()[0]
            subnets[subnet] = [0, "0.0.0.0"]
            log(f"Directly connected: {subnet}")
    except Exception as exc:
        log(f"[INIT] Error reading kernel routes: {exc}")
    return subnets

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def log(msg: str):
    print(f"[{MY_IP}] {msg}", flush=True)

def print_table():
    log("--- Routing Table ---")
    with table_lock:
        if not routing_table:
            log("  (empty)")
        for subnet, (dist, nh) in sorted(routing_table.items()):
            tag = "DIRECT" if nh == "0.0.0.0" else f"via {nh}"
            log(f"  {subnet:<20}  dist={dist:<4}  {tag}")
    log("---------------------")

# ---------------------------------------------------------------------------
# Kernel routing table helpers
# ---------------------------------------------------------------------------

def install_route(subnet: str, via: str):
    ret = os.system(f"ip route replace {subnet} via {via} 2>/dev/null")
    log(f"ip route replace {subnet} via {via}  (exit={ret})")

def remove_route(subnet: str):
    ret = os.system(f"ip route del {subnet} 2>/dev/null")
    log(f"ip route del {subnet}  (exit={ret})")

# ---------------------------------------------------------------------------
# Packet construction – with Split Horizon
# ---------------------------------------------------------------------------

def build_packet(exclude_next_hop: str | None = None) -> bytes:
    """
    Build a DV-JSON update packet.

    Split Horizon: if exclude_next_hop is set, omit any route whose
    next-hop is that IP.  This stops us from advertising a route
    back to the very neighbor we learned it from, which is the root
    cause of the count-to-infinity problem.
    """
    routes = []
    with table_lock:
        for subnet, (dist, nh) in routing_table.items():
            if exclude_next_hop and nh == exclude_next_hop:
                continue           # split horizon – don't advertise back
            routes.append({"subnet": subnet, "distance": dist})

    packet = {
        "router_id": MY_IP,
        "version": 1.0,
        "routes": routes,
    }
    return json.dumps(packet).encode()

# ---------------------------------------------------------------------------
# Broadcasting thread
# ---------------------------------------------------------------------------

def broadcast_updates():
    """
    Every UPDATE_INTERVAL seconds, send our routing table to every neighbor
    listed in $NEIGHBORS, applying Split Horizon per neighbor.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        for neighbor_dst in NEIGHBORS:
            # The next-hop stored for routes learned from this neighbor equals
            # the source IP in that neighbor's UDP packets.  In our /24 topology
            # the destination IP we send to equals the source IP they use, so
            # `exclude_next_hop=neighbor_dst` is the correct split-horizon key.
            data = build_packet(exclude_next_hop=neighbor_dst)
            try:
                sock.sendto(data, (neighbor_dst, PORT))
                log(f"TX → {neighbor_dst}")
            except Exception as exc:
                log(f"TX error → {neighbor_dst}: {exc}")
        time.sleep(UPDATE_INTERVAL)

# ---------------------------------------------------------------------------
# Listener thread / main loop
# ---------------------------------------------------------------------------

def listen_for_updates():
    """Bind to UDP port 5000 and process incoming DV-JSON packets forever."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", PORT))
    log(f"Listening on UDP :{PORT}")

    while True:
        try:
            data, addr = sock.recvfrom(65535)
            neighbor_ip = addr[0]          # source IP = correct next-hop to use

            packet = json.loads(data.decode())
            if packet.get("version") != 1.0:
                log(f"Ignored packet with bad version from {neighbor_ip}")
                continue

            routes = packet.get("routes", [])

            with seen_lock:
                neighbor_last_seen[neighbor_ip] = time.time()

            update_logic(neighbor_ip, routes)
        except json.JSONDecodeError:
            log("Received malformed JSON – ignoring")
        except Exception as exc:
            log(f"RX error: {exc}")

# ---------------------------------------------------------------------------
# Bellman-Ford update logic
# ---------------------------------------------------------------------------

def update_logic(neighbor_ip: str, routes_from_neighbor: list):
    """
    Apply the Bellman-Ford relaxation step for every route advertised by a
    neighbor.  Also update the Linux kernel routing table when anything changes.

    Bellman-Ford invariant:
        dist(me → dest) = min over all neighbors n of { dist(n → dest) + cost(me → n) }
    We assume a uniform link cost of 1, so cost(me → n) = 1.
    """
    changed = False

    with table_lock:
        for route in routes_from_neighbor:
            subnet       = route.get("subnet")
            their_dist   = route.get("distance")
            if subnet is None or their_dist is None:
                continue

            new_distance = their_dist + 1   # +1 hop to reach this neighbor

            current = routing_table.get(subnet)

            # Never override a directly-connected interface (distance 0, nh 0.0.0.0)
            if current is not None and current[1] == "0.0.0.0":
                continue

            if new_distance >= INFINITY:
                # Poisoned-route advertisement from the neighbor who owns our path
                if current is not None and current[1] == neighbor_ip:
                    log(f"Poison received for {subnet} from {neighbor_ip}")
                    routing_table[subnet] = [INFINITY, neighbor_ip]
                    remove_route(subnet)
                    changed = True

            elif current is None:
                # Newly discovered subnet
                routing_table[subnet] = [new_distance, neighbor_ip]
                install_route(subnet, neighbor_ip)
                changed = True

            elif new_distance < current[0]:
                # Better (shorter) path found
                routing_table[subnet] = [new_distance, neighbor_ip]
                install_route(subnet, neighbor_ip)
                changed = True

            elif current[1] == neighbor_ip and new_distance != current[0]:
                # Metric change on our currently-used path
                routing_table[subnet] = [new_distance, neighbor_ip]
                if new_distance < INFINITY:
                    install_route(subnet, neighbor_ip)
                else:
                    remove_route(subnet)
                changed = True

    if changed:
        print_table()

# ---------------------------------------------------------------------------
# Neighbor liveness monitor
# ---------------------------------------------------------------------------

def check_neighbors():
    """
    Every UPDATE_INTERVAL seconds, scan neighbor_last_seen.  If a neighbor
    has been silent for TIMEOUT seconds, invalidate all routes through it and
    remove the corresponding kernel routes.  This triggers reconvergence.
    """
    while True:
        time.sleep(UPDATE_INTERVAL)
        now = time.time()

        with seen_lock:
            dead = [ip for ip, ts in neighbor_last_seen.items()
                    if now - ts > TIMEOUT]

        for dead_ip in dead:
            log(f"Neighbor {dead_ip} timed out – invalidating its routes")
            changed = False
            with table_lock:
                for subnet, (dist, nh) in list(routing_table.items()):
                    if nh == dead_ip:
                        routing_table[subnet] = [INFINITY, dead_ip]
                        remove_route(subnet)
                        changed = True
            if changed:
                print_table()

            with seen_lock:
                neighbor_last_seen.pop(dead_ip, None)

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    log(f"Router starting.  Neighbors: {NEIGHBORS}")

    # Seed the routing table with directly-connected subnets (cost 0)
    routing_table = get_connected_subnets()
    print_table()

    # Background threads
    threading.Thread(target=broadcast_updates, daemon=True).start()
    threading.Thread(target=check_neighbors,   daemon=True).start()

    # Main thread blocks here, receiving updates
    listen_for_updates()
