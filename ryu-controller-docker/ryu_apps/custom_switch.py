#!/usr/bin/env python3
import time
import networkx as nx

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import (
    CONFIG_DISPATCHER,
    MAIN_DISPATCHER,
    DEAD_DISPATCHER,
    set_ev_cls,
)
from ryu.lib import hub
from ryu.lib.packet import arp, ethernet, ether_types, ipv4, packet, tcp, udp
from ryu.ofproto import ofproto_v1_3
from ryu.topology import event
from ryu.topology.api import get_all_link

# --- Parametry algorytmu ---
POLL_INTERVAL = 0.5  # Monitoring i aktualizacja wag co 500 ms
LINK_CAP_BPS = 50.0 * 1e6  # Przepustowosc lacza (50 Mbps)
ELEPHANT_BPS = 15.0 * 1e6  # Prog wykrycia elephant flow (HSP)
CONGESTION_THRESH = 0.65  # Prog obciazenia (65%) uruchamiajacy reroute HSP
FLOW_IDLE_TIMEOUT = 2  # idle_timeout (s) dla regul flow/HSP


class MultipathGroupController(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(MultipathGroupController, self).__init__(*args, **kwargs)
        self.datapaths = {}  # dpid -> datapath
        self.switch_ports = {}  # dpid -> zbior wszystkich portow fizycznych
        self.isl_ports = {}  # dpid -> zbior portow miedzy switchami (LLDP)
        self.down_ports = set()  # zbior (dpid, port_no) zgloszonych jako LINK_DOWN
        self.graph = nx.DiGraph()  # Graf topologii NetworkX
        self.hosts = {}  # ip -> (dpid, port, mac)
        self.elephant_pinned = {}  # flow_id -> (path, last_switch_time)
        self.HSP_COOLDOWN = 4.0  # sekundy blokady przed kolejnym przelaczeniem
        self.HSP_HYSTERESIS = (
            0.15  # nowa sciezka musi byc luzniejsza o min. 15 pkt proc.
        )

        # Tablice grupowe OFPGT_SELECT:
        # (src_dpid, dst_dpid) -> {"gid": int, "weights": {port: w}, "paths": {out_port: [path, ...]}}
        self.groups = {}
        self.next_gid = 1

        # Statystyki portow i przeplywow
        self.prev_port_stats = {}  # (dpid, port) -> (tx_bytes, czas)
        self.port_util = {}  # (dpid, port) -> obciazenie 0.0..1.0
        self.prev_flow_stats = {}  # klucz_przeplywu -> (bytes, czas)

        self.monitor_thread = hub.spawn(self._monitor)

    def _cleanup_switch(self, dpid):
        """Czysci stan pamieci zwiazany z rozlaczonym lub restartowanym switchem."""
        self.datapaths.pop(dpid, None)
        self.switch_ports.pop(dpid, None)
        self.isl_ports.pop(dpid, None)
        if self.graph.has_node(dpid):
            self.graph.remove_node(dpid)

        for key in [k for k in self.down_ports if k[0] == dpid]:
            self.down_ports.discard(key)

        for key in [k for k in self.groups if k[0] == dpid or k[1] == dpid]:
            self.groups.pop(key, None)

        for ip in [ip for ip, loc in self.hosts.items() if loc[0] == dpid]:
            self.hosts.pop(ip, None)

        for key in [k for k in self.prev_port_stats if k[0] == dpid]:
            self.prev_port_stats.pop(key, None)

        for key in [k for k in self.port_util if k[0] == dpid]:
            self.port_util.pop(key, None)

        for key in [k for k in self.prev_flow_stats if k[0] == dpid]:
            self.prev_flow_stats.pop(key, None)

        for fid, (path, _) in list(self.elephant_pinned.items()):
            if dpid in path:
                self.elephant_pinned.pop(fid, None)

        if not self.datapaths:
            self.elephant_pinned.clear()
            self.down_ports.clear()
            self.next_gid = 1

    @set_ev_cls(ofp_event.EventOFPStateChange, DEAD_DISPATCHER)
    def state_change_handler(self, ev):
        dp = ev.datapath
        if dp.id is not None and dp.id in self.datapaths:
            self._cleanup_switch(dp.id)
            self.logger.info("[SWITCH DOWN] dpid=s%d (stan wyczyszczony)", dp.id)

    @set_ev_cls(ofp_event.EventOFPErrorMsg, [CONFIG_DISPATCHER, MAIN_DISPATCHER])
    def error_msg_handler(self, ev):
        msg = ev.msg
        self.logger.error(
            "[OFP ERROR] sw=s%s type=0x%02x code=0x%02x",
            msg.datapath.id,
            msg.type,
            msg.code,
        )

    def add_flow(self, dp, priority, match, actions, idle_timeout=0):
        ofp = dp.ofproto
        parser = dp.ofproto_parser
        inst = [parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, actions)]
        mod = parser.OFPFlowMod(
            datapath=dp,
            priority=priority,
            match=match,
            instructions=inst,
            idle_timeout=idle_timeout,
        )
        dp.send_msg(mod)

    #
    # 1. Pobranie informacji na temat przelacznikow oraz portow
    #
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        ofp, parser = dp.ofproto, dp.ofproto_parser

        self._cleanup_switch(dp.id)
        dp.send_msg(
            parser.OFPGroupMod(
                datapath=dp,
                command=ofp.OFPGC_DELETE,
                type_=ofp.OFPGT_SELECT,
                group_id=ofp.OFPG_ALL,
            )
        )
        dp.send_msg(parser.OFPBarrierRequest(dp))

        self.datapaths[dp.id] = dp
        self.switch_ports[dp.id] = set()
        self.isl_ports[dp.id] = set()
        self.graph.add_node(dp.id)

        dp.send_msg(parser.OFPPortDescStatsRequest(dp, 0))

        # LLDP (110), odrzuc IPv6 (100), ARP (90) i table-miss (0) do kontrolera
        ctrl = [parser.OFPActionOutput(ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)]
        self.add_flow(dp, 110, parser.OFPMatch(eth_type=0x88CC), ctrl)
        self.add_flow(dp, 100, parser.OFPMatch(eth_type=0x86DD), [])
        self.add_flow(dp, 90, parser.OFPMatch(eth_type=0x0806), ctrl)
        self.add_flow(dp, 0, parser.OFPMatch(), ctrl)

    @set_ev_cls(ofp_event.EventOFPPortDescStatsReply, MAIN_DISPATCHER)
    def port_desc_reply(self, ev):
        dp = ev.msg.datapath
        self.switch_ports[dp.id] = {
            p.port_no for p in ev.msg.body if p.port_no <= dp.ofproto.OFPP_MAX
        }

    #
    # 2. Budowa topologii sieci i obsluga awarii lacz
    #
    def _merge_links(self):
        """Dopisuje wykryte krawedzie LLDP bez kasowania istniejacych i z pominieciem portow DOWN."""
        changed = False
        for dpid in list(self.datapaths.keys()):
            if not self.graph.has_node(dpid):
                self.graph.add_node(dpid)

        for link in get_all_link(self):
            s_dp, s_p = link.src.dpid, link.src.port_no
            d_dp, d_p = link.dst.dpid, link.dst.port_no
            if s_dp not in self.datapaths or d_dp not in self.datapaths:
                continue
            if (s_dp, s_p) in self.down_ports or (d_dp, d_p) in self.down_ports:
                continue
            if not self.graph.has_edge(s_dp, d_dp):
                changed = True
            self.graph.add_edge(s_dp, d_dp, port=s_p)
            self.isl_ports.setdefault(s_dp, set()).add(s_p)
        return changed

    @set_ev_cls(event.EventLinkAdd)
    def _on_topology_change(self, ev):
        self._merge_links()

        self.logger.info(
            "[TOPO] nodes=%s edges=%d",
            list(self.graph.nodes()),
            self.graph.number_of_edges(),
        )

        # Po zmianie topologii zaktualizuj istniejace grupy
        for src_dpid, dst_dpid in list(self.groups.keys()):
            self._sync_group(src_dpid, dst_dpid, force_add=False)

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def port_status_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath
        ofp = dp.ofproto
        port_no = msg.desc.port_no
        if port_no > ofp.OFPP_MAX:
            return

        is_down = (
            msg.reason == ofp.OFPPR_DELETE
            or bool(msg.desc.state & ofp.OFPPS_LINK_DOWN)
            or bool(msg.desc.config & ofp.OFPPC_PORT_DOWN)
        )

        if not is_down:
            self.down_ports.discard((dp.id, port_no))
            self.switch_ports.setdefault(dp.id, set()).add(port_no)
            if self._merge_links():
                self.logger.info(
                    "[LINK UP] sw=s%d port=%d | edges=%d",
                    dp.id,
                    port_no,
                    self.graph.number_of_edges(),
                )
                for src_dpid, dst_dpid in list(self.groups.keys()):
                    self._sync_group(src_dpid, dst_dpid, force_add=False)
            return

        self.down_ports.add((dp.id, port_no))
        if msg.reason == ofp.OFPPR_DELETE:
            self.switch_ports.get(dp.id, set()).discard(port_no)
            self.isl_ports.get(dp.id, set()).discard(port_no)

        removed = []
        for u, v, data in list(self.graph.edges(data=True)):
            if u == dp.id and data.get("port") == port_no:
                self.graph.remove_edge(u, v)
                removed.append((u, v))
                if self.graph.has_edge(v, u):
                    self.graph.remove_edge(v, u)
                    removed.append((v, u))

        self.port_util.pop((dp.id, port_no), None)
        self.prev_port_stats.pop((dp.id, port_no), None)

        if not removed:
            return

        self.logger.warning(
            "[LINK DOWN] sw=s%d port=%d removed=%s | edges=%d",
            dp.id,
            port_no,
            removed,
            self.graph.number_of_edges(),
        )

        for src_dpid, dst_dpid in list(self.groups.keys()):
            self._sync_group(src_dpid, dst_dpid, force_add=False)

        # Natychmiastowe przeliczenie przypietych elephant flows dotknietych awaria
        now = time.monotonic()
        removed_set = set(removed)
        failover_reserved = {}
        est_load = ELEPHANT_BPS / LINK_CAP_BPS

        for flow_id, (old_path, _) in list(self.elephant_pinned.items()):
            uses_removed = any(
                (u, v) in removed_set for u, v in zip(old_path, old_path[1:])
            )
            if not uses_removed and self._is_path_valid(old_path):
                continue

            src_ip, dst_ip, proto, sport, dport = flow_id
            if dst_ip not in self.hosts or not old_path:
                self.elephant_pinned.pop(flow_id, None)
                continue

            src_dpid = old_path[0]
            dst_dpid, dst_port, _ = self.hosts[dst_ip]
            if src_dpid == dst_dpid:
                self.elephant_pinned.pop(flow_id, None)
                continue

            try:
                paths = list(nx.all_shortest_paths(self.graph, src_dpid, dst_dpid))
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                self.elephant_pinned.pop(flow_id, None)
                continue

            best_path = min(
                paths,
                key=lambda p: self._path_load_with_reserved(p, failover_reserved),
            )
            fields = {
                "eth_type": 0x0800,
                "ipv4_src": src_ip,
                "ipv4_dst": dst_ip,
            }
            if proto is not None:
                fields["ip_proto"] = proto
            if proto == 17 and sport is not None and dport is not None:
                fields.update({"udp_src": sport, "udp_dst": dport})
            elif proto == 6 and sport is not None and dport is not None:
                fields.update({"tcp_src": sport, "tcp_dst": dport})

            if self._install_explicit_path(best_path, fields, dst_port, priority=50):
                self.elephant_pinned[flow_id] = (best_path, now)
                for u, v in zip(best_path, best_path[1:]):
                    if self.graph.has_edge(u, v):
                        out_p = self.graph[u][v]["port"]
                        failover_reserved[(u, out_p)] = (
                            failover_reserved.get((u, out_p), 0.0) + est_load
                        )
                self.logger.info(
                    "[HSP FAILOVER] %s:%s->%s:%s przeliczony na %s",
                    src_ip,
                    sport,
                    dst_ip,
                    dport,
                    best_path,
                )

    #
    # 3. Obsluga Group Tables
    #
    def _is_path_valid(self, path):
        if not path or len(path) < 2:
            return False
        return all(self.graph.has_edge(u, v) for u, v in zip(path, path[1:]))

    def _path_load(self, path):
        if not path or len(path) < 2:
            return 0.0
        max_load = 0.0
        for u, v in zip(path, path[1:]):
            if not self.graph.has_edge(u, v):
                return 1.0
            out_p = self.graph[u][v]["port"]
            load = self.port_util.get((u, out_p), 0.0)
            if load > max_load:
                max_load = load
        return max_load

    def _compute_next_hop_weights(self, src_dpid, dst_dpid):
        """Wyznacza porty wyjsciowe i wagi (5..100) dla OFPGT_SELECT."""
        try:
            paths = list(nx.all_shortest_paths(self.graph, src_dpid, dst_dpid))
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            self.logger.warning(
                "[NO PATH] s%d -> s%d | edges=%d",
                src_dpid,
                dst_dpid,
                self.graph.number_of_edges(),
            )
            return {}, {}

        # Grupujemy sciezki po pierwszym porcie wyjsciowym na switchu src_dpid
        port_paths = {}
        for p in paths:
            if len(p) >= 2 and self.graph.has_edge(src_dpid, p[1]):
                out_port = self.graph[src_dpid][p[1]]["port"]
                port_paths.setdefault(out_port, []).append(p)

        weights = {}
        for out_port, plist in port_paths.items():
            # Dla danego next-hop bierzemy najmniej obciazona sciezke do celu
            min_load = min(self._path_load(p) for p in plist)
            # Waga odwrotnie proporcjonalna do obciazenia (min 5, max 100)
            w = int(round((1.0 - min_load) * 100.0))
            weights[out_port] = max(5, min(100, w))

        return weights, port_paths

    def _sync_group(self, src_dpid, dst_dpid, force_add=False):
        """Tworzy (OFPGC_ADD) lub aktualizuje (OFPGC_MODIFY) grupe OFPGT_SELECT."""
        dp = self.datapaths.get(src_dpid)
        if not dp or src_dpid == dst_dpid:
            return None

        weights, port_paths = self._compute_next_hop_weights(src_dpid, dst_dpid)
        if not weights:
            return None

        ofp, parser = dp.ofproto, dp.ofproto_parser
        key = (src_dpid, dst_dpid)
        is_new = key not in self.groups

        if is_new:
            gid = self.next_gid
            self.next_gid += 1
            self.groups[key] = {"gid": gid, "weights": {}, "paths": port_paths}
            cmd = ofp.OFPGC_ADD
        else:
            gid = self.groups[key]["gid"]
            self.groups[key]["paths"] = port_paths
            if not force_add and self.groups[key]["weights"] == weights:
                return gid
            cmd = ofp.OFPGC_ADD if force_add else ofp.OFPGC_MODIFY

        buckets = []
        for out_port in sorted(weights.keys()):
            w = weights[out_port]
            actions = [parser.OFPActionOutput(out_port)]
            buckets.append(
                parser.OFPBucket(
                    weight=w,
                    watch_port=ofp.OFPP_ANY,
                    watch_group=ofp.OFPG_ANY,
                    actions=actions,
                )
            )

        mod = parser.OFPGroupMod(
            datapath=dp,
            command=cmd,
            type_=ofp.OFPGT_SELECT,
            group_id=gid,
            buckets=buckets,
        )
        dp.send_msg(mod)
        if cmd == ofp.OFPGC_ADD:
            dp.send_msg(parser.OFPBarrierRequest(dp))

        self.groups[key]["weights"] = dict(weights)

        if is_new:
            self.logger.info(
                "[GROUP ADD] sw=s%d -> dst=s%d gid=%d weights=%s",
                src_dpid,
                dst_dpid,
                gid,
                weights,
            )
        return gid

    #
    # 4. Obsluga pakietow przychodzacych (np. ARP)
    #
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath
        in_port = msg.match["in_port"]
        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if not eth or eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        if eth.ethertype == ether_types.ETH_TYPE_ARP:
            self._handle_arp(dp, in_port, eth, pkt.get_protocol(arp.arp), msg.data)
        elif eth.ethertype == ether_types.ETH_TYPE_IP:
            self._handle_ipv4(dp, in_port, eth, pkt, msg.data)

    def _handle_arp(self, dp, in_port, eth, arp_pkt, raw_data):
        if not arp_pkt or in_port in self.isl_ports.get(dp.id, set()):
            return

        if arp_pkt.src_ip != "0.0.0.0":
            self.hosts[arp_pkt.src_ip] = (dp.id, in_port, arp_pkt.src_mac)
        ofp = dp.ofproto

        if arp_pkt.opcode == arp.ARP_REQUEST:
            if arp_pkt.dst_ip in self.hosts:
                _, _, dst_mac = self.hosts[arp_pkt.dst_ip]
                reply = packet.Packet()
                reply.add_protocol(
                    ethernet.ethernet(
                        ethertype=ether_types.ETH_TYPE_ARP, dst=eth.src, src=dst_mac
                    )
                )
                reply.add_protocol(
                    arp.arp(
                        opcode=arp.ARP_REPLY,
                        src_mac=dst_mac,
                        src_ip=arp_pkt.dst_ip,
                        dst_mac=arp_pkt.src_mac,
                        dst_ip=arp_pkt.src_ip,
                    )
                )
                reply.serialize()
                self._send_out(dp, ofp.OFPP_CONTROLLER, [in_port], reply.data)
            else:
                for sw_id, sw_dp in list(self.datapaths.items()):
                    edge = self.switch_ports.get(sw_id, set()) - self.isl_ports.get(
                        sw_id, set()
                    )
                    ports = [p for p in edge if not (sw_id == dp.id and p == in_port)]
                    if ports:
                        self._send_out(
                            sw_dp, sw_dp.ofproto.OFPP_CONTROLLER, ports, raw_data
                        )

        elif arp_pkt.opcode == arp.ARP_REPLY and arp_pkt.dst_ip in self.hosts:
            dst_dpid, dst_port, _ = self.hosts[arp_pkt.dst_ip]
            if dst_dpid in self.datapaths:
                self._send_out(
                    self.datapaths[dst_dpid], ofp.OFPP_CONTROLLER, [dst_port], raw_data
                )

    def _handle_ipv4(self, dp, in_port, eth, pkt, raw_data):
        ip_pkt = pkt.get_protocol(ipv4.ipv4)
        if not ip_pkt:
            return

        if in_port not in self.isl_ports.get(dp.id, set()) and ip_pkt.src != "0.0.0.0":
            self.hosts[ip_pkt.src] = (dp.id, in_port, eth.src)
        if ip_pkt.dst not in self.hosts:
            return

        dst_dpid, dst_port, _ = self.hosts[ip_pkt.dst]
        ofp, parser = dp.ofproto, dp.ofproto_parser

        # Budujemy klucz 5-tuple dla sledzenia pojedynczego przeplywu (potrzebne dla HSP)
        match_fields = {
            "eth_type": 0x0800,
            "ipv4_src": ip_pkt.src,
            "ipv4_dst": ip_pkt.dst,
            "ip_proto": ip_pkt.proto,
        }
        u = pkt.get_protocol(udp.udp)
        t = pkt.get_protocol(tcp.tcp)
        if u:
            match_fields.update({"udp_src": u.src_port, "udp_dst": u.dst_port})
        elif t:
            match_fields.update({"tcp_src": t.src_port, "tcp_dst": t.dst_port})

        match = parser.OFPMatch(**match_fields)

        if dp.id == dst_dpid:
            # Host docelowy podlaczony bezposrednio do tego samego switcha
            actions = [parser.OFPActionOutput(dst_port)]
            self.add_flow(
                dp,
                priority=20,
                match=match,
                actions=actions,
                idle_timeout=FLOW_IDLE_TIMEOUT,
            )
            self._send_out(dp, in_port, [dst_port], raw_data)
            return

        # Wielosciezkowosc: instalujemy/aktualizujemy grupe OFPGT_SELECT i kierujemy do niej ruch
        gid = self._sync_group(dp.id, dst_dpid, force_add=False)
        if gid is None:
            return

        # Regula kieruje przeplyw do grupy z wagami (priority=20)
        group_action = [parser.OFPActionGroup(gid)]
        self.add_flow(
            dp,
            priority=20,
            match=match,
            actions=group_action,
            idle_timeout=FLOW_IDLE_TIMEOUT,
        )

        # Pierwszy pakiet wysylamy przez te sama grupe, aby nie robic obejscia w kontrolerze
        dp.send_msg(
            parser.OFPPacketOut(
                datapath=dp,
                buffer_id=ofp.OFP_NO_BUFFER,
                in_port=in_port,
                actions=group_action,
                data=raw_data,
            )
        )

    def _install_explicit_path(self, path, match_fields, dst_port, priority=50):
        """Instaluje sztywna sciezke (np. po wykryciu elephant flow w HSP)."""
        if not self._is_path_valid(path):
            return False

        for i in range(len(path) - 1, -1, -1):
            sw = path[i]
            dp = self.datapaths.get(sw)
            if not dp:
                continue
            out_port = (
                dst_port if i == len(path) - 1 else self.graph[sw][path[i + 1]]["port"]
            )
            match = dp.ofproto_parser.OFPMatch(**match_fields)
            actions = [dp.ofproto_parser.OFPActionOutput(out_port)]
            self.add_flow(
                dp,
                priority=priority,
                match=match,
                actions=actions,
                idle_timeout=FLOW_IDLE_TIMEOUT,
            )
        return True

    def _send_out(self, dp, in_port, ports, data):
        parser = dp.ofproto_parser
        actions = [parser.OFPActionOutput(p) for p in ports]
        dp.send_msg(
            parser.OFPPacketOut(
                datapath=dp,
                buffer_id=dp.ofproto.OFP_NO_BUFFER,
                in_port=in_port,
                actions=actions,
                data=data,
            )
        )

    # =========================================================================
    # 5. MONITORING CO 500 MS: AKTUALIZACJA WAG W GRUPACH + DETEKCJA HSP
    # =========================================================================
    def _monitor(self):
        while True:
            hub.sleep(POLL_INTERVAL)
            try:
                # 1) Pobierz statystyki portow i przeplywow
                edge_dpids = {loc[0] for loc in self.hosts.values()}
                for dpid, dp in list(self.datapaths.items()):
                    ofp, parser = dp.ofproto, dp.ofproto_parser
                    dp.send_msg(parser.OFPPortStatsRequest(dp, 0, ofp.OFPP_ANY))
                    if dpid in edge_dpids:
                        dp.send_msg(parser.OFPFlowStatsRequest(dp))

                # 2) Przelicz i zaktualizuj wagi we wszystkich tablicach grupowych OFPGT_SELECT
                for src_dpid, dst_dpid in list(self.groups.keys()):
                    self._sync_group(src_dpid, dst_dpid, force_add=False)
            except Exception as exc:
                self.logger.exception("[MONITOR ERROR] %s", exc)

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def port_stats_reply(self, ev):
        dp = ev.msg.datapath
        now = time.monotonic()
        for stat in ev.msg.body:
            if stat.port_no > dp.ofproto.OFPP_MAX:
                continue
            key = (dp.id, stat.port_no)
            tx_bytes = stat.tx_bytes
            prev = self.prev_port_stats.get(key)
            self.prev_port_stats[key] = (tx_bytes, now)
            if prev is None:
                continue
            prev_b, prev_t = prev
            dt = now - prev_t
            db = tx_bytes - prev_b
            if dt < 0.05 or db < 0:
                continue
            bps = (db * 8.0) / dt
            self.port_util[key] = min(1.0, max(0.0, bps / LINK_CAP_BPS))

    def _path_load_with_reserved(self, path, reserved_load):
        if not path or len(path) < 2:
            return 0.0
        max_load = 0.0
        for u, v in zip(path, path[1:]):
            if not self.graph.has_edge(u, v):
                return float("inf")
            out_p = self.graph[u][v]["port"]
            load = self.port_util.get((u, out_p), 0.0) + reserved_load.get(
                (u, out_p), 0.0
            )
            if load > max_load:
                max_load = load
        return max_load

    @set_ev_cls(ofp_event.EventOFPFlowStatsReply, MAIN_DISPATCHER)
    def flow_stats_reply_handler(self, ev):
        dpid = ev.msg.datapath.id
        now = time.monotonic()
        reserved_load = {}

        for stat in ev.msg.body:
            m = stat.match
            if (
                stat.priority not in (20, 50)
                or "ipv4_dst" not in m
                or "ipv4_src" not in m
            ):
                continue

            src_ip = m["ipv4_src"]
            dst_ip = m["ipv4_dst"]
            proto = m["ip_proto"] if "ip_proto" in m else None
            sport = (
                m["udp_src"]
                if "udp_src" in m
                else (m["tcp_src"] if "tcp_src" in m else None)
            )
            dport = (
                m["udp_dst"]
                if "udp_dst" in m
                else (m["tcp_dst"] if "tcp_dst" in m else None)
            )

            fkey = (dpid, stat.priority, src_ip, dst_ip, proto, sport, dport)
            flow_id = (src_ip, dst_ip, proto, sport, dport)

            prev = self.prev_flow_stats.get(fkey)
            # Zawsze zapisujemy aktualny stan, zeby pozniejsze continue nie psulo pomiaru dt
            self.prev_flow_stats[fkey] = (stat.byte_count, now)

            if prev is None:
                continue

            prev_b, prev_t = prev
            dt = now - prev_t
            db = stat.byte_count - prev_b
            if dt < 0.1 or db < 0:
                continue

            bps = (db * 8.0) / dt

            # HSP: wykryto elephant flow
            if bps >= ELEPHANT_BPS and dst_ip in self.hosts:
                dst_dpid, dst_port, _ = self.hosts[dst_ip]
                if dpid == dst_dpid:
                    continue

                pinned = self.elephant_pinned.get(flow_id)
                need_failover = bool(pinned and not self._is_path_valid(pinned[0]))

                # 1. Cooldown: nie przelaczaj swiezo przypietego flow (chyba ze jego sciezka padla)
                if (
                    pinned
                    and not need_failover
                    and (now - pinned[1]) < self.HSP_COOLDOWN
                ):
                    continue

                try:
                    paths = list(nx.all_shortest_paths(self.graph, dpid, dst_dpid))
                except (nx.NetworkXNoPath, nx.NodeNotFound):
                    continue
                if not paths or (len(paths) < 2 and not need_failover):
                    continue

                # 2. Liczymy obciazenie z uwzglednieniem juz rozdysponowanego pasma w tym cyklu
                scored = [
                    (p, self._path_load_with_reserved(p, reserved_load)) for p in paths
                ]
                best_path, best_load = min(scored, key=lambda x: x[1])
                worst_load = max(x[1] for x in scored)

                if worst_load < CONGESTION_THRESH and not need_failover:
                    continue

                # 3. Histereza: jesli flow ma juz sprawna sciezke, przenies tylko gdy nowa jest wyraznie luzniejsza
                if pinned and not need_failover:
                    cur_path = pinned[0]
                    if best_path == cur_path:
                        continue
                    cur_load = self._path_load_with_reserved(cur_path, reserved_load)
                    if (cur_load - best_load) < self.HSP_HYSTERESIS:
                        continue

                fields = {
                    "eth_type": 0x0800,
                    "ipv4_src": src_ip,
                    "ipv4_dst": dst_ip,
                }
                if proto is not None:
                    fields["ip_proto"] = proto
                if "udp_src" in m:
                    fields.update({"udp_src": m["udp_src"], "udp_dst": m["udp_dst"]})
                elif "tcp_src" in m:
                    fields.update({"tcp_src": m["tcp_src"], "tcp_dst": m["tcp_dst"]})

                if not self._install_explicit_path(
                    best_path, fields, dst_port, priority=50
                ):
                    continue

                self.elephant_pinned[flow_id] = (best_path, now)

                # 4. Doliczamy pasmo tego flow do wybranej sciezki, zeby kolejny flow wybral inna
                add_load = bps / LINK_CAP_BPS
                for u, v in zip(best_path, best_path[1:]):
                    if self.graph.has_edge(u, v):
                        out_p = self.graph[u][v]["port"]
                        reserved_load[(u, out_p)] = (
                            reserved_load.get((u, out_p), 0.0) + add_load
                        )

                self.logger.info(
                    "[HSP] Elephant %s:%s->%s:%s (%.1f Mbps) przypiety do %s (best_load=%.0f%%, worst=%.0f%%)",
                    src_ip,
                    sport,
                    dst_ip,
                    dport,
                    bps / 1e6,
                    best_path,
                    best_load * 100.0,
                    worst_load * 100.0,
                )
