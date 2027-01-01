"""Run as root to attribute established TCP connections to the service PID."""
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import yaml


def verify(config, threshold, peers, port, pid, sockets):
    mode = config["thresholdMode"]
    actual = {item["shardID"]: item["p2pAddr"] for item in mode["cosigners"]}
    expected = {i: f"tcp://{host}:{port}" for i, host in enumerate(peers, 1)}
    if (config["signMode"] != "threshold" or mode["threshold"] != threshold
            or actual != expected or len(mode["cosigners"]) != len(peers)):
        raise ValueError("Running signer topology differs from inventory")
    if not config.get("chainNodes") or pid <= 0:
        raise ValueError("No configured sentries or no service process")
    # ss -Hntp state established prints Recv-Q, Send-Q, Local, Peer, Process.
    connections = {line.split()[3] for line in sockets.splitlines()
                   if f"pid={pid}," in line and len(line.split()) >= 5}
    for entry in config["chainNodes"]:
        target = urlsplit(entry["privValAddr"])
        if target.scheme != "tcp" or not target.hostname or not target.port:
            raise ValueError("Invalid sentry endpoint")
        addresses = {addr[4][0] for addr in socket.getaddrinfo(target.hostname, target.port)}
        if not any(f"{ip}:{target.port}" in connections or f"[{ip}]:{target.port}" in connections
                   or f"[::ffff:{ip}]:{target.port}" in connections for ip in addresses):
            raise RuntimeError("A configured sentry connection is not established")


if __name__ == "__main__":
    home, threshold, *peers, port = sys.argv[1:]
    config = yaml.safe_load((Path(home) / ".horcrux/config.yaml").read_text())
    subprocess.run(["systemctl", "is-active", "--quiet", "horcrux"], check=True)
    pid = int(subprocess.check_output(["systemctl", "show", "horcrux", "-p", "MainPID", "--value"]))
    sockets = subprocess.check_output(["ss", "-Hntp", "state", "established"], text=True)
    verify(config, int(threshold), peers, int(port), pid, sockets)
