"""Stream CometBFT snapshots. Never unpack archive-supplied signing state."""
import json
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


def read_archive(archive, destination=None, wasm_only=False):
    """Validate while decompressing. Only ever create files in a fresh private stage."""
    roots = {"wasm"} if wasm_only else {"data", "wasm"}
    database = False
    wasm = False
    seen = set()
    with subprocess.Popen(["lz4", "-dc", str(archive)], stdout=subprocess.PIPE) as decoder:
        with decoder.stdout, tarfile.open(fileobj=decoder.stdout, mode="r|") as stream:
            for entry in stream:
                name = Path(entry.name)
                if name == Path(".") and entry.isdir():
                    continue
                if (not name.parts or name.parts[0] not in roots or ".." in name.parts
                        or not (entry.isdir() or entry.isreg()) or entry.issparse() or name in seen
                        or name.name in {"priv_validator_key.json", "node_key.json"}
                        or entry.size < 0):
                    raise ValueError("Invalid snapshot path, duplicate or non-regular entry")
                seen.add(name)
                if name.parts[:2] == ("data", "priv_validator_state.json"):
                    if len(name.parts) != 2 or not entry.isfile():
                        raise ValueError("Invalid signing state path")
                    continue
                if entry.isfile() and entry.size:
                    if len(name.parts) >= 2 and name.parts[0] == "data" and name.parts[1] == "application.db":
                        database = True
                    if name.parts[0] == "wasm":
                        wasm = True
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
    if not (wasm if wasm_only else database):
        raise ValueError("Missing expected snapshot contents")


def compress(folder, paths, target):
    with target.open("xb") as output:
        cmd = ["tar", "-C", str(folder), "--exclude=data/priv_validator_state.json",
               "--exclude=priv_validator_key.json", "--exclude=node_key.json",
               "--exclude=*/wasm/cache", "--exclude=wasm/cache", "-cf", "-", *paths]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE) as tar:
            try:
                subprocess.run(["lz4", "-c"], stdin=tar.stdout, stdout=output, check=True)
            finally:
                tar.stdout.close()
            if tar.wait() != 0:
                raise RuntimeError("tar failed, refusing to publish a partial snapshot")


def produce(home, config, output):
    """Must run under the node lock, while the service is stopped."""
    pruner = config["pruner"]
    subprocess.run([pruner, "prune", str(home / "data")], check=True)
    info = subprocess.check_output([pruner, "db-info", str(home / "data")])
    height = int(json.loads(info)["last_block_height"])
    if height <= 0:
        raise ValueError("Invalid snapshot height")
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
    metadata.write_text(f"FILENAME: {version}.tar.lz4\nCREATED ON: {now}\nBLOCK_HEIGHT: {height}\n")
    subprocess.run(["rclone", "copyto", str(metadata), remote + "/metadata.txt"], check=True)
    shutil.rmtree(work)
