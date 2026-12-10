#!/usr/bin/env python3
import signal
import socket
import struct
import threading
import time

UDP_PORTS = [5004, 8554, 19350]
TCP_PORTS = [10587, 10993, 10025, 18080, 18443]

lock = threading.Lock()
stop_flag = False
tcp_id = 0
flows = {}


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.0.0.254", 1))
        return s.getsockname()[0]
    except Exception:
        return "0.0.0.0"
    finally:
        s.close()


LOCAL_IP = get_local_ip()


def classify_flow(proto, port, pkt_size):
    if proto == "TCP":
        return "email" if port in (10587, 10993, 10025) else "web"
    if port == 19350:
        return "video"
    return "elephant" if pkt_size >= 1350 else "video"


def record_packet(key, flow_type, src_ip, dst_ip, size, seq=None):
    now = time.monotonic()
    with lock:
        f = flows.get(key)
        if f is None:
            f = {
                "type": flow_type,
                "src": src_ip,
                "dst": dst_ip,
                "t0": now,
                "last": now,
                "prev": 0,
                "bytes": 0,
                "pkts": 0,
                "max_seq": -1,
            }
            flows[key] = f
        f["last"] = now
        f["bytes"] += size
        f["pkts"] += 1
        if seq is not None and seq > f["max_seq"]:
            f["max_seq"] = seq


def udp_worker(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    while not stop_flag:
        data, addr = sock.recvfrom(65535)
        if len(data) >= 16:
            fid, seq, _ = struct.unpack("!IId", data[:16])
            ftype = classify_flow("UDP", port, len(data))
            record_packet(
                "UDP#{0}".format(fid), ftype, addr[0], LOCAL_IP, len(data), seq
            )


def tcp_client(conn, addr, port, key):
    dst_ip = conn.getsockname()[0]
    ftype = classify_flow("TCP", port, 0)
    try:
        while not stop_flag:
            chunk = conn.recv(65535)
            if not chunk:
                break
            record_packet(key, ftype, addr[0], dst_ip, len(chunk))
    except OSError:
        pass
    finally:
        conn.close()


def tcp_worker(port):
    global tcp_id
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(64)
    while not stop_flag:
        conn, addr = srv.accept()
        with lock:
            tcp_id += 1
            key = "TCP#{0}".format(tcp_id)
        threading.Thread(
            target=tcp_client, args=(conn, addr, port, key), daemon=True
        ).start()


def format_loss(f):
    if f["max_seq"] < 0:
        return "-"
    expected = f["max_seq"] + 1
    lost = max(0, expected - f["pkts"])
    pct = (lost * 100.0) / expected if expected > 0 else 0.0
    return "{0} ({1:.1f}%)".format(lost, pct)


def on_stop(signum, frame):
    global stop_flag
    stop_flag = True


signal.signal(signal.SIGINT, on_stop)
signal.signal(signal.SIGTERM, on_stop)

for p in UDP_PORTS:
    threading.Thread(target=udp_worker, args=(p,), daemon=True).start()
for p in TCP_PORTS:
    threading.Thread(target=tcp_worker, args=(p,), daemon=True).start()

print(
    "[READY] Host {0} listening on UDP {1} | TCP {2}".format(
        LOCAL_IP, UDP_PORTS, TCP_PORTS
    ),
    flush=True,
)

while not stop_flag:
    time.sleep(1.0)
    now = time.monotonic()
    with lock:
        for key, f in sorted(flows.items()):
            delta = f["bytes"] - f["prev"]
            f["prev"] = f["bytes"]
            if delta > 0 or (now - f["last"]) <= 1.5:
                mbps = (delta * 8.0) / 1000000.0
                print(
                    "{0:<7} | {1:<8} | {2} -> {3} | {4:6.2f} Mbps | loss={5}".format(
                        key, f["type"], f["src"], f["dst"], mbps, format_loss(f)
                    ),
                    flush=True,
                )

print("\n--- FINAL PER-FLOW SUMMARY ---", flush=True)
for key, f in sorted(flows.items()):
    dur = max(0.001, f["last"] - f["t0"])
    avg_mbps = (f["bytes"] * 8.0) / (dur * 1000000.0)
    print(
        "{0:<7} | {1:<8} | {2} -> {3} | dur={4:5.2f}s | avg={5:6.2f} Mbps | loss={6}".format(
            key, f["type"], f["src"], f["dst"], dur, avg_mbps, format_loss(f)
        ),
        flush=True,
    )
