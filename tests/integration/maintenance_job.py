"""Exercise the installed maintenance helper with synthetic identity and service control."""
import argparse
import os
import sys
from pathlib import Path


if (not Path("/.dockerenv").exists() or not Path("/tmp/fixture").is_dir()
        or os.geteuid() == 0 or Path(__file__).resolve().parent != Path("/review/tests/integration")):
    sys.exit("Use the disposable Ubuntu test image")
helper, operation, *params = sys.argv[1:]
assert operation in ("snapshot", "restore") and helper == "/home/cosmos/alpha/.cosmos-ops/cosmos/maintenance.py"
sys.path.insert(0, str(Path(helper).parent))
import maintenance
from check_unit import check_unit

config = maintenance.read_json(maintenance.HERE / "node.json")
check_unit(config["unit"], config["user"], config["home"], config["daemon"])
node = maintenance.Node(config)
node.identity = lambda: {"chain": config["chain_id"], "key_inode": 10, "key_ctime_ns": 11}
calls = []


def control(verb, *args):
    calls.append(verb)
    if verb == "show":
        return "/fixture/10-maintenance.conf" if "DropInPaths" in args else "inactive"
    if verb in ("stop", "start"):
        assert node.block.exists() == (verb == "stop")
        return ""
    if verb == "is-enabled":
        return "enabled"
    assert verb == "is-active"
    return "active"


node.systemctl = control
if operation == "restore":
    node.run(argparse.Namespace(action=operation, archive=params[0]))
else:
    assert params[1] == "cf-r2:snapshots/mainnet"
    node.run(argparse.Namespace(action=operation, output=params[0], prefix=params[1]))
assert calls[-5:] == ["show", "stop", "show", "start", "is-active"]
assert maintenance.read_json(node.data / maintenance.STATE) == {"height": "0", "round": 0, "step": 0}
