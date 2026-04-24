import socket
import json
import threading
import time
import os
import subprocess
import ipaddress


MY_IP     = os.getenv("MY_IP", "127.0.0.1")
NEIGHBORS = [n for n in os.getenv("NEIGHBORS", "").split(",") if n]
PORT      = 5000

UPDATE_INTERVAL = 3   # seconds between periodic broadcasts (3 s is better for
                      # larger topologies; keeps convergence well under 20 s)
TIMEOUT         = 15  # seconds of silence before a neighbour is declared dead
INFINITY        = 16  # RIP-style unreachable metric

routing_table      = {}
table_lock         = threading.Lock()

neighbor_last_seen = {}      # { neighbour_ip: last_heard_timestamp }
seen_lock          = threading.Lock()

broadcast_trigger = threading.Event()


def get_interface_subnets() -> dict:
    """Return {subnet_cidr: [0, '0.0.0.0']} for every local interface."""
    subnets = {}
    try:
        result = subprocess.run(
            ["ip", "addr", "show"], capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line.startswith("inet "):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                iface   = ipaddress.ip_interface(parts[1])
                network = str(iface.network)
                # Skip loopback and link-local
                if network.startswith("127.") or network.startswith("169.254."):
                    continue
                subnets[network] = [0, "0.0.0.0"]
            except Exception:
                pass
    except Exception as exc:
        log(f"[ADDR] {exc}")
    return subnets



def log(msg: str):
    print(f"[{MY_IP}] {msg}", flush=True)


def print_table():
    log("--- Routing Table ---")
    with table_lock:
        if not routing_table:
            log("  (empty)")
        for subnet, (dist, nh) in sorted(routing_table.items()):
            tag = "DIRECT" if nh == "0.0.0.0" else f"via {nh}"
            inf = " [INFINITY]" if dist >= INFINITY else ""
            log(f"  {subnet:<20}  dist={dist:<4}  {tag}{inf}")
    log("---------------------")


def install_route(subnet: str, via: str):
    ret = os.system(f"ip route replace {subnet} via {via} 2>/dev/null")
    log(f"ip route replace {subnet} via {via}  (exit={ret})")


def remove_route(subnet: str, via: str = ""):
    """Remove a route. Pass via= to target the specific installed entry."""
    if via:
        ret = os.system(f"ip route del {subnet} via {via} 2>/dev/null")
    else:
        ret = os.system(f"ip route del {subnet} 2>/dev/null")
    log(f"ip route del {subnet}  (exit={ret})")



def refresh_direct_routes() -> bool:
    direct  = get_interface_subnets()
    changed = False
    with table_lock:
        for subnet, entry in direct.items():
            current = routing_table.get(subnet)
            if current is None:
                log(f"New interface discovered: {subnet}")
                routing_table[subnet] = entry
                changed = True
            elif current[1] != "0.0.0.0":
                # We wrongly learned this subnet as a remote route before
                # we knew we had a direct interface on it.
                old_via = current[1]
                log(f"Fixing wrongly-learned direct subnet {subnet} "
                    f"(was via {old_via})")
                remove_route(subnet, via=old_via)
                routing_table[subnet] = entry
                changed = True
    return changed

def build_packet(exclude_next_hop: str | None = None) -> bytes:
    routes = []
    with table_lock:
        for subnet, (dist, nh) in routing_table.items():

            if dist < INFINITY:
                # Reachable route: apply split horizon
                if exclude_next_hop and nh == exclude_next_hop:
                    continue          # don't advertise back to who we learned from
                routes.append({"subnet": subnet, "distance": dist})

            else:
                if nh == "0.0.0.0":
                    continue          # direct routes can't be infinity; skip
                routes.append({"subnet": subnet, "distance": INFINITY})

    return json.dumps({
        "router_id": MY_IP,
        "version":   1.0,
        "routes":    routes,
    }).encode()


def broadcast_updates():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        for neighbor_dst in NEIGHBORS:
            data = build_packet(exclude_next_hop=neighbor_dst)
            try:
                sock.sendto(data, (neighbor_dst, PORT))
                log(f"TX → {neighbor_dst}")
            except Exception as exc:
                log(f"TX error → {neighbor_dst}: {exc}")

        broadcast_trigger.clear()
        broadcast_trigger.wait(timeout=UPDATE_INTERVAL)


def listen_for_updates():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", PORT))
    log(f"Listening on UDP :{PORT}")

    while True:
        try:
            data, addr  = sock.recvfrom(65535)
            neighbor_ip = addr[0]      # UDP source IP = correct next-hop

            packet = json.loads(data.decode())
            if packet.get("version") != 1.0:
                log(f"Ignored bad version from {neighbor_ip}")
                continue

            with seen_lock:
                neighbor_last_seen[neighbor_ip] = time.time()

            update_logic(neighbor_ip, packet.get("routes", []))

        except json.JSONDecodeError:
            log("Malformed JSON – ignoring")
        except Exception as exc:
            log(f"RX error: {exc}")



def update_logic(neighbor_ip: str, routes_from_neighbor: list):
    changed = False

    with table_lock:
        for route in routes_from_neighbor:
            subnet     = route.get("subnet")
            their_dist = route.get("distance")
            if subnet is None or their_dist is None:
                continue

            new_distance = their_dist + 1    # uniform link cost = 1
            current      = routing_table.get(subnet)

            if current is not None and current[1] == "0.0.0.0":
                continue

            if new_distance >= INFINITY:
                if current is not None and current[1] == neighbor_ip:
                    log(f"Withdrawal received for {subnet} from {neighbor_ip}")
                    routing_table[subnet] = [INFINITY, neighbor_ip]
                    remove_route(subnet)
                    changed = True

            elif current is None:
                routing_table[subnet] = [new_distance, neighbor_ip]
                install_route(subnet, neighbor_ip)
                changed = True

            elif new_distance < current[0]:
                routing_table[subnet] = [new_distance, neighbor_ip]
                install_route(subnet, neighbor_ip)
                changed = True

            elif current[1] == neighbor_ip and new_distance != current[0]:
                routing_table[subnet] = [new_distance, neighbor_ip]
                if new_distance < INFINITY:
                    install_route(subnet, neighbor_ip)
                else:
                    remove_route(subnet)
                changed = True

    if changed:
        print_table()
        broadcast_trigger.set()     # triggered update: wake broadcast thread now


def check_neighbors():

    while True:
        time.sleep(UPDATE_INTERVAL)

        # ── 1. Refresh directly-connected subnets ──────────────────────────
        if refresh_direct_routes():
            print_table()
            broadcast_trigger.set()

        # ── 2. Expire silent neighbours ────────────────────────────────────
        now = time.time()
        with seen_lock:
            dead = [ip for ip, ts in neighbor_last_seen.items()
                    if now - ts > TIMEOUT]

        for dead_ip in dead:
            log(f"Neighbour {dead_ip} timed out – invalidating routes")
            changed = False
            with table_lock:
                for subnet, (dist, nh) in list(routing_table.items()):
                    if nh == dead_ip:
                        routing_table[subnet] = [INFINITY, dead_ip]
                        remove_route(subnet)
                        changed = True
            if changed:
                print_table()
                broadcast_trigger.set()   # immediately tell neighbours the path is dead
            with seen_lock:
                neighbor_last_seen.pop(dead_ip, None)

if __name__ == "__main__":
    log(f"Router starting.  Neighbours: {NEIGHBORS}")
    
    time.sleep(2)

    routing_table = get_interface_subnets()
    log(f"Seeded direct subnets: {list(routing_table.keys())}")
    print_table()

    threading.Thread(target=broadcast_updates, daemon=True).start()
    threading.Thread(target=check_neighbors,   daemon=True).start()

    listen_for_updates()
