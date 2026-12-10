#!/usr/bin/env python3
import socket
import struct
import threading
import time

UDP_PORTS = [5004, 8554, 19350]
TCP_PORTS = [10587, 10993, 10025, 18080, 18443]

lock = threading.Lock()
stats = {"udp_b": 0, "tcp_b": 0, "ooo": 0}
max_seq = {}


def udp_worker(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    while True:
        data, _ = sock.recvfrom(65535)
        with lock:
            stats["udp_b"] += len(data)
            if len(data) >= 16:
                fid, seq, _ = struct.unpack("!IId", data[:16])
                if seq < max_seq.get(fid, -1):
                    stats["ooo"] += 1
                else:
                    max_seq[fid] = seq


def tcp_client(conn):
    try:
        while True:
            chunk = conn.recv(65535)
            if not chunk:
                break
            with lock:
                stats["tcp_b"] += len(chunk)
    except OSError:
        pass
    finally:
        conn.close()


def tcp_worker(port):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(64)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=tcp_client, args=(conn,), daemon=True).start()


def main():
    for p in UDP_PORTS:
        threading.Thread(target=udp_worker, args=(p,), daemon=True).start()
    for p in TCP_PORTS:
        threading.Thread(target=tcp_worker, args=(p,), daemon=True).start()

    print(
        "[READY] Listening on UDP {0} and TCP {1}".format(UDP_PORTS, TCP_PORTS),
        flush=True,
    )
    prev_u = 0
    prev_t = 0
    try:
        while True:
            time.sleep(1.0)
            with lock:
                u = stats["udp_b"]
                t = stats["tcp_b"]
                ooo = stats["ooo"]
            udp_mbps = ((u - prev_u) * 8.0) / 1000000.0
            tcp_mbps = ((t - prev_t) * 8.0) / 1000000.0
            print(
                "UDP: {0:6.2f} Mbps | TCP: {1:6.2f} Mbps | Out-of-Order: {2}".format(
                    udp_mbps, tcp_mbps, ooo
                ),
                flush=True,
            )
            prev_u = u
            prev_t = t
    except KeyboardInterrupt:
        print("\n[STOP] Receiver stopped.", flush=True)


if __name__ == "__main__":
    main()
