#!/usr/bin/env python3
import argparse
import os
import random
import socket
import struct
import threading
import time

PROFILES = {
    "elephant": {
        "proto": "udp",
        "ports": [5004, 8554],
        "rate_mbps": (25.0, 40.0),
        "duration_s": (15.0, 30.0),
        "packet_size": 1400,
        "burst_on_s": (0.4, 1.2),
        "burst_off_s": (
            0.15,
            0.30,
        ),  # Idle pause > OVS idle_timeout (triggers Flowlet re-hash)
    },
    "video": {
        "proto": "udp",
        "ports": [5004, 8554, 19350],
        "rate_mbps": (4.0, 10.0),
        "duration_s": (4.0, 10.0),
        "packet_size": 1300,
        "burst_on_s": None,
        "burst_off_s": None,
    },
    "email": {
        "proto": "tcp",
        "ports": [10587, 10993, 10025],
        "rate_mbps": (0.5, 2.0),
        "duration_s": (0.5, 2.0),
        "packet_size": 600,
        "burst_on_s": None,
        "burst_off_s": None,
    },
    "web": {
        "proto": "tcp",
        "ports": [18080, 18443],
        "rate_mbps": (1.5, 5.0),
        "duration_s": (1.0, 3.5),
        "packet_size": 1000,
        "burst_on_s": (0.2, 0.6),
        "burst_off_s": (0.12, 0.25),
    },
}

flow_counter = 0
flow_lock = threading.Lock()


def next_flow_id():
    global flow_counter
    with flow_lock:
        flow_counter += 1
        return flow_counter


def send_udp_flow(
    flow_id,
    target_ip,
    dst_port,
    duration,
    rate_mbps,
    pkt_size,
    burst_on,
    burst_off,
    stop_event,
):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.5)

    bytes_per_sec = (rate_mbps * 1000000.0) / 8.0
    sleep_interval = pkt_size / bytes_per_sec if bytes_per_sec > 0 else 0.01
    filler = os.urandom(max(0, pkt_size - 16))

    start_time = time.monotonic()
    end_time = start_time + duration
    next_send = start_time
    burst_end = start_time + random.uniform(*burst_on) if burst_on else end_time

    seq = 0
    bytes_sent = 0

    try:
        while not stop_event.is_set() and time.monotonic() < end_time:
            now = time.monotonic()

            # Deliberate inter-burst gap to trigger Flowlet Switching timeout
            if burst_on and now >= burst_end:
                pause = random.uniform(*burst_off)
                time.sleep(min(pause, max(0.0, end_time - now)))
                now = time.monotonic()
                next_send = now
                burst_end = now + random.uniform(*burst_on)
                continue

            if now >= next_send:
                header = struct.pack("!IId", flow_id, seq, now)
                try:
                    sock.sendto(header + filler, (target_ip, dst_port))
                    seq += 1
                    bytes_sent += pkt_size
                except OSError:
                    pass
                next_send += sleep_interval
                if next_send < now - 0.1:
                    next_send = now
            else:
                time.sleep(min(0.002, next_send - now))
    finally:
        sock.close()
        elapsed = time.monotonic() - start_time
        print(
            "[DONE][UDP] flow={0} dst={1}:{2} dur={3:.2f}s pkts={4} sent={5:.2f}MB".format(
                flow_id, target_ip, dst_port, elapsed, seq, bytes_sent / 1e6
            ),
            flush=True,
        )


