#!/usr/bin/python3
"""Emulate only config init and leader. There are no signing or key operations."""
import sys
from pathlib import Path

import yaml


def values(flag):
    return [sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg == flag]


home = Path(values("--home")[0])
if sys.argv[1] == "leader":
    print("Current leader:", (home / "fixture-leader").read_text())
elif sys.argv[1:3] == ["config", "init"]:
    peers = [dict(shardID=i, p2pAddr=host) for i, host in enumerate(values("--cosigner"), 1)]
    cfg = dict(signMode="threshold", thresholdMode=dict(threshold=int(values("--threshold")[0]),
                                                       cosigners=peers),
               chainNodes=[dict(privValAddr=address) for address in values("--node")])
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
else:
    sys.exit(1)
