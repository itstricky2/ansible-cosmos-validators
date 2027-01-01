"""Run only in a disposable Ubuntu test image with networking disabled."""
import base64
import http.client
import json
import ssl
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
FIX = Path("/tmp/fixture")
if (not Path("/.dockerenv").exists() or ROOT != Path("/review")
        or os.environ.get("COSMOS_TEST_CONTAINER") != "1" or os.geteuid() != 0
        or any(line.split()[1] != "lo:" for line in subprocess.check_output(
            ["ip", "-o", "link", "show", "up"], text=True).splitlines())):
    sys.exit("Use the disposable test image with --network=none and an empty /review")
FIX.mkdir()
os.chdir(ROOT)


def put(path, text, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def setup():
    for account in ("cosmos", "fixtureadmin"):
        subprocess.run(["useradd", "-m", account], check=True)
    for name in ("service_facts", "systemd", "get_url", "apt", "ufw", "cloudflare_dns"):
        (FIX / f"{name}.py").symlink_to(Path(__file__).parent / "fixture.py")
    os.environ.update(ANSIBLE_CONFIG=str(ROOT / "tests/ansible.cfg"), ANSIBLE_ACTION_PLUGINS=str(FIX),
                      ANSIBLE_ROLES_PATH=str(ROOT / "roles"), ANSIBLE_FILTER_PLUGINS=str(ROOT / "filter_plugins"),
                      ANSIBLE_NOCOLOR="1", ANSIBLE_PIPELINING="True", ANSIBLE_INVENTORY=str(FIX / "hosts.yml"))
    put("/usr/local/bin/systemctl", """#!/bin/sh
case "$*" in
  *MainPID*) cat /tmp/fixture/pid ;;
  *LoadState*) echo loaded ;;
  *User*) cat /tmp/fixture/owner ;;
  *is-active*) echo active ;;
  *) exit 1 ;;
esac
""", 0o755)
    put(FIX / "owner", "cosmos")
    put(FIX / "state", "running")
    put(FIX / "events", "")
    put(FIX / "version", "29.1.0")
    put(FIX / "chain", "cosmoshub-4")
    variables = dict(ansible_connection="local", ansible_user="fixtureadmin", node_user="cosmos",
                     user_dir="/home/cosmos/{{ inventory_hostname }}", type="sentry",
                     var_file="vars/{{ network }}/{{ chain }}.yml")
    hosts = {"mainnet": {"hosts": {h: {"network": "mainnet"} for h in ("alpha", "beta")}},
             "testnet": {"hosts": {"dev": {"network": "testnet"}}}}
    put(FIX / "hosts.yml", yaml.safe_dump({"all": {"vars": variables, "children": hosts}}))
    for name in ("alpha", "beta", "dev"):
        home = Path("/home/cosmos") / name / ".gaia"
        put(home / "config/config.toml", 'priv_validator_laddr = ""\n')
        put(home / "config/genesis.json", '{"chain_id":"cosmoshub-4"}')
        put(home / "data/upgrade-info.json", '{"name":"v29.1.0","height":12}')
        for release in ("genesis", "upgrades/v29.1.0"):
            put(home / "cosmovisor" / release / "bin/gaiad", "#!/bin/sh\necho 29.1.0\n", 0o755)
        (home / "cosmovisor/current").symlink_to("upgrades/v29.1.0")
    subprocess.run(["chown", "-R", "cosmos:cosmos", "/home/cosmos"], check=True)


class RPC(BaseHTTPRequestHandler):
    height = 50

    def do_GET(self):
        RPC.authorized = bool(self.headers.get("Authorization"))
        RPC.height += 1
        if self.path == "/abci_info":
            result = {"response": {"version": (FIX / "version").read_text()}}
        else:
            result = {"node_info": {"network": (FIX / "chain").read_text()},
                      "sync_info": {"latest_block_height": str(RPC.height), "catching_up": False}}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"result": result}).encode())

    def log_message(self, *args):
        pass


def play(file, options="", error=None, expected=None):
    cmd = ["ansible-playbook", "-i", os.environ["ANSIBLE_INVENTORY"], file + ".yml",
           "-e", "chain=cosmos auto_confirm=true rpc_wait_timeout=1 catch_up_timeout=1 " + options]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=150)
    output = result.stdout
    if (bool(result.returncode) != bool(error) or (error and error not in output)
            or (expected and expected not in output) or "DO_NOT_LOG_THIS_MARKER" in output):
        print(output[-2700:].replace("DO_NOT_LOG_THIS_MARKER", "[marker]"))
        raise AssertionError((file, options.split(" wallet_secret")[0], result.returncode, error, expected))
    print("PASS", file, options.split(" wallet_secret")[0], error or expected or "", flush=True)
    return output


