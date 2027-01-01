"""Exercise the actual maintenance code using synthetic state and a fake service."""
import argparse
import base64
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "roles/node_maintenance/files"))

import archives
import maintenance
import state_sync

TOML = """[rpc]
enable = false
[statesync]
enable = false
rpc_servers = ""
trust_height = 0
trust_hash = ""
[other]
enable = false
"""
SERVERS = ["https://rpc-a.example.test", "https://rpc-b.example.test"]
CHAIN = "fixture-1"


def signing(height=12345, rnd=0, step=2):
    value = dict(height=str(height), round=rnd, step=step)
    if height:
        value.update(signature=base64.b64encode(b"test").decode(), signbytes="ABCD")
    return value


def status(height=3000, chain=CHAIN, catching_up=False):
    return dict(node_info=dict(network=chain),
                sync_info=dict(latest_block_height=str(height), catching_up=catching_up))


def rpc(server, path):
    if path == "/status":
        return status(3001 if server == SERVERS[0] else 3000)
    if path != "/block?height=1000":
        raise AssertionError(path)
    return dict(block_id=dict(hash="AB" * 32),
                block=dict(header=dict(chain_id=CHAIN, height="1000")))


class TrustTests(unittest.TestCase):
    def test_two_sources_and_scoped_edit(self):
        with patch.object(state_sync, "rpc", side_effect=rpc) as request:
            text = state_sync.candidate(TOML, SERVERS, CHAIN)
        self.assertEqual(request.call_count, 4)
        config = state_sync.tomllib.loads(text)
        self.assertEqual(config["statesync"], dict(enable=True, rpc_servers=",".join(SERVERS),
                                                   trust_height=1000, trust_hash="AB" * 32))
        self.assertFalse(config["rpc"]["enable"])
        self.assertFalse(config["other"]["enable"])

    def test_duplicate_or_unusable_providers(self):
        for providers in ([], SERVERS[:1], [SERVERS[0]] * 2,
                          [SERVERS[0], "https://RPC-A.example.test.:443/path"],
                          [SERVERS[0], "http://different.example.test"],
                          [SERVERS[0], "https://user@different.example.test"]):
            with self.subTest(providers=providers), self.assertRaises(ValueError):
                state_sync.verify_servers(providers)

    def test_bad_responses_and_config(self):
        good = rpc(SERVERS[0], "/block?height=1000")
        disagree = dict(good, block_id={"hash": "CD" * 32})
        for replies in ([status(2000)] * 2, [status(chain="other")], [status(catching_up=True)],
                        [status(), status(), good, disagree], [status(), status(), good,
                         dict(good, block_id={"hash": "invalid"})],
                        [status(), status(), good, dict(good, block={"header": {"chain_id": "other",
                                                                               "height": 1000}})]):
            with self.subTest(replies=replies), patch.object(state_sync, "rpc", side_effect=replies):
                with self.assertRaises(ValueError):
                    state_sync.candidate(TOML, SERVERS, CHAIN)
        with patch.object(state_sync, "rpc", side_effect=rpc), self.assertRaises(ValueError):
            state_sync.candidate(TOML.replace("trust_hash", "different"), SERVERS, CHAIN)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        home = Path(scratch.name)
        self.node = maintenance.Node(dict(home=home, chain_id=CHAIN, chain="fixture", unit="test",
                                          timeout=1, rpc_port=12345, wasm="", pruner=sys.executable))
        self.node.config.parent.mkdir()
        self.node.config.write_text(TOML)
        self.node.identity = Mock(return_value={"chain": CHAIN, "key_inode": 10, "key_ctime_ns": 11})
        self.node.data.mkdir()
        self.state = self.node.data / maintenance.STATE
        self.state.write_text(json.dumps(signing()))
        (self.node.data / "application.db").write_text("old")
        self.events = []
        self.node.systemctl = self.systemctl
        self.node.wait_healthy = Mock()
        pruner_check = patch.object(archives, "require_snapshot_pruner")
        self.pruner_check = pruner_check.start()
        self.addCleanup(pruner_check.stop)
        (home / "rpc.json").write_text(json.dumps(SERVERS))
        replacement = patch.object(maintenance, "HERE", home)
        replacement.start()
        self.addCleanup(replacement.stop)
        stub = patch.object(state_sync, "rpc", side_effect=rpc)
        self.rpc = stub.start()
        self.addCleanup(stub.stop)

    def systemctl(self, verb, *args):
        self.events.append(verb)
        if verb == "show":
            if "DropInPaths" in args:
                return "/fixture/10-maintenance.conf"
            return "inactive"
        if verb == "enable":
            raise AssertionError("A maintenance job cannot change boot policy")
        if verb == "is-enabled":
            return "enabled"
        if verb == "start":
            self.assertFalse(self.node.block.exists())
        elif verb == "stop":
            self.assertTrue(self.node.block.exists())
        return "active"

    def job(self, action="resync", **kwargs):
        self.node.run(argparse.Namespace(action=action, **kwargs))

    def test_shared_lock_and_no_parallel_service_calls(self):
        with self.node.lock():
            for action in ("resync", "snapshot", "prune", "recover", "restore", "sync"):
                with self.subTest(action=action), self.assertRaises(BlockingIOError):
                    self.job(action)
        self.assertEqual(self.events, [])

    def test_missing_rpc_config_and_failed_preflight_are_online(self):
        self.rpc.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.job()
        (self.node.home / "rpc.json").unlink()
        with self.assertRaises(ValueError):
            self.job()
        with patch.object(archives, "space", side_effect=OSError()), self.assertRaises(OSError):
            self.job()
        self.assertEqual(self.events, [])
        self.assertEqual(self.node.config.read_text(), TOML)
        self.assertEqual(maintenance.read_json(self.state), signing())

    def test_resync_then_recover_preserves_newer_signing_state(self):
        (self.node.data / "wasm").mkdir()
        (self.node.data / "wasm/code").write_text("fixture")
        self.job()
        self.assertEqual((self.node.data / "wasm/code").read_text(), "fixture")
        self.assertEqual(self.events.count("stop"), 1)
        backup = self.node.backup_path(self.node.last)
        self.assertEqual((backup / "data/application.db").read_text(), "old")
        self.state.write_text(json.dumps(signing(12346)))
        self.job("recover")
        self.assertEqual(maintenance.read_json(self.state), signing(12346))
        self.assertEqual((self.node.data / "application.db").read_text(), "old")
        self.assertEqual(self.node.config.read_text(), TOML)
        self.assertFalse(self.node.block.exists())
        self.assertFalse(self.node.pending.exists())
        self.assertEqual(self.events.count("start"), 2)

    def test_bad_or_regressed_state_never_starts(self):
        self.job()
        for bad in (None, {}, signing(0, 0, 0), signing(12344), signing(step=1),
                    dict(signing(), signbytes="CAFE"), dict(signing(), step=9),
                    dict(signing(), signature="!"), dict(signing(), signbytes="")):
            with self.subTest(bad=bad):
                if bad is None:
                    self.state.unlink()
                else:
                    self.state.write_text(json.dumps(bad))
                self.events.clear()
                with self.assertRaises((ValueError, KeyError)):
                    self.job("recover")
                self.assertNotIn("start", self.events)
                self.assertTrue(self.node.block.exists())
                self.assertTrue(self.node.backup_path(self.node.last).exists())

    def test_ambiguous_legacy_data_and_signer_change(self):
        legacy = self.node.home / "data-old"
        legacy.mkdir()
        with self.assertRaises(ValueError):
            self.job()
        self.assertEqual(self.events, [])
        legacy.rmdir()
        self.job()
        self.events.clear()
        self.node.identity.return_value = {"chain": CHAIN, "key_inode": 55}
        with self.assertRaises(ValueError):
            self.job("recover")
        self.assertNotIn("start", self.events)

    def test_healthy_backup_survives_failed_resync_and_failed_recovery(self):
        self.job()
        original = self.node.backup_path(self.node.last)
        (self.node.data / "application.db").write_text("good")
        self.node.wait_healthy.side_effect = RuntimeError("unhealthy")
        with self.assertRaises(RuntimeError):
            self.job()
        interrupted = self.node.backup_path(self.node.pending)
        with self.assertRaises(RuntimeError):
            self.job()
        with self.assertRaises(RuntimeError):
            self.job("recover")
        self.assertTrue(self.node.block.exists())
        self.assertTrue(original.exists())
        self.assertEqual(self.node.backup_path(self.node.pending), interrupted)
        self.node.wait_healthy.side_effect = None
        self.job("recover")
        self.assertEqual((self.node.data / "application.db").read_text(), "good")

    def test_swap_interruption_fails_closed(self):
        rename = Path.rename

        def interrupt(path, dest):
            if dest == self.node.data:
                raise InterruptedError()
            return rename(path, dest)

        with patch.object(Path, "rename", interrupt), self.assertRaises(InterruptedError):
            self.job()
        self.assertNotIn("start", self.events)
        self.assertTrue(self.node.block.exists())
        self.assertEqual(maintenance.read_json(self.node.checkpoint)["state"], signing())
        saved = self.node.backup_path(self.node.pending)
        self.assertEqual(maintenance.read_json(saved / "data" / maintenance.STATE), signing())
        with self.assertRaises((RuntimeError, OSError)):
            self.job("recover")
        self.assertNotIn("start", self.events)

    def test_failed_start_and_config_write_keep_backup(self):
        write = maintenance.atomically

        def interrupt(path, content):
            if path == self.node.config:
                raise InterruptedError()
            return write(path, content)

        with patch.object(maintenance, "atomically", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.job()
        self.assertTrue(self.node.block.exists())
        self.assertNotIn("start", self.events)
        self.job("recover")
        self.assertEqual(maintenance.read_json(self.state), signing())

    def test_prune_failure_keeps_restart_blocked(self):
        failure = subprocess.CalledProcessError(1, "prune")
        with patch.object(subprocess, "run", side_effect=failure), self.assertRaises(subprocess.CalledProcessError):
            self.job("prune")
        self.assertTrue(self.node.block.exists())
        self.assertNotIn("start", self.events)

    def test_incompatible_pruner_is_rechecked_at_runtime_before_stop(self):
        self.pruner_check.side_effect = RuntimeError("no db-info")
        with (patch.object(shutil, "which", return_value="test"),
              self.assertRaisesRegex(RuntimeError, "db-info")):
            self.job("snapshot", output=self.node.home / "out", prefix="store:bucket/mainnet")
        self.assertNotIn("stop", self.events)
        self.assertFalse(self.node.block.exists())

    def test_missing_snapshot_remote_prevents_downtime(self):
        with (patch.object(shutil, "which", return_value="test"),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "other:\n")) as run,
              self.assertRaisesRegex(RuntimeError, "snapshot remote")):
            self.job("snapshot", output=self.node.home / "out", prefix="store:bucket/mainnet")
        run.assert_called_once()
        self.assertNotIn("stop", self.events)
        self.assertFalse(self.node.block.exists())

    def test_packaging_error_restarts_only_after_prune_and_db_info(self):
        for step in ("prune", "db-info", "compress"):
            self.events.clear()
            self.node.block.unlink(missing_ok=True)
            failure = OSError("fixture")
            with (self.subTest(step=step), patch.object(shutil, "which", return_value="test"),
                  patch.object(archives, "require_remote"), patch.object(archives, "publish") as publish,
                  patch.object(subprocess, "run", side_effect=failure if step == "prune" else None),
                  patch.object(archives, "snapshot_height", return_value=42,
                               side_effect=failure if step == "db-info" else None),
                  patch.object(archives, "compress", side_effect=failure), self.assertRaises(OSError)):
                self.job("snapshot", output=self.node.home / "out", prefix="store:bucket/mainnet")
            self.assertEqual("start" in self.events, step == "compress")
            self.assertEqual(self.node.block.exists(), step != "compress")
            publish.assert_not_called()

    def test_restore_preserves_existing_wasm_even_without_a_profile_hint(self):
        source = self.node.home / "input"
        (source / "data").mkdir(parents=True)
        (source / "data/application.db").write_text("fixture")
        (source / "data/wasm/cache").mkdir(parents=True)
        (self.node.data / "wasm").mkdir()
        (self.node.data / "wasm/code").write_text("preserve")
        archive = self.node.home / "download.tar.lz4"
        archives.compress(source, ["data"], archive)
        with self.assertRaisesRegex(ValueError, "inside wasm"):
            self.job("restore", archive=archive)
        self.assertEqual((self.node.data / "wasm/code").read_text(), "preserve")
        self.assertNotIn("stop", self.events)

    def test_gaia_runtime_files_do_not_require_an_external_wasm_snapshot(self):
        home = self.node.home
        wasm = home / "wasm"
        (wasm / "state/wasm").mkdir(parents=True)
        (wasm / "cache/modules").mkdir(parents=True)
        (wasm / "cache/modules/compiled").write_bytes(b"cache")
        lock = wasm / "exclusive.lock"
        lock.write_text("running vm")
        inode = lock.stat().st_ino
        source = home / "input"
        (source / "data").mkdir(parents=True)
        (source / "data/application.db").write_text("restored")
        (source / "wasm/cache").mkdir(parents=True)
        (source / "wasm/exclusive.lock").write_text("other vm")
        archive = home / "download.tar.lz4"
        archives.compress(source, ["data", "wasm"], archive)
        raw = subprocess.check_output(["lz4", "-dc", str(archive)])
        with tarfile.open(fileobj=io.BytesIO(raw)) as stream:
            self.assertNotIn("wasm/exclusive.lock", stream.getnames())
        self.job("restore", archive=archive)
        self.assertEqual((self.node.data / "application.db").read_text(), "restored")
        self.assertEqual(lock.stat().st_ino, inode)
        self.assertEqual(lock.read_text(), "running vm")
        self.assertIn("start", self.events)

    def test_contract_written_during_shutdown_is_not_overwritten(self):
        source = self.node.home / "input"
        (source / "data").mkdir(parents=True)
        (source / "data/application.db").write_text("restored")
        archive = self.node.home / "download.tar.lz4"
        archives.compress(source, ["data"], archive)
        code = self.node.data / "wasm/state/wasm/contract.wasm"
        stop = self.node.stop

        def finish_write():
            code.parent.mkdir(parents=True)
            code.write_bytes(b"contract")
            stop()

        self.node.stop = finish_write
        with self.assertRaisesRegex(ValueError, "inside wasm"):
            self.job("restore", archive=archive)
        self.assertEqual(code.read_bytes(), b"contract")
        self.assertEqual((self.node.data / "application.db").read_text(), "old")
        self.assertTrue(self.node.block.exists())
        self.assertNotIn("start", self.events)

    def test_update_checkpoint_after_failed_trial_start(self):
        def advance():
            self.state.write_text(json.dumps(signing(12346)))
            raise RuntimeError("service failed after signing")
        self.node.wait_healthy.side_effect = advance
        with self.assertRaises(RuntimeError):
            self.job()
        self.assertEqual(maintenance.read_json(self.node.checkpoint)["state"], signing(12346))
        self.state.write_text(json.dumps(signing()))
        self.events.clear()
        with self.assertRaises(ValueError):
            self.job("recover")
        self.assertNotIn("start", self.events)

    @unittest.skipUnless(shutil.which("lz4"), "requires LZ4")
    def test_round_trip_restore_and_recover_with_external_wasm(self):
        home = self.node.home
        source = home / "source"
        (source / "data").mkdir(parents=True)
        (source / "data/application.db").write_text("new")
        (source / "wasm").mkdir()
        (source / "wasm/code").write_text("new")
        (home / "wasm").mkdir()
        (home / "wasm/code").write_text("old")
        self.node.cfg["wasm"] = "outside"
        archive = home / "download.tar.lz4"
        archives.compress(source, ["data", "wasm"], archive)
        self.job("restore", archive=archive)
        self.assertEqual((home / "wasm/code").read_text(), "new")
        self.assertEqual((self.node.data / "application.db").read_text(), "new")
        self.assertEqual(maintenance.read_json(self.state), signing())
        self.job("recover")
        self.assertEqual((home / "wasm/code").read_text(), "old")
        self.assertEqual((self.node.data / "application.db").read_text(), "old")

    def test_scheduled_jobs_leave_stopped_or_disabled_nodes_alone(self):
        for job in ("snapshot", "resync", "prune"):
            for status, value in (("is-active", "inactive"), ("is-enabled", "disabled")):
                self.events.clear()
                self.node.systemctl = lambda verb, *args: value if verb == status else self.systemctl(verb, *args)
                with (self.subTest(job=job, status=status), patch.object(shutil, "which", return_value="test"),
                      patch.object(subprocess, "run", side_effect=AssertionError("touched database")),
                      self.assertRaises(RuntimeError)):
                    self.job(job, output=self.node.home / "out", prefix="unused")
                self.assertNotIn("start", self.events)
                self.assertNotIn("stop", self.events)
                self.assertFalse(self.node.block.exists())

    def test_failed_stop_cannot_publish(self):
        self.node.systemctl = Mock(side_effect=["active", "enabled", "active", "enabled",
                                                "/test/10-maintenance.conf", None, "active"])
        with (patch.object(shutil, "which", return_value="test"), patch.object(archives, "require_remote"),
              patch.object(archives, "publish") as publish):
            with self.assertRaises(RuntimeError):
                self.job("snapshot", output=self.node.home / "out", prefix="test")
            publish.assert_not_called()
        self.assertTrue(self.node.block.exists())
        self.assertEqual(maintenance.read_json(self.state), signing())

    def test_health_requires_chain_id_progress_and_synchronization(self):
        wait = maintenance.Node.wait_healthy
        with patch.object(maintenance.time, "sleep"):
            self.rpc.side_effect = [status(1), status(1), status(2, catching_up=True), status(3)]
            wait(self.node)
            self.assertEqual(self.rpc.call_count, 4)
            self.rpc.side_effect = [status(1, chain="wrong")]
            with self.assertRaises(ValueError):
                wait(self.node)


