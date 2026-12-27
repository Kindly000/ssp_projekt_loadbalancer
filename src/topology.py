from mininet.topo import Topo
from mininet.net import Mininet
from mininet.node import RemoteController, OVSKernelSwitch
from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.link import TCLink
import os


def load_env_file(filename=".env"):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(script_dir, "..", filename),
        os.path.join(script_dir, filename),
        os.path.join(os.getcwd(), filename),
        os.path.join(os.getcwd(), "..", filename),
    ]
    for path in candidates:
        norm_path = os.path.normpath(path)
        if os.path.isfile(norm_path):
            with open(norm_path, "r") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    os.environ.setdefault(key, value)
            break


class MinimalThreeTierTopo(Topo):
    def build(self):
        c1 = self.addSwitch("c1", dpid="0000000000000001", protocols="OpenFlow13")
        c2 = self.addSwitch("c2", dpid="0000000000000002", protocols="OpenFlow13")

        a1 = self.addSwitch("a1", dpid="0000000000000003", protocols="OpenFlow13")
        a2 = self.addSwitch("a2", dpid="0000000000000004", protocols="OpenFlow13")
        e1 = self.addSwitch("e1", dpid="0000000000000005", protocols="OpenFlow13")
        h1 = self.addHost("h1", ip="10.0.0.1/24")
        h2 = self.addHost("h2", ip="10.0.0.2/24")

        a3 = self.addSwitch("a3", dpid="0000000000000006", protocols="OpenFlow13")
        a4 = self.addSwitch("a4", dpid="0000000000000007", protocols="OpenFlow13")
        e2 = self.addSwitch("e2", dpid="0000000000000008", protocols="OpenFlow13")
        h3 = self.addHost("h3", ip="10.0.0.3/24")
        h4 = self.addHost("h4", ip="10.0.0.4/24")

        for core in (c1, c2):
            for agg in (a1, a2, a3, a4):
                self.addLink(core, agg, bw=50)

        for agg in (a1, a2):
            self.addLink(agg, e1, bw=50)
        for agg in (a3, a4):
            self.addLink(agg, e2, bw=50)

        self.addLink(e1, h1)
        self.addLink(e1, h2)
        self.addLink(e2, h3)
        self.addLink(e2, h4)


if __name__ == "__main__":
    setLogLevel("info")
    load_env_file()
    ryu_ip = os.getenv("RYU_IP", "10.0.2.2")
    ryu_port = int(os.getenv("RYU_PORT", "6653"))
    print("Laczenie z kontrolerem Ryu : {}:{}".format(ryu_ip, ryu_port))

    net = Mininet(
        topo=MinimalThreeTierTopo(),
        switch=OVSKernelSwitch,
        controller=lambda name: RemoteController(name, ip=ryu_ip, port=ryu_port),
        autoSetMacs=True,
        link=TCLink,
    )
    net.start()
    CLI(net)
    net.stop()