def events():
    return (FIX / "events").read_text().splitlines()


def fleet():
    text = play("upgrade_fleet", "dry_run=true", expected="WILL UPGRADE (2)")
    assert "provider" in text and "cosmoshub-4" in text
    play("upgrade_fleet", "target=alpha dry_run=true", expected="alpha (canary)")
    play("upgrade_fleet", "target=alpha chain=absent dry_run=true", expected="WARNING - no eligible")
    put("vars/mainnet/malformed.yml", "bad: [\n")
    play("upgrade_fleet", "target=alpha chain=malformed dry_run=true", error="Load the selected profile")
    play("upgrade_fleet", "target=alpha network=unknown dry_run=true", error="Define network per host")
    assert not events()


def stage():
    root = Path("/home/cosmos/alpha/.gaia/cosmovisor")
    options = "target=alpha upgrade_mode=stage"
    play("upgrade", options, error="Check the current symlink")
    link = root / "upgrades/alias"
    link.symlink_to("v29.1.0")
    play("upgrade", options + " upgrade_folder=alias", error="Refuse to stage through an alias")
    play("upgrade_fleet", options + " upgrade_folder=future")
    assert not events()
    assert (root / "current").resolve().name == "v29.1.0"
    assert "29.1.0" in (root / "current/bin/gaiad").read_text()
    assert "29.2.0" in (root / "upgrades/future/bin/gaiad").read_text()
    play("main", "target=alpha", error="Provide a current HTTPS snapshot_url")
    play("main", "target=alpha bootstrap_from_genesis=true snapshot_url=https://example.test",
         error="Do not choose both")
    play("main", "target=alpha node_user=fixtureadmin", error="Set up a separate node_user")
    assert not events()


def hotfix():
    put(FIX / "stale", "")
    play("upgrade_fleet", "target=mainnet", error="Verify the application serving requests")
    assert events() == ["alpha restarted"]
    assert "29.2.0" in (Path("/home/cosmos/alpha/.gaia/cosmovisor/current/bin/gaiad")).read_text()
    assert (FIX / "version").read_text() == "29.1.0"
    put(FIX / "state", "stopped")
    play("upgrade_fleet", "target=mainnet", error="configured hotfix target")
    assert events() == ["alpha restarted"]
    put(FIX / "state", "running")
    (FIX / "stale").unlink()
    play("upgrade", "target=alpha")
    assert events() == ["alpha restarted"] * 2
    play("upgrade", "target=alpha")
    assert events() == ["alpha restarted"] * 2


def late():
    options = "target=mainnet upgrade_mode=stage late=true"
    play("upgrade_fleet", options, error="Partial or unexpected switch")
    for host in ("alpha", "beta"):
        link = Path("/home/cosmos") / host / ".gaia/cosmovisor/current"
        put(link / "bin/gaiad", "#!/bin/sh\necho 29.2.0\n", 0o755)
        link.unlink()
        link.symlink_to("genesis")
    put(FIX / "owner", "fixtureadmin")
    play("upgrade_fleet", options, error="Never replace a service under the wrong identity")
    assert not events()
    put(FIX / "owner", "cosmos")
    candidate = Path("/home/cosmos/alpha/.gaia/cosmovisor/upgrades/v29.1.0")
    broken = candidate / "upgrade-info.json"
    broken.mkdir()
    play("upgrade_fleet", options, error="Record the applied upgrade")
    assert (candidate.parents[1] / "current").resolve().name == "genesis"
    assert events() == ["alpha stopped"]
    broken.rmdir()
    put(FIX / "events", "")
    put(FIX / "fail-started", "")
    play("upgrade_fleet", options, error="Simulated service failure")
    assert events() == ["alpha stopped", "alpha started"]
    marker = Path("/home/cosmos/alpha/.gaia/cosmovisor/current/upgrade-info.json")
    assert json.loads(marker.read_text())["height"] == 12
    marker.unlink()
    play("upgrade_fleet", options, error="Read the applied marker")
    put(marker, '{"name":"v29.1.0","height":12}')
    put(FIX / "chain", "wrong")
    play("upgrade_fleet", options, error="Wait for RPC on the expected chain")
    assert len(events()) == 2
    put(FIX / "chain", "cosmoshub-4")
    put(FIX / "version", "29.2.0")
    (FIX / "fail-started").unlink()
    play("upgrade_fleet", options)
    assert events() == ["alpha stopped", "alpha started", "beta stopped", "beta started"]