@unittest.skipUnless(shutil.which("lz4"), "requires LZ4")
class ArchiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.archive = self.root / "input.tar.lz4"
        self.stage = self.root / "stage"
        self.stage.mkdir()

    def prepare(self, members, tail=None):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as stream:
            for name, value in members:
                item = tarfile.TarInfo(name)
                if value is None:
                    item.type = tarfile.SYMTYPE
                    item.linkname = "../other"
                else:
                    item.size = len(value)
                stream.addfile(item, io.BytesIO(value or b""))
        self.archive.write_bytes(subprocess.check_output(["lz4", "-c"], input=raw.getvalue()[:tail]))

    def test_prune_alone_cannot_produce_a_verified_snapshot_height(self):
        for usage in ("  prune  Clean the DB\n", "  db-info-old\n  prune\n"):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, usage, "")):
                with self.assertRaisesRegex(RuntimeError, "prune and db-info"):
                    archives.require_snapshot_pruner("fixture")

    def test_reset_preflight_rejects_conflicting_paths_in_either_order(self):
        files = [("data/application.db/level", b"file"), ("data/application.db/level/file", b"db")]
        for members in (files, files[::-1]):
            self.prepare(members)
            with self.subTest(paths=members), self.assertRaisesRegex(ValueError, "Conflicting"):
                archives.read_archive(self.archive)

    def test_reset_preflight_checks_total_unpacked_size_before_removal(self):
        self.prepare([("data/application.db/db", b"abc"), ("data/state.db/db", b"def")])
        # Either file would fit alone. The full snapshot does not.
        with patch.object(shutil, "disk_usage", return_value=Mock(free=128 * 1024 * 1024 + 5)):
            with self.assertRaisesRegex(OSError, "Insufficient staging space"):
                archives.read_archive(self.archive, space_at=self.root)
        self.assertFalse(any(self.stage.iterdir()))

    def test_malformed_tar_inside_valid_lz4(self):
        self.prepare([("data/application.db/file", b"test")], tail=1024)
        with self.assertRaises((ValueError, tarfile.TarError)):
            archives.read_archive(self.archive)

    def test_runtime_lock_is_neither_contract_data_nor_an_input_to_restore(self):
        for name, location in (("wasm", "outside"), ("data/wasm", "inside")):
            with self.subTest(location=location):
                stage = self.stage / location
                stage.mkdir()
                self.prepare([("data/application.db/db", b"db"), (name + "/exclusive.lock", b"lock"),
                              (name + "/cache/modules/compiled", b"cache")])
                available = archives.read_archive(self.archive, stage)
                self.assertFalse((stage / name / "exclusive.lock").exists())
                self.assertNotIn(location, available)
                with self.assertRaisesRegex(ValueError, "Missing " + location):
                    archives.validate_wasm(stage, location, available)

    def test_unconfigured_wasm_still_protects_state_and_unfamiliar_paths(self):
        for name, location in (("wasm", "outside"), ("data/wasm", "inside")):
            root = self.stage / name
            (root / "state/wasm").mkdir(parents=True)
            (root / "exclusive.lock").write_bytes(b"lock")
            for rel in ("state/wasm/contract.wasm", "state/code", "code", "custom"):
                with self.subTest(location=location, path=rel):
                    item = root / rel
                    item.write_bytes(b"contract")
                    with self.assertRaisesRegex(ValueError, "Missing " + location):
                        archives.validate_wasm(self.stage, "", set())
                    item.unlink()
            (root / "cache").symlink_to(self.root)
            with self.assertRaises(ValueError):
                archives.validate_wasm(self.stage, "", set())
            (root / "cache").unlink()

    def test_uncompressed_tar_and_empty_contract_directories_are_rejected(self):
        self.prepare([("data/application.db/db", b"db"), ("wasm/cache/tmp", b"cache")])
        with self.assertRaisesRegex(ValueError, "outside wasm"):
            archives.validate_wasm(self.stage, "outside", archives.read_archive(self.archive))
        raw = subprocess.check_output(["lz4", "-dc", str(self.archive)])
        self.archive.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "LZ4 frame"):
            archives.read_archive(self.archive)

    @unittest.skipUnless(shutil.which("rclone"), "requires rclone")
    def test_remote_preflight_uses_the_runtime_configuration(self):
        remote = self.root / "fixture.conf"
        remote.write_text("[fixture]\ntype = alias\nremote = " + str(self.root) + "\n")
        (self.root / "bucket/mainnet").mkdir(parents=True)
        with patch.dict("os.environ", RCLONE_CONFIG=str(remote)):
            archives.require_remote("fixture:bucket/mainnet")
            with self.assertRaisesRegex(RuntimeError, "Cannot list"):
                archives.require_remote("fixture:bucket/testnet")
            with self.assertRaises(ValueError):
                archives.require_remote("https://example.test/mainnet")

    def test_layout_links_and_duplicates(self):
        for members in ([("unrelated", b"test")], [("data/../other", b"test")],
                        [("data/file", None)], [("/data/file", b"test")],
                        [("data/application.db/file", b"db")] * 2,
                        [("data/application.db/file", b"")],
                        [("data/application.db/db", b"db"), ("wasm/exclusive.lock/nested", b"file")],
                        [("data/application.db/db", b"db"), ("data/wasm/exclusive.lock/nested", b"file")],
                        [("data/application.db/db", b"db"), ("wasm", b"file")],
                        [("data/application.db/db", b"db"), ("data/wasm", b"file")]):
            with self.subTest(members=members), self.assertRaises(ValueError):
                self.prepare(members)
                archives.read_archive(self.archive)
        self.assertFalse((self.root / "other").exists())

    def test_never_extract_foreign_signing_state(self):
        self.prepare([("data/application.db/db", b"test"), ("data/" + maintenance.STATE, b"untrusted")])
        archives.read_archive(self.archive, self.stage)
        self.assertFalse((self.stage / "data" / maintenance.STATE).exists())
        self.assertEqual((self.stage / "data/application.db/db").read_bytes(), b"test")

    def test_real_pipeline_and_upload_failure(self):
        (self.root / "data").mkdir()
        (self.root / "data/application.db").write_text("fixture")
        (self.root / "data" / maintenance.STATE).write_text("excluded")
        target = self.stage / "version.tar.lz4"
        archives.compress(self.root, ["data"], target)
        archives.read_archive(target)
        unpacked = subprocess.check_output(["lz4", "-dc", str(target)])
        self.assertNotIn(maintenance.STATE.encode(), unpacked)
        failure = subprocess.CalledProcessError(1, "rclone")
        with patch.object(subprocess, "run", side_effect=[None, failure]) as upload:
            with self.assertRaises(subprocess.CalledProcessError):
                archives.publish(self.stage, "version", 5, "fixture", "unused")
            self.assertEqual(upload.call_count, 2)
            self.assertIn("--immutable", upload.call_args_list[0].args[0])
            self.assertIn("check", upload.call_args_list[1].args[0])
        self.assertTrue(target.exists())
        self.assertFalse((self.stage / "metadata.txt").exists())

    @unittest.skipUnless(shutil.which("rclone"), "requires rclone")
    def test_publish_to_local_store(self):
        (self.root / "data").mkdir()
        (self.root / "data/application.db").write_text("data")
        (self.root / "wasm").mkdir()
        (self.root / "wasm/code").write_text("code")
        archives.compress(self.root, ["data", "wasm"], self.stage / "version.tar.lz4")
        archives.compress(self.root, ["wasm"], self.stage / "version_wasmonly.tar.lz4")
        store = self.root / "store"
        with patch.dict("os.environ", RCLONE_CONFIG=str(self.root / "fixture.conf")):
            archives.publish(self.stage, "version", 42, "fixture", str(store))
        self.assertFalse(self.stage.exists())
        path = store / "fixture"
        self.assertIn("BLOCK_HEIGHT: 42", (path / "metadata.txt").read_text())
        self.assertEqual((path / "version.tar.lz4").read_bytes(), (path / "fixture_latest.tar.lz4").read_bytes())
        self.assertTrue((store / "wasm/fixture/fixture_wasmonly.tar.lz4").exists())

    def test_failed_tar_never_publishes(self):
        with self.assertRaises(RuntimeError):
            archives.compress(self.root, ["missing"], self.archive)


if __name__ == "__main__":
    unittest.main()
