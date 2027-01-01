"""Profile, signer and offline template checks. No live inventory or node access."""
import importlib.util
import os
import shlex
import socket
import subprocess
import sys
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "filter_plugins"))
from chain_release import release_matches, release_newer, release_version

spec = importlib.util.spec_from_file_location("signer", ROOT / "roles/horcrux_guard/files/check.py")
signer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(signer)


def load(path):
    return yaml.safe_load((ROOT / path).read_text())


def render(name, **variables):
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters.update(quote=shlex.quote, bool=lambda x: str(x).lower() in ("1", "true"))
    return env.from_string((ROOT / name).read_text()).render(**variables)


class Profiles(unittest.TestCase):
    def test_yaml_and_release_contracts(self):
        for folder in ("roles", "group_vars", "vars"):
            for file in (ROOT / folder).rglob("*.y*ml"):
                with self.subTest(file=file):
                    load(file)
        for file in (ROOT / "vars").glob("*/*.yml"):
            with self.subTest(file=file):
                profile = load(file)
                if profile["chain"] == "gno":  # documented non-SDK reference
                    continue
                for key in ("daemon", "chain_id", "node_version", "folder", "custom_port_prefix"):
                    self.assertTrue(profile.get(key), key)
                release_version(profile.get("daemon_version_expected", profile["node_version"]))
                if "binary" in profile:
                    self.assertTrue(profile["binary"].startswith("https://"))
                    self.assertIn(profile["binary_processing"], ("default", "targz", "zip"))
                    self.assertRegex(profile["binary_checksum"], r"^sha256:[a-f0-9]{64}$")
                if "snapshot_url" in profile:
                    self.assertRegex(profile["snapshot_url"], r"^https://.+\.lz4($|\?)")
                self.assertNotEqual(str(profile.get("snapshot_minute", "0")), "17")

    def test_profile_regressions(self):
        for path in ("mainnet/cosmos", "testnet/cosmos", "mainnet/juno"):
            self.assertEqual(load(f"vars/{path}.yml")["upgrade_mode"], "hotfix")
        self.assertEqual(load("vars/mainnet/celestia.yml")["chain_id"], "celestia")
        self.assertRegex(load("vars/mainnet/dydx.yml")["binary_member"], "^build/dydxprotocold")
        for name in ("mainnet/dydx", "testnet/sphinx", "testnet/stable"):
            profile = load(f"vars/{name}.yml")
            self.assertIs(profile["binary_checksum_measured"], True)
            if profile["binary_processing"] != "default":
                self.assertRegex(profile["binary_member_checksum"], r"^sha256:[a-f0-9]{64}$")
        stable = load("vars/testnet/stable.yml")
        self.assertEqual(stable["upgrade_folder"], stable["node_version"])
        self.assertNotIn("snapshot_url", stable)
        for path in ("mainnet/pocket", "testnet/union", "testnet/stable"):
            self.assertTrue(load(f"vars/{path}.yml")["bootstrap_snapshot_required"])
        self.assertIn("daemon_version_expected", load("vars/testnet/sphinx.yml"))

    def test_cosmos_testnet_requires_a_current_operator_selected_source(self):
        profile = load("vars/testnet/cosmos.yml")
        self.assertEqual(profile["chain_id"], "provider")
        self.assertIs(profile.get("bootstrap_snapshot_required"), True)
        self.assertNotIn("snapshot_url", profile)

    def test_versions_are_exact_and_newer_protection_is_separate(self):
        for result in ("v1.2.10", "1.2.1-rc1", "1.2.1+build", "Version: 1.2.1", "", "1.2.1\nnew"):
            self.assertFalse(release_matches(result, "v1.2.1"))
        self.assertFalse(release_matches("29.2.0-rc1", "v29.2.0"))
        self.assertTrue(release_matches(" 1.2.1\n", "v1.2.1"))
        self.assertTrue(release_matches("v0.0.1-174-ga675e1c", "0.0.1-174-ga675e1c"))
        self.assertTrue(release_newer("1.2.10", "v1.2.1"))
        self.assertTrue(release_newer("v1.2.1", "1.2.1-rc.2"))
        self.assertFalse(release_newer("v1.2.1-rc.1", "1.2.1"))

    def test_sample_uses_host_network(self):
        inventory = load("sample.inventory.yml")
        expr = jinja2.Template(inventory["all"]["vars"]["var_file"], undefined=jinja2.StrictUndefined)
        for network in ("mainnet", "testnet"):
            for override in ({}, {"target": "prod01"}):
                path = expr.render(chain="cosmos", network=inventory[network]["vars"]["network"], **override)
                self.assertEqual(path, f"vars/{network}/cosmos.yml")
                self.assertIn("chain_id", load(path))