def support():
    play("tests/integration/account", "node_user=runtimefixture user_dir=/home/runtimefixture")
    runtime = Path("/home/runtimefixture")
    assert runtime.stat().st_mode & 0o777 == 0o700 and (runtime / "fixture").owner() == "runtimefixture"
    play("tests/integration/account", "node_user=runtimefixture user_dir=/home/other",
         error="Choose a dedicated runtime account")
    play("support_chain_horcrux", "target=alpha")
    play("support_chain_horcrux", "target=alpha enable_priv_validator_laddr=false")
    assert not events()
    play("support_chain_horcrux", "target=alpha enable_priv_validator_laddr=true")
    play("support_chain_horcrux", "target=alpha enable_priv_validator_laddr=true")
    assert events() == ["alpha restarted"]
    inventory = yaml.safe_load((FIX / "hosts.yml").read_text())
    inventory["all"]["children"]["mainnet"]["hosts"]["alpha"]["enable_priv_validator_laddr"] = False
    inventory["all"]["children"]["mainnet"]["hosts"]["beta"]["enable_priv_validator_laddr"] = True
    put(FIX / "hosts.yml", yaml.safe_dump(inventory))
    play("support_chain_horcrux", "target=mainnet")
    assert events() == ["alpha restarted", "beta restarted"]
    play("support_scripts", "target=alpha wallet_key=test wallet_secret=DO_NOT_LOG_THIS_MARKER")
    scripts = list(Path("/home/fixtureadmin/scripts").glob("*/cosmos.sh"))
    assert len(scripts) == 4
    for script in scripts:
        assert script.owner() == "fixtureadmin" and "DO_NOT_LOG_THIS_MARKER" not in script.read_text()
    play("support_resync", "target=alpha", error="two independent HTTPS")
    assert not Path("/var/spool/cron/crontabs/cosmos").exists()
    play("support_resync", "target=alpha state_sync_rpc_servers=invalid", error="two independent HTTPS")
    inventory = yaml.safe_load((FIX / "hosts.yml").read_text())
    inventory["all"]["vars"]["state_sync_rpc_servers"] = ["https://one.example.test", "https://two.example.test"]
    put(FIX / "hosts.yml", yaml.safe_dump(inventory))
    play("support_snapshot", "target=alpha", error="Install a compatible cosmprund")
    put("/home/cosmos/alpha/go/bin/cosmprund", "#!/bin/sh\nexit 1\n", 0o755)
    subprocess.run(["chown", "-R", "cosmos:cosmos", "/home/cosmos/alpha/go"], check=True)
    play("support_backup_node", "target=alpha")
    cron = Path("/var/spool/cron/crontabs/cosmos").read_text()
    assert "17 3 * * 1 " in cron and "0 */6 * * * " in cron
    assert Path("/home/cosmos/alpha/.cosmos-ops/cosmos/rpc.json").is_file()
    policy = Path("/etc/sudoers.d/cosmos-cosmos").read_text()
    assert "systemctl start cosmovisor-cosmos" in policy and "systemctl stop cosmovisor-cosmos" in policy
    assert "enable" not in policy and "NOPASSWD: ALL" not in policy
    guard = Path("/etc/systemd/system/cosmovisor-cosmos.service.d/10-maintenance.conf").read_text()
    assert "ConditionPathExists=!/home/cosmos/alpha/.gaia/.maintenance/blocked" in guard


