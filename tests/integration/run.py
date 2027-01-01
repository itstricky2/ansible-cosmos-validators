"""Run only in a disposable Ubuntu test image with networking disabled."""
import base64
import hashlib
import http.client
import json
import ssl
import os
import shlex
import shutil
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


def runtime(host):
    return "cosmos" if host == "alpha" else "cosmos" + host


def own_home(host):
    home = Path("/home/cosmos") / host
    account = runtime(host)
    subprocess.run(["chown", "-R", f"{account}:{account}", str(home)], check=True)
    home.chmod(0o700)


def setup():
    subprocess.run(["useradd", "-m", "fixtureadmin"], check=True)
    Path("/home/cosmos").mkdir()
    for host in ("alpha", "beta", "dev", "first", "second", "third"):
        subprocess.run(["useradd", "-m", "-d", "/home/cosmos/" + host, "-s", "/usr/sbin/nologin",
                        runtime(host)], check=True)
    for name in ("service_facts", "systemd", "get_url", "apt", "ufw", "cloudflare_dns"):
        (FIX / f"{name}.py").symlink_to(Path(__file__).parent / "fixture.py")
    os.environ.update(ANSIBLE_CONFIG=str(ROOT / "tests/ansible.cfg"), ANSIBLE_ACTION_PLUGINS=str(FIX),
                      ANSIBLE_ROLES_PATH=str(ROOT / "roles"), ANSIBLE_FILTER_PLUGINS=str(ROOT / "filter_plugins"),
                      ANSIBLE_NOCOLOR="1", ANSIBLE_PIPELINING="True", ANSIBLE_INVENTORY=str(FIX / "hosts.yml"))
    put("/usr/bin/systemctl", """#!/bin/sh
case "$*" in
  *ExecStart*)
    if [ -f /tmp/fixture/uninstalled ]; then echo "LoadState=not-found"; exit 4; fi
    owner=$(id -un)
    [ ! -f /tmp/fixture/owner ] || owner=$(cat /tmp/fixture/owner)
    base=$HOME
    [ ! -f /tmp/fixture/old-home ] || base=/home/fixtureadmin
    case "$*" in
      *horcrux*) program=horcrux; args="start --home $base/.horcrux" ;;
      *) program=cosmovisor; args="run start --home=$base/.gaia" ;;
    esac
    exe=$base/go/bin/$program
    echo "LoadState=loaded"
    if [ -f /tmp/fixture/vendor ]; then
      echo "FragmentPath=/usr/lib/systemd/system/$2.service"
    else
      echo "FragmentPath=/etc/systemd/system/$2.service"
    fi
    echo "User=$owner"
    echo "Group="
    echo "MainPID=0"
    echo "NeedDaemonReload=no"
    echo "Environment=DO_NOT_LOG_THIS_MARKER=synthetic DAEMON_HOME=$base/.gaia DAEMON_NAME=gaiad"
    echo "ExecStart={ path=$exe ; argv[]=$exe $args ; ignore_errors=no ; }"
    ;;
  *ActiveState,MainPID*)
    if [ -f /tmp/fixture/still-running ]; then
      echo "ActiveState=active"
      echo "MainPID=42"
    else
      echo "ActiveState=inactive"
      echo "MainPID=0"
    fi
    ;;
  *MainPID*) cat /tmp/fixture/pid ;;
  *LoadState,User,*)
    if [ -f /tmp/fixture/owner ]; then
      echo "User=$(cat /tmp/fixture/owner)"
      echo "LoadState=loaded"
      echo "NeedDaemonReload=no"
    else
      echo "LoadState=not-found"
      exit 4
    fi
    ;;
  *LoadState*) echo loaded ;;
  *User*) cat /tmp/fixture/owner ;;
  *is-active*)
    if [ -f /tmp/fixture/inactive ]; then echo inactive; exit 3; fi
    echo active ;;
  *) exit 1 ;;
esac
""", 0o755)
    put(FIX / "state", "running")
    put(FIX / "events", "")
    put(FIX / "version", "29.1.0")
    put(FIX / "chain", "cosmoshub-4")
    variables = dict(ansible_connection="local", ansible_user="fixtureadmin", node_user="cosmos",
                     user_dir="/home/cosmos/{{ inventory_hostname }}", type="sentry",
                     var_file="vars/{{ network }}/{{ chain }}.yml")
    hosts = {"mainnet": {"hosts": {
                 h: {"network": "mainnet", "node_user": runtime(h)} for h in ("alpha", "beta")}},
             "testnet": {"hosts": {"dev": {"network": "testnet", "node_user": runtime("dev")}}}}
    put(FIX / "hosts.yml", yaml.safe_dump({"all": {"vars": variables, "children": hosts}}))
    for name in ("alpha", "beta", "dev"):
        home = Path("/home/cosmos") / name / ".gaia"
        put(home / "config/config.toml", 'priv_validator_laddr = ""\n')
        put(home / "config/genesis.json", '{"chain_id":"cosmoshub-4"}')
        put(home / "data/upgrade-info.json", '{"name":"v29.1.0","height":12}')
        for release in ("genesis", "upgrades/v29.1.0"):
            put(home / "cosmovisor" / release / "bin/gaiad", "#!/bin/sh\necho 29.1.0\n", 0o755)
        (home / "cosmovisor/current").symlink_to("upgrades/v29.1.0")
        own_home(name)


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