class Signers(unittest.TestCase):
    peers = ["192.0.2.1", "192.0.2.2", "192.0.2.3"]

    def config(self, port=1234):
        cosigners = [dict(shardID=i, p2pAddr=f"tcp://{host}:2222") for i, host in enumerate(self.peers, 1)]
        return dict(signMode="threshold", thresholdMode=dict(threshold=2, cosigners=cosigners),
                    chainNodes=[dict(privValAddr=f"tcp://127.0.0.1:{port}")])

    def test_one_at_a_time_even_in_a_mixed_patch_group(self):
        for path in ("patch_node.yml", "horcrux.yml", "support_horcrux_config.yml",
                     "support_chain_horcrux.yml", "upgrade.yml", "upgrade_fleet.yml"):
            play = next(p for p in load(path) if "serial" in p)
            self.assertEqual(play["serial"], 1)
            self.assertIs(play["any_errors_fatal"], True)

    def test_shard_mismatch_empty_sentries_or_disconnected_peer(self):
        sockets = '0 0 127.0.0.1:4000 127.0.0.1:1234 users:(("signer",pid=42,fd=1))'
        signer.verify(self.config(), 2, self.peers, 2222, 42, sockets)
        for config, peers, pid in ((self.config(), self.peers, 4), (self.config(), self.peers[::-1], 42),
                                   (dict(self.config(), chainNodes=[]), self.peers, 42),
                                   (self.config(port=4321), self.peers, 42)):
            with self.assertRaises((ValueError, RuntimeError)):
                signer.verify(config, 2, peers, 2222, pid, sockets)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0, "requires Linux ss as root")
    def test_live_loopback_socket_ownership(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with socket.create_connection(listener.getsockname()), listener.accept()[0]:
                sockets = subprocess.check_output(["ss", "-Hntp", "state", "established"], text=True)
                signer.verify(self.config(listener.getsockname()[1]), 2, self.peers, 2222, os.getpid(), sockets)


class Templates(unittest.TestCase):
    def test_wallet_and_maintenance_wrappers(self):
        marker = "DO_NOT_INCLUDE_THIS_TEST_MARKER"
        variables = dict(wallet_secret=marker, wallet_key="operator's alias", wallet_cli="cli",
                         gas_params="--gas auto", maintenance_dir="/test/tools", chain="test",
                         snapshot_dir="/test/out", snapshot_endpoint="store:bucket", genesis_endpoint="https://objects.test", network="testnet",
                         chain_network="testnet", user_dir="/test", folder=".node", snapshot_profile="test")
        files = list((ROOT / "roles").glob("support_*/templates/*.sh.j2"))
        self.assertGreaterEqual(len(files), 10)
        for path in files:
            with self.subTest(path=path):
                script = render(path, **variables)
                subprocess.run(["bash", "-n"], input=script, text=True, check=True)
                self.assertNotIn(marker, script)
                if "support_scripts" in path.parts:
                    self.assertNotIn("--yes", script)
                    self.assertIn("[[ -t 0 ]]", script)

    def test_protected_routes_reject_plain_http(self):
        for partner in ("skip", "skip_extra"):
            for service in ("api", "rpc"):
                path = f"roles/support_public_endpoints/templates/{service}_nginx_conf.j2"
                text = render(path, rpc="rpc", api="api", domain="example.test", custom_port_prefix=122,
                              partner=partner, origin_certificate="/cert", origin_certificate_key="/test-key",
                              origin_tls=False)
                http, tls = text.split("listen 443 ssl;")
                self.assertIn("return 444;", http)
                self.assertNotIn("proxy_pass", http)
                self.assertIn("auth_basic_user_file", tls)
                self.assertIn('proxy_set_header Authorization "";', tls)


if __name__ == "__main__":
    unittest.main()
