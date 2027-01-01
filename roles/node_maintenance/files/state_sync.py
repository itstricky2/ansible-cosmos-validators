"""Prepare a complete CometBFT state-sync config without touching the live file."""
import json
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

try:
    import tomllib
except ImportError:  # Ubuntu 22.04
    import toml as tomllib


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("A state-sync provider redirected the request")


def rpc(server, path):
    with build_opener(ProxyHandler({}), NoRedirect).open(server + path, timeout=12) as response:
        data = response.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024:
            raise ValueError("Unexpectedly large RPC response")
        return json.loads(data)["result"]


def height(value):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", str(value)):
        raise ValueError("Invalid block height")
    return int(value)


def verify_servers(servers):
    if not isinstance(servers, list) or len(servers) != 2:
        raise ValueError("Configure two independent HTTPS state-sync RPC servers")
    hosts = set()
    for url in servers:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or "," in url or any(c.isspace() for c in url)):
            raise ValueError("Expected an HTTPS RPC base URL without credentials or query")
        hosts.add(parsed.hostname.rstrip(".").lower())
    if len(hosts) != 2:
        raise ValueError("Use two distinct RPC hosts from independent providers")


def checkpoint(servers, chain_id):
    verify_servers(servers)
    latest = []
    for server in servers:
        status = rpc(server, "/status")
        if status["node_info"]["network"] != chain_id or status["sync_info"]["catching_up"] is not False:
            raise ValueError("Wrong network or provider not synchronized")
        latest.append(height(status["sync_info"]["latest_block_height"]))
    target = min(latest) - 2000
    if target <= 0:
        raise ValueError("Insufficient chain history for a positive trust height")
    hashes = set()
    for server in servers:
        result = rpc(server, f"/block?height={target}")
        header = result["block"]["header"]
        digest = result["block_id"]["hash"]
        if (header["chain_id"] != chain_id or height(header["height"]) != target
                or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
            raise ValueError("Invalid checkpoint response")
        hashes.add(digest.upper())
    if len(hashes) != 1:
        raise ValueError("Independent RPC servers disagree on the checkpoint")
    return target, hashes.pop()


def candidate(text, servers, chain_id):
    original = tomllib.loads(text)
    verify_servers(servers)
    servers = [server.rstrip("/") for server in servers]
    trust_height, digest = checkpoint(servers, chain_id)
    updates = dict(enable=True, rpc_servers=",".join(servers),
                   trust_height=trust_height, trust_hash=digest)
    lines = text.splitlines(keepends=True)
    seen = set()
    active = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("["):
            active = bool(re.fullmatch(r"\s*\[statesync\]\s*(?:#.*)?", line.rstrip()))
        key = line.partition("=")[0].strip()
        if active and key in updates:
            lines[i] = f"{key} = {json.dumps(updates[key])}\n"
            seen.add(key)
    updated = "".join(lines)
    original["statesync"].update(updates)
    if seen != updates.keys() or tomllib.loads(updated) != original:
        raise ValueError("Incomplete or ambiguous [statesync] section")
    return updated