def send_tcp_flow(
    flow_id,
    target_ip,
    dst_port,
    duration,
    rate_mbps,
    pkt_size,
    burst_on,
    burst_off,
    stop_event,
):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1.0)

    bytes_per_sec = (rate_mbps * 1000000.0) / 8.0
    sleep_interval = pkt_size / bytes_per_sec if bytes_per_sec > 0 else 0.01
    payload = os.urandom(pkt_size)

    start_time = time.monotonic()
    end_time = start_time + duration
    bytes_sent = 0

    try:
        sock.connect((target_ip, dst_port))
        next_send = time.monotonic()
        burst_end = next_send + random.uniform(*burst_on) if burst_on else end_time

        while not stop_event.is_set() and time.monotonic() < end_time:
            now = time.monotonic()

            if burst_on and now >= burst_end:
                pause = random.uniform(*burst_off)
                time.sleep(min(pause, max(0.0, end_time - now)))
                now = time.monotonic()
                next_send = now
                burst_end = now + random.uniform(*burst_on)
                continue

            if now >= next_send:
                try:
                    sock.sendall(payload)
                    bytes_sent += pkt_size
                except OSError:
                    break
                next_send += sleep_interval
                if next_send < now - 0.1:
                    next_send = now
            else:
                time.sleep(min(0.002, next_send - now))
    except OSError as err:
        print(
            "[WARN][TCP] flow={0} connect to {1}:{2} failed: {3}".format(
                flow_id, target_ip, dst_port, err
            ),
            flush=True,
        )
    finally:
        sock.close()
        if bytes_sent > 0:
            fct = time.monotonic() - start_time
            print(
                "[DONE][TCP] flow={0} dst={1}:{2} FCT={3:.2f}s sent={4:.2f}MB".format(
                    flow_id, target_ip, dst_port, fct, bytes_sent / 1e6
                ),
                flush=True,
            )


def run_flow(target_ip, profile_name, scale_rate, stop_event):
    cfg = PROFILES[profile_name]
    fid = next_flow_id()
    dst_port = random.choice(cfg["ports"])
    rate = random.uniform(*cfg["rate_mbps"]) * scale_rate
    duration = random.uniform(*cfg["duration_s"])
    pkt_size = cfg["packet_size"]

    if cfg["proto"] == "udp":
        send_udp_flow(
            fid,
            target_ip,
            dst_port,
            duration,
            rate,
            pkt_size,
            cfg["burst_on_s"],
            cfg["burst_off_s"],
            stop_event,
        )
    else:
        send_tcp_flow(
            fid,
            target_ip,
            dst_port,
            duration,
            rate,
            pkt_size,
            cfg["burst_on_s"],
            cfg["burst_off_s"],
            stop_event,
        )


def main():
    parser = argparse.ArgumentParser(
        description="Generator ruchu SDN (elephant, video, email, web)"
    )
    parser.add_argument(
        "--targets", required=True, help="IP celow po przecinku, np. 10.0.0.3,10.0.0.4"
    )
    parser.add_argument(
        "--profiles",
        default="video,email,web",
        help="Profile: elephant,video,email,web",
    )
    parser.add_argument(
        "--scale-rate", type=float, default=1.0, help="Mnoznik przepustowosci"
    )
    parser.add_argument(
        "--min-gap",
        type=float,
        default=0.25,
        help="Min. odstep miedzy startem przeplywow (s)",
    )
    parser.add_argument(
        "--max-gap",
        type=float,
        default=1.0,
        help="Max. odstep miedzy startem przeplywow (s)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Ziarno losowosci dla powtarzalnosci testow",
    )
    args = parser.parse_args()

    if args.seed is not None:
        random.seed(args.seed)

    targets = [ip.strip() for ip in args.targets.split(",") if ip.strip()]
    profiles = [p.strip() for p in args.profiles.split(",") if p.strip() in PROFILES]
    if not profiles:
        profiles = ["video", "email", "web"]

    stop_event = threading.Event()
    threads = []

    print(
        "[START] Cele: {0} | Profile: {1} | Skala: {2}x | Seed: {3}".format(
            targets, profiles, args.scale_rate, args.seed
        ),
        flush=True,
    )
    try:
        while True:
            target = random.choice(targets)
            profile = random.choice(profiles)
            gap = random.uniform(args.min_gap, args.max_gap)

            t = threading.Thread(
                target=run_flow,
                args=(target, profile, args.scale_rate, stop_event),
                daemon=True,
            )
            t.start()
            threads = [th for th in threads if th.is_alive()]
            threads.append(t)

            time.sleep(gap)
    except KeyboardInterrupt:
        print("\n[STOP] Zatrzymywanie...", flush=True)
        stop_event.set()
        for th in threads:
            th.join(timeout=1.0)


if __name__ == "__main__":
    main()
