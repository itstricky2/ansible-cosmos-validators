"""Stream CometBFT snapshots. Never unpack archive-supplied signing state."""
import hashlib
import json
import re
import sys
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def space(path, needed=0):
    # Leave a reserve even for the last member of a large archive.
    if shutil.disk_usage(path).free < needed + 128 * 1024 * 1024:
        raise OSError("Insufficient staging space")


def tree_size(root):
    if root.is_symlink():
        raise ValueError("Expected an unlinked directory")
    total = 0
    for member in root.rglob("*"):
        if member.is_symlink() or not (member.is_dir() or member.is_file()):
            raise ValueError("Cannot stage a link or special file")
        total += member.stat().st_size
    return total


def read_archive(archive, destination=None, wasm_only=False, space_at=None):
    """Validate while decompressing. Only ever create files in a fresh private stage."""
    roots = {"wasm"} if wasm_only else {"data", "wasm"}
    with Path(archive).open("rb") as source:
        if source.read(4) != b"\x04\x22\x4d\x18":
            raise ValueError("Expected an LZ4 frame")
    database = False
    locations = set()
    seen = {}
    required_dirs = set()
    unpacked_bytes = 0
    with subprocess.Popen(["lz4", "-dc", str(archive)], stdout=subprocess.PIPE) as decoder:
        with decoder.stdout, tarfile.open(fileobj=decoder.stdout, mode="r|") as stream:
            for entry in stream:
                name = Path(entry.name)
                if name == Path(".") and entry.isdir():
                    continue
                if (not name.parts or name.parts[0] not in roots or ".." in name.parts
                        or not (entry.isdir() or entry.isreg()) or entry.issparse() or name in seen
                        or ((len(name.parts) == 1 or name.parts == ("data", "wasm")) and not entry.isdir())
                        or name.name in {"priv_validator_key.json", "node_key.json"}
                        or entry.size < 0):
                    raise ValueError("Invalid snapshot path, duplicate or non-regular entry")
                # Validation before a reset must reject layouts that would only
                # fail during extraction, after the old node had been deleted.
                if ((entry.isfile() and name in required_dirs)
                        or any(seen.get(parent) is False for parent in name.parents)):
                    raise ValueError("Conflicting file and directory in snapshot")
                seen[name] = entry.isdir()
                required_dirs.update(name.parents)
                if name.parts[:2] == ("data", "priv_validator_state.json"):
                    if len(name.parts) != 2 or not entry.isfile():
                        raise ValueError("Invalid signing state path")
                    continue
                # WasmVM owns this process lock. Never import it or count it
                # as evidence that an archive includes contract bytecode.
                wasm_path = ()
                if name.parts[0] == "wasm":
                    wasm_path = name.parts[1:]
                elif name.parts[:2] == ("data", "wasm"):
                    wasm_path = name.parts[2:]
                if wasm_path[:1] == ("exclusive.lock",):
                    if len(wasm_path) != 1 or not entry.isfile():
                        raise ValueError("Invalid WasmVM lock path")
                    continue
                if entry.isfile() and entry.size:
                    unpacked_bytes += entry.size
                    if len(name.parts) >= 2 and name.parts[0] == "data" and name.parts[1] == "application.db":
                        database = True
                    if wasm_path and wasm_path[0] != "cache":
                        locations.add("outside" if name.parts[0] == "wasm" else "inside")
                if destination is None:
                    continue
                target = destination / name
                if entry.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    space(destination, entry.size)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with stream.extractfile(entry) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
            # tarfile accepts archives ending early. Require the normal second
            # end-of-archive block and drain the decoder so its checksum is checked.
            if stream.fileobj.read(512) != bytes(512):
                raise ValueError("Missing tar end marker")
            for chunk in iter(lambda: stream.fileobj.read(1024 * 1024), b""):
                if chunk.strip(b"\0"):
                    raise ValueError("Unexpected trailing archive data")
        if decoder.wait() != 0:
            raise ValueError("Snapshot decompression failed")
    if not (locations if wasm_only else database):
        raise ValueError("Missing expected snapshot contents")
    if space_at is not None:
        space(space_at, unpacked_bytes)
    return locations


def has_wasm_state(root):
    """WasmVM creates a lock, cache and empty state/wasm even without contracts."""
    pending = [root] if root.exists() else []
    while pending:
        for entry in pending.pop().iterdir():
            if entry.is_symlink():
                raise ValueError("Unexpected wasm link")
            if entry == root / "exclusive.lock" and entry.is_file():
                continue
            if entry == root / "cache" and entry.is_dir():
                continue
            if entry in (root / "state", root / "state/wasm") and entry.is_dir():
                pending.append(entry)
                continue
            # Treat every other file or layout conservatively.
            return True
    return False


def validate_wasm(home, location, available):
    if location not in ("", "inside", "outside"):
        raise ValueError("Unknown wasm layout")
    for name, path in (("inside", home / "data/wasm"), ("outside", home / "wasm")):
        if path.is_symlink():
            raise ValueError("Unexpected wasm link")
        if name not in available and (location == name or has_wasm_state(path)):
            raise ValueError(f"Missing {name} wasm data. Refusing to discard contract state.")