def origin():
    sys.path.insert(0, str(ROOT / "tests"))
    from test_guards import load, render

    cert = "/etc/ssl/certs/ssl-cert-snakeoil.pem"
    key = "/etc/ssl/private/ssl-cert-snakeoil.key"
    # Use Ubuntu's disposable localhost test certificate. Only nginx opens its key.
    play("support_public_endpoints", "target=alpha partner=skip domain=example.test "
         f"origin_certificate={cert} origin_certificate_key={key}", error="Check the origin certificate")
    assert not events()
    base = "roles/support_public_endpoints/"
    variables = load(base + "defaults/main.yml")
    variables.update(origin_certificate=cert, origin_certificate_key=key, custom_port_prefix=122,
                     domain="example.test", rpc="rpc", api="api")
    put("/etc/nginx/nginx.conf", render(base + "templates/nginx_conf.j2", **variables))
    for name, partner in (("rpc", "skip"), ("api", "skip_extra")):
        put("/etc/nginx/sites-enabled/" + name, render(
            base + "templates/" + name + "_nginx_conf.j2", partner=partner, **variables))
    subprocess.run(["htpasswd", "-iBc", "/etc/nginx/.htpasswd", "fixture"], input=b"only-in-tests\n", check=True)
    subprocess.run(["nginx", "-t"], check=True)
    api = HTTPServer(("127.0.0.1", 12217), RPC)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    subprocess.run(["nginx"], check=True)
    context = ssl.create_default_context(cafile=cert)
    for host in ("rpc.example.test", "api.example.test"):
        headers = {"Host": host}
        conn = http.client.HTTPConnection("127.0.0.1", 80, timeout=3)
        conn.request("GET", "/", headers=headers)
        try:
            conn.getresponse()
            raise AssertionError("Plain HTTP was not closed")
        except http.client.RemoteDisconnected:
            pass
        for status in (401, 200):
            if status == 200:
                headers["Authorization"] = "Basic " + base64.b64encode(b"fixture:only-in-tests").decode()
            conn = http.client.HTTPSConnection("localhost", context=context, timeout=5)
            conn.request("GET", "/", headers=headers)
            response = conn.getresponse()
            assert response.status == status, response.status
            response.read()
            conn.close()
        assert not RPC.authorized
    print("PASS nginx validation, plain HTTP rejection, TLS authentication and credential stripping")


def signers(patching=False):
    (FIX / "stat.py").symlink_to(Path(__file__).parent / "fixture.py")
    put(FIX / "pid", str(os.getpid()))
    inventory = yaml.safe_load((FIX / "hosts.yml").read_text())
    names = ("first", "second", "third")
    peers = {name: {"ansible_host": f"127.0.0.{i}"} for i, name in enumerate(names, 1)}
    inventory["all"]["children"]["horcrux_fixture"] = {
        "hosts": peers, "vars": {"nodes": ["tcp://127.0.0.1:12257"], "horcrux_ready_retries": 1}}
    put(FIX / "hosts.yml", yaml.safe_dump(inventory, sort_keys=False))
    cosigners = [dict(shardID=i, p2pAddr=f"tcp://127.0.0.{i}:2222") for i in range(1, 4)]
    old = "tcp://127.0.0.1:12258"
    cfg = dict(signMode="threshold", thresholdMode=dict(threshold=2, cosigners=cosigners),
               chainNodes=[dict(privValAddr=old)], debugAddr="localhost:6001")
    for name in names:
        base = Path("/home/cosmos") / name
        put(base / "go/bin/horcrux", (ROOT / "tests/integration/horcrux.py").read_text(), 0o755)
        put(base / ".horcrux/fixture-leader", "1")
        put(base / ".horcrux/config.yaml", yaml.safe_dump(cfg))
    subprocess.run(["chown", "-R", "cosmos:cosmos", "/home/cosmos"], check=True)
    options = "target=horcrux_fixture"
    if patching:
        put(FIX / "patch", "")
        (FIX / "reboot.py").symlink_to(Path(__file__).parent / "fixture.py")
        play("patch_node", options + " settle_seconds=1", error="Verify service, configured peer set")
    else:
        play("support_horcrux_config", options, error="Verify service, configured peer set")
    assert not events()
    with socket.socket() as listener, socket.create_connection(("127.0.0.1", 12257)):
        listener.bind(("127.0.0.1", 12258))
        listener.listen()
        with socket.create_connection(listener.getsockname()), listener.accept()[0]:
            if patching:
                play("patch_node", "target=alpha,horcrux_fixture settle_seconds=1 patch_serial=100%")
                assert events() == [name + " " + action for name in ("alpha", *names)
                                    for action in ("apt", "reboot")], events()
                return
            leader = Path("/home/cosmos/second/.horcrux/fixture-leader")
            put(leader, "2")
            play("support_horcrux_config", options, error="Cosigners do not agree")
            assert not events()
            put(leader, "1")
            play("support_horcrux_config", options)
            assert events() == [name + " restarted" for name in names]
            play("tests/integration/signers", options)
            for name in names:
                saved = yaml.safe_load((Path("/home/cosmos") / name / ".horcrux/config.yaml").read_text())
                assert saved["debugAddr"] == cfg["debugAddr"]
                assert saved["chainNodes"] == [{"privValAddr": old}, {"privValAddr": "tcp://127.0.0.1:12257"}]


if __name__ == "__main__":
    setup()
    server = HTTPServer(("127.0.0.1", 12257), RPC)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    suites = {"fleet": fleet, "stage": stage, "hotfix": hotfix, "late": late, "support": support,
              "signers": signers, "origin": origin, "patch": lambda: signers(patching=True)}
    suites[sys.argv[1]]()
