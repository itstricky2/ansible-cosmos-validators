#!/usr/bin/python3
"""Offline-safe node maintenance. All entry points share a lock and restart guard."""
import argparse
import base64
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import URLError

import archives
import state_sync

STATE = "priv_validator_state.json"
HERE = Path(__file__).resolve().parent


def atomically(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        out.write(content)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    sync_dir(path.parent)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_json(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or unsafe {path.name}")
    return json.loads(path.read_text())


def position(state):
    fields = [state[field] for field in ("height", "round", "step")]
    if not all(re.fullmatch(r"0|[1-9][0-9]*", str(v)) for v in fields):
        raise ValueError("Invalid signing position")
    height, rnd, step = map(int, fields)
    if height >= 2**63 or rnd >= 2**31 or step > 3:
        raise ValueError("Signing position out of range")
    if height == 0:
        if rnd or step or state.get("signature") or state.get("signbytes"):
            raise ValueError("Invalid genesis signing state")
    elif (not step or not isinstance(state.get("signature"), str)
          or not base64.b64decode(state["signature"], validate=True)
          or not isinstance(state.get("signbytes"), str)
          or not re.fullmatch(r"(?:[a-fA-F0-9]{2})+", state["signbytes"])):
        raise ValueError("Incomplete signing state")
    return height, rnd, step


def require_current(live, previous):
    if position(live) < position(previous) or (position(live) == position(previous) and live != previous):
        raise ValueError("Regressed or conflicting signing state. Keep the service stopped and reconcile offline.")


class Node:
    def __init__(self, config):
        self.cfg = config
        self.unit = config["unit"]
        self.home = Path(config["home"]).resolve(strict=True)
        self.config = self.home / "config/config.toml"
        self.data = self.home / "data"
        self.ops = self.home / ".maintenance"
        self.block = self.ops / "blocked"
        self.pending = self.ops / "pending"
        self.last = self.ops / "last"
        self.checkpoint = self.ops / "checkpoint.json"

    @contextmanager
    def lock(self, recovery=False):
        paths = [self.ops, self.data, self.config, self.config.parent, self.home / "wasm",
                 self.block, self.pending, self.last, self.checkpoint, self.ops / "lock"]
        if any(path.is_symlink() for path in paths):
            raise ValueError("Expected real maintenance, database and config paths")
        self.ops.mkdir(mode=0o700, exist_ok=True)
        sync_dir(self.home)
        with (self.ops / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not recovery and (self.block.exists() or self.pending.exists()):
                raise RuntimeError("Unfinished maintenance. Inspect the saved state before retrying.")
            yield

    def systemctl(self, verb, *args):
        prefix = ["sudo", "-n"] if verb in ("start", "stop") else []
        return subprocess.check_output(
            [*prefix, "/usr/bin/systemctl", verb, *args, self.unit], text=True, timeout=180).strip()

    def require_running(self):
        # Scheduled jobs must never revive a deliberately retired validator.
        if self.systemctl("is-active") != "active" or self.systemctl("is-enabled") != "enabled":
            raise RuntimeError("Maintenance requires an active and enabled service")

    def stop(self):
        dropins = self.systemctl("show", "-p", "DropInPaths", "--value").split()
        if not any(path.endswith("/10-maintenance.conf") for path in dropins):
            raise RuntimeError("Install the systemd maintenance guard before stopping this node")
        atomically(self.block, "Do not start until signing state has been verified.\n")
        self.systemctl("stop")
        if self.systemctl("show", "-p", "ActiveState", "--value") != "inactive":
            raise RuntimeError("Service is not stopped")

    def identity(self):
        # Identity metadata only. Never open or copy the validator key.
        key = self.home / "config/priv_validator_key.json"
        info = key.stat()
        chain_id = subprocess.check_output(
            ["jq", "-er", ".chain_id", str(self.home / "config/genesis.json")], text=True).strip()
        if chain_id != self.cfg["chain_id"] or key.is_symlink() or not key.is_file():
            raise ValueError("Unexpected chain or signer metadata")
        return {"chain": chain_id, "key_inode": info.st_ino, "key_ctime_ns": info.st_ctime_ns}

    def preflight(self):
        if self.data.stat().st_dev != self.ops.stat().st_dev:
            raise ValueError("Staging and data must share a filesystem")
        self.identity()
        state_sync.tomllib.loads(self.config.read_text())
        if any((self.home / name).exists() for name in (STATE, "data-old", "data-copy")):
            raise ValueError("Previous recovery files remain. Reconcile them offline.")

    def check_state(self, backup=None):
        live = read_json(self.data / STATE)
        position(live)
        identity = self.identity()
        if self.checkpoint.exists():
            saved = read_json(self.checkpoint)
            if saved["identity"] != identity:
                raise ValueError("Signer or chain changed. Reconcile the saved state offline.")
            require_current(live, saved["state"])
        elif backup or self.pending.exists() or self.last.exists():
            raise ValueError("Missing independent signing checkpoint")
        if backup:
            record = read_json(backup / "identity.json")
            if record != identity:
                raise ValueError("Backup belongs to a different validator or chain")
            require_current(live, read_json(backup / "data" / STATE))
        atomically(self.checkpoint, json.dumps({"identity": identity, "state": live}))
        return live

    def wait_healthy(self):
        deadline = time.monotonic() + int(self.cfg["timeout"])
        rpc = "http://127.0.0.1:" + str(self.cfg["rpc_port"])
        first = None
        while time.monotonic() < deadline:
            try:
                status = state_sync.rpc(rpc, "/status")
                if status["node_info"]["network"] != self.cfg["chain_id"]:
                    raise ValueError("Unexpected chain after restart")
                height = int(status["sync_info"]["latest_block_height"])
                if first is None:
                    first = height
                if (height > first and status["sync_info"]["catching_up"] is False
                        and self.systemctl("is-active") == "active"):
                    return
            except (OSError, URLError):
                pass
            time.sleep(5)
        raise RuntimeError("No synchronized block progress before the deadline")

    def start(self, state):
        if state != read_json(self.data / STATE) or read_json(self.checkpoint)["identity"] != self.identity():
            raise ValueError("Signing state changed before restart")
        self.block.unlink()
        sync_dir(self.ops)
        try:
            self.systemctl("start")
            self.wait_healthy()
        except BaseException:
            self.stop()
            # A trial start may already have advanced the local signing position.
            self.check_state()
            raise

    def backup_path(self, pointer):
        name = pointer.read_text().strip()
        if not re.fullmatch("backup-[a-z0-9_]+", name):
            raise ValueError("Invalid backup reference")
        directory = self.ops / name
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError("Missing backup directory")
        return directory

    def activate(self, stage, new_config, restore=None, archive_wasm=None, keep_wasm=False):
        """Rename, never reset live data. Leave a durable guard across the entire swap."""
        state_sync.tomllib.loads(new_config)
        old = self.backup_path(self.last) if self.last.exists() else None
        self.stop()
        state = self.check_state(restore)
        if archive_wasm is not None:
            # A live daemon can add its first contract while staging or stopping.
            archives.validate_wasm(self.home, self.cfg["wasm"], archive_wasm)
        swap_wasm = (restore / "swap-wasm").exists() if restore else "outside" in (archive_wasm or ())
        if keep_wasm and (self.data / "wasm").exists():
            shutil.copytree(self.data / "wasm", stage / "data/wasm")
        backup = Path(tempfile.mkdtemp(dir=self.ops, prefix="backup-"))
        atomically(backup / "identity.json", json.dumps(self.identity()))
        atomically(backup / "config.toml", self.config.read_text())
        atomically(stage / "data" / STATE, json.dumps(state))
        # A failed recovery must still point to the original rollback copy.
        atomically(self.pending, (restore or backup).name)
        if swap_wasm:
            if (self.home / "wasm").exists():
                (self.home / "wasm").rename(backup / "wasm")
            if (stage / "wasm").exists():
                (stage / "wasm").rename(self.home / "wasm")
            atomically(backup / "swap-wasm", "yes")
        self.data.rename(backup / "data")
        sync_dir(backup)
        (stage / "data").rename(self.data)
        sync_dir(self.home)
        atomically(self.config, new_config)
        self.start(state)
        # Only rotate an older, managed copy after the new node proves healthy.
        atomically(self.last, (restore or backup).name)
        self.pending.unlink()
        sync_dir(self.ops)
        if (old and not restore and old != backup and (old / "identity.json").is_file()
                and read_json(old / "identity.json") == self.identity()):
            shutil.rmtree(old)

    def resync(self, stage, text):
        (stage / "data").mkdir()
        wasm = self.data / "wasm"
        if wasm.is_dir():
            archives.space(stage, archives.tree_size(wasm))
        self.require_running()
        self.activate(stage, text, keep_wasm=True)

    def recover(self, stage):
        source = self.backup_path(self.pending if self.pending.exists() else self.last)
        # Never choose between an old and a reset state by file existence.
        if not (source / "data").is_dir():
            raise RuntimeError("Incomplete backup. Keep stopped and inspect the transaction.")
        text = (source / "config.toml").read_text()
        state_sync.tomllib.loads(text)
        archives.space(stage, archives.tree_size(source))
        if read_json(source / "identity.json") != self.identity():
            raise ValueError("Unexpected backup identity")
        shutil.copytree(source / "data", stage / "data")
        if (source / "wasm").exists():
            shutil.copytree(source / "wasm", stage / "wasm")
        self.activate(stage, text, restore=source)

    def run(self, args):
        action = args.action
        with self.lock(recovery=action == "recover"):
            self.preflight()
            if action in ("snapshot", "prune"):
                if not os.access(self.cfg["pruner"], os.X_OK):
                    raise RuntimeError("Install cosmprund before maintenance")
                if action == "snapshot":
                    self.require_running()
                    if not all(shutil.which(c) for c in ("rclone", "lz4", "tar")):
                        raise RuntimeError("Install tar, LZ4 and rclone before snapshotting")
                    output = Path(args.output).resolve()
                    if output == self.home or any(output.is_relative_to(path) for path in
                                                  (self.data, self.home / "wasm", self.ops, self.config.parent)):
                        raise ValueError("Snapshot output may not be inside the source")
                    output.mkdir(parents=True, exist_ok=True)
                    archives.space(output)
                    if self.cfg["wasm"] == "outside" and not (self.home / "wasm").is_dir():
                        raise ValueError("Missing external wasm data")
                    if self.cfg["wasm"] == "inside" and not (self.data / "wasm").is_dir():
                        raise ValueError("Missing embedded wasm data")
                    included = {"inside", "outside"} if self.cfg["wasm"] == "outside" else {"inside"}
                    archives.validate_wasm(self.home, self.cfg["wasm"], included)
                    archives.require_snapshot_pruner(self.cfg["pruner"])
                    archives.require_remote(args.prefix)
                self.require_running()
                self.stop()
                state = self.check_state()
                subprocess.run([self.cfg["pruner"], "prune", str(self.data)], check=True)
                if action == "prune":
                    self.start(state)
                    return
                height = archives.snapshot_height(self.home, self.cfg["pruner"])
                # Once the database passes db-info, a tar/output error alone must
                # not leave an otherwise healthy node stopped. start verifies state.
                try:
                    work, version, height = archives.produce(self.home, self.cfg, output, height)
                finally:
                    self.start(state)
                archives.publish(work, version, height, self.cfg["chain"], args.prefix)
                return

            archives.space(self.ops)
            with tempfile.TemporaryDirectory(dir=self.ops, prefix="stage-") as scratch:
                stage = Path(scratch)
                if action == "recover":
                    self.recover(stage)
                elif action == "restore":
                    locations = archives.read_archive(args.archive, stage)
                    archives.validate_wasm(self.home, self.cfg["wasm"], locations)
                    self.activate(stage, self.config.read_text(), archive_wasm=locations)
                else:
                    servers = read_json(HERE / "rpc.json")
                    text = state_sync.candidate(self.config.read_text(), servers, self.cfg["chain_id"])
                    if action == "sync":
                        atomically(self.config, text)
                    else:
                        self.resync(stage, text)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    for job in ("prune", "recover", "sync", "resync"):
        commands.add_parser(job)
    commands.add_parser("restore").add_argument("archive")
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("output")
    snapshot.add_argument("prefix")
    from check_unit import check_unit

    args = parser.parse_args()
    config = read_json(HERE / "node.json")
    check_unit(config["unit"], config["user"], config["home"], config["daemon"])
    Node(config).run(args)