def require_snapshot_pruner(pruner):
    """Some cosmprund builds support pruning but cannot report a snapshot height."""
    help_text = subprocess.run([pruner, "--help"], capture_output=True, text=True, timeout=15)
    commands = re.findall(r"^\s*(?:cosmprund\s+)?(prune|db-info)(?=\s|$)",
                          help_text.stdout + "\n" + help_text.stderr, re.MULTILINE)
    if help_text.returncode or set(commands) != {"prune", "db-info"}:
        raise RuntimeError("Snapshots need a cosmprund build with prune and db-info commands")


def require_remote(prefix):
    """Check cron's actual configuration and read access before any downtime."""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*:[A-Za-z0-9_-][A-Za-z0-9_.-]*"
                        r"(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*/(?:mainnet|testnet)", prefix):
        raise ValueError("Expected a named rclone remote, bucket and network")
    remotes = subprocess.run(["rclone", "listremotes", "--ask-password=false"],
                             text=True, capture_output=True, timeout=20)
    if remotes.returncode or prefix.split(":")[0] + ":" not in remotes.stdout.splitlines():
        raise RuntimeError("Configure the snapshot remote for the service account")
    listing = subprocess.run(["rclone", "lsf", prefix, "--max-depth", "1", "--retries", "1",
                              "--ask-password=false"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=60)
    if listing.returncode:
        raise RuntimeError("Cannot list the snapshot destination. Verify the network prefix and permissions.")


def compress(folder, paths, target):
    with target.open("xb") as output:
        cmd = ["tar", "-C", str(folder), "--exclude=data/priv_validator_state.json",
               "--exclude=priv_validator_key.json", "--exclude=node_key.json",
               "--anchored", "--exclude=wasm/exclusive.lock", "--exclude=data/wasm/exclusive.lock",
           "--no-anchored", "--exclude=*/wasm/cache", "--exclude=wasm/cache", "-cf", "-", *paths]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE) as tar:
            try:
                subprocess.run(["lz4", "-c"], stdin=tar.stdout, stdout=output, check=True)
            finally:
                tar.stdout.close()
            if tar.wait() != 0:
                raise RuntimeError("tar failed, refusing to publish a partial snapshot")


def snapshot_height(home, pruner):
    info = subprocess.check_output([pruner, "db-info", str(home / "data")])
    height = int(json.loads(info)["last_block_height"])
    if height <= 0:
        raise ValueError("Invalid snapshot height")
    return height


def produce(home, config, output, height):
    """Read the stopped, successfully pruned database without modifying it."""
    output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=output, prefix="snapshot-"))
    version = f"{config['chain']}_{height}_{uuid4().hex[:12]}"
    paths = ["data"]
    if config["wasm"] == "outside":
        paths.append("wasm")
    compress(home, paths, work / (version + ".tar.lz4"))
    if config["wasm"]:
        base = home / "data" if config["wasm"] == "inside" else home
        compress(base, ["wasm"], work / (version + "_wasmonly.tar.lz4"))
    return work, version, height


def publish(work, version, height, chain, prefix):
    """Keep the local job directory on any failure. Publish metadata last."""
    remote = f"{prefix}/{chain}"
    objects = [(version + ".tar.lz4", remote, chain + "_latest.tar.lz4")]
    extra = version + "_wasmonly.tar.lz4"
    if (work / extra).exists():
        objects.append((extra, f"{prefix}/wasm/{chain}", chain + "_wasmonly.tar.lz4"))
    for filename, _, _ in objects:
        read_archive(work / filename, wasm_only=filename == extra)
    for filename, directory, _ in objects:
        subprocess.run(["rclone", "copyto", "--immutable", str(work / filename),
                        f"{directory}/{filename}"], check=True)
        subprocess.run(["rclone", "check", "--download", "--one-way", "--include", filename,
                        str(work), directory], check=True)
    for filename, directory, latest in reversed(objects):
        subprocess.run(["rclone", "copyto", f"{directory}/{filename}",
                        f"{directory}/{latest}"], check=True)
    metadata = work / "metadata.txt"
    now = datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256()
    with (work / objects[0][0]).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    metadata.write_text(f"FILENAME: {version}.tar.lz4\nCREATED ON: {now}\nBLOCK_HEIGHT: {height}\n"
                        f"SHA256: {digest.hexdigest()}\n")
    subprocess.run(["rclone", "copyto", str(metadata), remote + "/metadata.txt"], check=True)
    shutil.rmtree(work)


if __name__ == "__main__":
    if sys.argv[1] == "check-pruner":
        require_snapshot_pruner(sys.argv[2])
    else:
        # Run on the target before an explicit bootstrap reset can delete anything.
        archive, directory, wasm = sys.argv[1:]
        home = Path(directory)
        locations = read_archive(archive, space_at=home if home.exists() else home.parent)
        validate_wasm(home, wasm, locations)