def play(file, options="", error=None, expected=None, operator=False):
    cmd = ["ansible-playbook", "-i", os.environ["ANSIBLE_INVENTORY"], file + ".yml",
           "-e", "chain=cosmos auto_confirm=true rpc_wait_timeout=1 catch_up_timeout=1 " + options]
    if operator:
        env = [f"{k}={v}" for k, v in os.environ.items() if k.startswith("ANSIBLE_") or
               k in ("PATH", "COSMOS_TEST_CONTAINER")]
        cmd = ["sudo", "-nH", "-u", "fixtureadmin", "/usr/bin/env", *env, *cmd]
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
    play("upgrade", options + " upgrade_folder=future binary_checksum_measured=true",
         error="independent trusted source")
    play("upgrade", options, error="Check the current symlink")
    link = root / "upgrades/alias"
    link.symlink_to("v29.1.0")
    play("upgrade", options + " upgrade_folder=alias", error="Refuse to stage through an alias")
    play("upgrade_fleet", options + " upgrade_folder=future")
    assert not events()
    assert (root / "current").resolve().name == "v29.1.0"
    assert "29.1.0" in (root / "current/bin/gaiad").read_text()
    assert "29.2.0" in (root / "upgrades/future/bin/gaiad").read_text()
    play("main", "target=alpha", error="already holds a node")
    play("main", "target=alpha reset_node=true", error="Provide a current HTTPS snapshot_url")
    play("main", "target=alpha reset_node=true bootstrap_from_genesis=true snapshot_url=https://example.test",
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
    # A staged executable can report the expected version even if its bytes changed.
    candidate = Path("/home/cosmos/alpha/.gaia/cosmovisor/upgrades/v29.1.0/bin/gaiad")
    approved = "sha256:" + hashlib.sha256(candidate.read_bytes()).hexdigest()
    raw = options + f" binary_checksum_measured=true binary_checksum={approved}"
    archive = options + " binary_checksum_measured=true binary_processing=targz"
    archive_digest = "sha256:" + hashlib.sha256(b"synthetic archive").hexdigest()
    archive += f" binary_checksum={archive_digest} verified_binary_checksum={archive_digest}"
    archive += f" binary_member_checksum={approved}"
    put(candidate, "#!/bin/sh\ntouch /home/cosmos/alpha/unchecked-staged\necho 29.2.0\n", 0o755)
    play("upgrade_fleet", raw + " dry_run=true", error="independent trusted source")
    play("upgrade_fleet", raw + f" verified_binary_checksum={approved}", error="executable checksum")
    play("upgrade_fleet", archive, error="executable checksum")
    assert not events() and not Path("/home/cosmos/alpha/unchecked-staged").exists()
    put(candidate, "#!/bin/sh\necho 29.2.0\n", 0o755)
    play("upgrade_fleet", archive + " dry_run=true", expected="WILL UPGRADE (2)")
    assert not events()
    put(FIX / "owner", "fixtureadmin")
    play("upgrade_fleet", options, error="Never replace a service under the wrong identity")
    assert not events()
    (FIX / "owner").unlink()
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
    play("upgrade_fleet", archive)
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
    before_snapshot = events()
    play("support_snapshot", "target=alpha", error="Install a compatible cosmprund")
    put("/home/cosmos/alpha/go/bin/cosmprund", "#!/bin/sh\nexit 1\n", 0o755)
    subprocess.run(["chown", "-R", "cosmos:cosmos", "/home/cosmos/alpha/go"], check=True)
    play("support_backup_node", "target=alpha", error="with prune and db-info")
    put("/home/cosmos/alpha/go/bin/cosmprund", "#!/bin/sh\nprintf '  prune\\n  db-info\\n'\n", 0o755)
    play("support_backup_node", "target=alpha", error="Configure the snapshot remote")
    play("support_snapshot", "target=alpha snapshot_endpoint=https://example.test", error="rclone remote")
    play("support_snapshot", "target=alpha snapshot_dir=/home/cosmos/alpha/.gaia/data/snap",
         error="Keep the job directory away")
    play("support_backup_node", "target=alpha snapshot_profile=fixture", error="HTTPS genesis_endpoint")
    assert not Path("/var/spool/cron/crontabs/cosmos").exists()
    assert events() == before_snapshot
    home = Path("/home/cosmos/alpha")
    put(home / ".config/rclone/rclone.conf", f"[cf-r2]\ntype = alias\nremote = {home}/store\n", 0o600)
    put(home / "go/bin/cosmprund", """#!/bin/sh
case "$1" in
  --help) printf '  prune\\n  db-info\\n' ;;
  prune) exit 0 ;;
  db-info) echo '{"last_block_height":42}' ;;
  *) exit 1 ;;
esac
""", 0o755)
    put(home / ".gaia/data/application.db/db", "fixture")
    put(home / ".gaia/data/priv_validator_state.json", '{"height":"0","round":0,"step":0}')
    put(home / ".gaia/wasm/code", "fixture")
    (home / "store/snapshots/mainnet").mkdir(parents=True)
    own_home("alpha")
    play("support_backup_node", "target=alpha")
    cron = Path("/var/spool/cron/crontabs/cosmos").read_text()
    assert "17 3 * * 1 " in cron and "0 */6 * * * " in cron
    assert Path("/home/cosmos/alpha/.cosmos-ops/cosmos/rpc.json").is_file()
    policy = Path("/etc/sudoers.d/cosmos-cosmos").read_text()
    assert "systemctl start cosmovisor-cosmos" in policy and "systemctl stop cosmovisor-cosmos" in policy
    assert "enable" not in policy and "NOPASSWD: ALL" not in policy
    guard = Path("/etc/systemd/system/cosmovisor-cosmos.service.d/10-maintenance.conf").read_text()
    assert "ConditionPathExists=!/home/cosmos/alpha/.gaia/.maintenance/blocked" in guard
    script = home / ".gaia/snapshot/cosmos.sh"
    cli = shlex.split(script.read_text().splitlines()[-1])
    assert cli[:2] == ["exec", "/usr/bin/python3"] and str(script) in cron
    subprocess.run(["sudo", "-nH", "-u", "cosmos", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
                    f"HOME={home}", "USER=cosmos", "/usr/bin/python3", "/review/tests/integration/maintenance_job.py",
                    *cli[2:]], check=True, timeout=60)
    store = home / "store/snapshots/mainnet"
    latest = (store / "cosmos/cosmos_latest.tar.lz4").read_bytes()
    assert "SHA256: " + hashlib.sha256(latest).hexdigest() in (store / "cosmos/metadata.txt").read_text()
    assert (store / "wasm/cosmos/cosmos_wasmonly.tar.lz4").is_file()
    assert b"priv_validator_state.json" not in subprocess.check_output(["lz4", "-dc"], input=latest)
    print("PASS installed snapshot command with isolated runtime rclone config", flush=True)


def helpers():
    home = Path("/home/cosmos/alpha")
    put(home / "go/bin/tenderduty", "#!/bin/sh\nexit 1\n", 0o755)
    put(home / ".gaia/config/app.toml", 'minimum-gas-prices = ""\n')
    own_home("alpha")
    put(FIX / "owner", "fixtureadmin")
    for helper in ("support_install_tenderduty", "support_seed", "support_price_feeder"):
        play(helper, "target=alpha", error="Check the existing helper service")
    play("support_update_min_gas", "target=alpha", error="Never replace a service")
    assert not events()
    (FIX / "owner").unlink()
    inventory = yaml.safe_load((FIX / "hosts.yml").read_text())
    inventory["all"]["vars"].update(pagerduty_key="DO_NOT_LOG_THIS_MARKER", key="fixture", target_ip="127.0.0.1")
    put(FIX / "hosts.yml", yaml.safe_dump(inventory))
    play("support_install_tenderduty", "target=alpha")
    service = Path("/etc/systemd/system/tenderduty_cosmos.service").read_text()
    env = Path("/etc/tenderduty_cosmos.env")
    assert "User=cosmos" in service and "DO_NOT_LOG_THIS_MARKER" not in service
    assert "DO_NOT_LOG_THIS_MARKER" in env.read_text() and env.stat().st_mode & 0o777 == 0o600
    assert env.owner() == "root"
    wallet = Path("/home/fixtureadmin/restake/src")
    wallet.mkdir(parents=True)
    subprocess.run(["chown", "-R", "fixtureadmin:fixtureadmin", str(wallet.parent)], check=True)
    put("roles/support_restake/templates/restake.json", '{"test": true}')
    play("support_restake", "target=alpha")
    settings = wallet / "networks.local.json"
    assert settings.owner() == "fixtureadmin" and settings.stat().st_mode & 0o777 == 0o600
    assert not (home / "restake").exists()
    play("support_update_min_gas", "target=alpha")
    play("support_update_min_gas", "target=alpha")
    put(FIX / "inactive", "")
    play("support_update_min_gas", "target=alpha minimum_gas_price=0.01uatom")
    assert events() == ["alpha restarted", "alpha restarted"]


def download():
    # Use the real Ansible get_url and unarchive modules with a loopback-only TLS origin.
    (FIX / "get_url.py").unlink()
    shutil.copyfile("/etc/ssl/certs/ssl-cert-snakeoil.pem",
                    "/usr/local/share/ca-certificates/disposable-fixture.crt")
    subprocess.run(["update-ca-certificates"], check=True, stdout=subprocess.DEVNULL)
    server = FIX / "nginx.conf"
    put(server, """events {}
http {
    access_log off;
    server {
        listen 127.0.0.1:18443 ssl;
        server_name localhost;
        ssl_certificate /etc/ssl/certs/ssl-cert-snakeoil.pem;
        ssl_certificate_key /etc/ssl/private/ssl-cert-snakeoil.key;
        root /tmp/fixture/served;
    }
}
""")
    subprocess.run(["nginx", "-c", str(server)], check=True)
    source = FIX / "source"
    served = FIX / "served"
    put(source / "build/fixture", "synthetic, never executed")
    put(source / "data/application.db/db", "fixture")
    served.mkdir()
    home = Path("/home/cosmos/alpha")
    body = (source / "build/fixture").read_bytes()
    (served / "fixture").write_bytes(body)
    subprocess.run(["tar", "-C", str(source), "-czf", str(served / "binary.tar.gz"), "build/fixture"], check=True)
    data = subprocess.check_output(["tar", "-C", str(source), "-cf", "-", "data"])
    (served / "snapshot.tar.lz4").write_bytes(subprocess.check_output(["lz4", "-c"], input=data))
    for filename, kind, member in (("fixture", "default", "fixture"), ("binary.tar.gz", "targz", "build/fixture"),
                                   ("snapshot.tar.lz4", "snapshot", "")):
        path = served / filename
        digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        args = (f"snapshot_checksum={digest}" if kind == "snapshot" else
                f"binary=https://localhost:18443/{filename} binary_processing={kind} binary_member={member} "
                f"binary_checksum={digest} verified_binary_checksum={digest} "
                f"binary_member_checksum=sha256:{hashlib.sha256(body).hexdigest()}")
        play("tests/integration/download", args)
        assert not list(home.glob(".snapshot-*"))
        path.write_bytes(path.read_bytes() + b"changed")
        play("tests/integration/download", args, error="Download the snapshot" if kind == "snapshot" else "checksum")
        assert (home / "go/bin/fixture").read_bytes() == body
        assert not list(home.glob(".snapshot-*"))


def bootstrap():
    for action in ("uri", "command"):
        (FIX / f"{action}.py").symlink_to(Path(__file__).parent / "fixture.py")
    home = Path("/home/cosmos/alpha")
    node = home / ".gaia"
    sentinel = node / "data/application.db/fixture"
    put(sentinel, "original")
    put(home / "go/bin/gaiad", "#!/bin/sh\ntouch /home/cosmos/alpha/unchecked-daemon\necho 29.2.0\n", 0o755)
    put(FIX / "binary", """#!/bin/sh
set -eu
case "$1" in
  version) echo 29.2.0 ;;
  config) exit 0 ;;
  init)
    while [ "$1" != "--home" ]; do shift; done
    mkdir -p "$2/config" "$2/data"
    touch "$2/config/client.toml"
    cat > "$2/config/config.toml" <<'TOML'
proxy_app = "tcp://127.0.0.1:26658"
[rpc]
laddr = "tcp://127.0.0.1:26657"
pprof_laddr = "localhost:6060"
[p2p]
laddr = "tcp://0.0.0.0:26656"
max_num_inbound_peers = 40
max_num_outbound_peers = 10
seeds = ""
[instrumentation]
prometheus_listen_addr = ":26660"
prometheus = false
TOML
    cat > "$2/config/app.toml" <<'TOML'
minimum-gas-prices = ""
[api]
address = "tcp://localhost:1317"
[rosetta]
address = "localhost:8080"
[grpc]
address = "localhost:9090"
[grpc-web]
address = "localhost:9091"
TOML
    echo '{"height":"0","round":0,"step":0}' > "$2/data/priv_validator_state.json"
    ;;
  *) exit 1 ;;
esac
""", 0o755)
    own_home("alpha")
    options = ("target=alpha reset_node=true node_name=fixture path=/home/cosmos/alpha/go/bin:/usr/bin:/bin "
               "snapshot_url=https://example.test/snapshot.tar.lz4")
    measured = options + " binary_checksum_measured=true"
    play("main", measured, error="independent trusted source")
    play("main", measured + " verified_binary_checksum=sha256:" + "0" * 64,
         error="independent trusted source")
    assert not (FIX / "downloads").exists() and not (home / "unchecked-daemon").exists()
    put(FIX / "snapshot", "unexpected HTML")
    play("main", options + " snapshot_checksum=md5:wrong", error="valid SHA-256")
    play("main", options, error="Expected an LZ4 frame")
    assert sentinel.read_text() == "original" and not events()
    assert not list(home.glob(".snapshot-*"))
    put(FIX / "data/application.db/db", "restored")
    put(FIX / "data/priv_validator_state.json", "foreign")
    put(FIX / "wasm/code", "restored")
    for paths in (["data"], ["data", "wasm"]):
        data = subprocess.check_output(["tar", "-C", str(FIX), "-cf", "-", *paths])
        snapshot = subprocess.check_output(["lz4", "-c"], input=data)
        (FIX / "snapshot").write_bytes(snapshot)
        if len(paths) == 1:
            play("main", options, error="Missing outside wasm")
            assert sentinel.read_text() == "original" and not events()
    approved = "sha256:" + hashlib.sha256((FIX / "binary").read_bytes()).hexdigest()
    put(FIX / "still-running", "")
    play("main", measured + f" binary_checksum={approved} verified_binary_checksum={approved}",
         error="Confirm the daemon stopped")
    assert events() == ["alpha stopped"] and sentinel.read_text() == "original"
    assert not list(home.glob(".snapshot-*"))
    (FIX / "still-running").unlink()
    put(FIX / "uninstalled", "")
    before = (FIX / "downloads").read_text().splitlines()
    play("main", measured + f" binary_checksum={approved} verified_binary_checksum={approved}"
         + " snapshot_checksum=sha256:" + hashlib.sha256(snapshot).hexdigest())
    assert not (home / "unchecked-daemon").exists()
    assert len((FIX / "downloads").read_text().splitlines()) == len(before) + 1
    assert (node / "data/application.db/db").read_text() == "restored"
    assert (node / "wasm/code").read_text() == "restored"
    assert not list(home.glob(".snapshot-*"))
    assert events()[-1] == "alpha enabled"
    assert "User=cosmos" in Path("/etc/systemd/system/cosmovisor-cosmos.service").read_text()


def migration():
    # Match the sample's all.vars placement. Playbook group_vars/all has
    # higher precedence and must not silently replace the selected identity.
    selected = dict(node_user="nodefixture", custom_start_params="--with-comet=false")
    probe = FIX / "migration.yml"
    put(probe, yaml.safe_dump({"all": {"vars": selected, "hosts": {"probe": {}}}}))
    effective = json.loads(subprocess.check_output(
        ["ansible-inventory", "-i", str(probe), "--playbook-dir", str(ROOT), "--host", "probe"],
        text=True, timeout=30))
    assert all(effective.get(key) == value for key, value in selected.items())
    print("PASS inventory-wide service account and startup flags are preserved")
    account = "node_user=runtimefixture user_dir=/home/runtimefixture"
    put("/etc/sudoers.d/fixtureadmin", "fixtureadmin ALL=(ALL) NOPASSWD: ALL\n", 0o440)
    play("tests/integration/account", account, operator=True)
    play("tests/integration/account", account, operator=True)
    play("tests/integration/account", account + " user_dir=/home//fixtureadmin", error="dedicated node_user")
    subprocess.run(["usermod", "-a", "-G", "sudo", "runtimefixture"], check=True)
    play("tests/integration/account", account, error="privileged group")
    put("/etc/sudoers.d/fixture", "cosmos ALL=(ALL) NOPASSWD: ALL\n", 0o440)
    play("main", "target=alpha", error="broad sudo")
    Path("/etc/sudoers.d/fixture").unlink()
    base = Path("/home/cosmos/alpha")
    base.chmod(0o755)
    play("main", "target=alpha", error="private runtime home")
    base.chmod(0o700)
    put(base / ".gaia/.maintenance/pending", "fixture")
    own_home("alpha")
    play("support_remove_node", "target=alpha", error="Refuse a reset or removal")
    play("main", "target=alpha reset_node=true", error="Refuse a reset or removal")
    (base / ".gaia/.maintenance/pending").unlink()
    put(FIX / "old-home", "")
    play("main", "target=alpha", error="unit paths")
    (FIX / "old-home").unlink()
    put(FIX / "vendor", "")
    play("main", "target=alpha reset_node=true", error="managed systemd path")
    play("support_remove_node", "target=alpha", error="managed systemd path")
    (FIX / "vendor").unlink()
    assert not events()
    for name in ("snapshot", "resync"):
        job = f"#Ansible: cosmos {name}\n0 6 * * * true\n"
        subprocess.run(["crontab", "-u", "fixtureadmin", "-"], input=job, text=True, check=True)
        play("support_snapshot", "target=alpha", error="legacy cron")
    subprocess.run(["crontab", "-u", "fixtureadmin", "-"], input=b"", check=True)
    subprocess.run(["usermod", "-s", "/bin/bash", "cosmos"], check=True)
    play("main", "target=alpha", error="dedicated runtime account")
    assert not events()
    assert not Path("/var/spool/cron/crontabs/cosmos").exists()
    subprocess.run(["usermod", "-s", "/usr/sbin/nologin", "cosmos"], check=True)
    put(FIX / "still-running", "")
    play("support_remove_node", "target=alpha", error="Confirm the daemon stopped")
    assert events() == ["alpha stopped"] and (base / ".gaia/config/config.toml").is_file()
    (FIX / "still-running").unlink()
    play("support_remove_node", "target=alpha")
    assert events() == ["alpha stopped", "alpha stopped"] and not (base / ".gaia").exists()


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
    peers = {name: {"ansible_host": f"127.0.0.{i}", "node_user": runtime(name)} for i, name in enumerate(names, 1)}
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
        own_home(name)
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
    suites = {"helpers": helpers, "download": download, "bootstrap": bootstrap, "migration": migration,
              "fleet": fleet, "stage": stage, "hotfix": hotfix, "late": late, "support": support,
              "signers": signers, "origin": origin, "patch": lambda: signers(patching=True)}
    suites[sys.argv[1]]()
