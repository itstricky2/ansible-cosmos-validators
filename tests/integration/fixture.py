"""Ansible action doubles. Loaded only by the network-isolated container tests."""
import hashlib
from pathlib import Path

from ansible.plugins.action import ActionBase


class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        args = self._task.args
        action = self._task.action.split(".")[-1]
        host = task_vars["inventory_hostname"]
        fixtures = Path("/tmp/fixture")
        if not Path("/.dockerenv").exists() or not fixtures.is_dir():
            return {"failed": True, "msg": "Refusing to use test doubles outside the test container"}
        if action == "stat":
            # Pretend a signer has been provisioned without creating any key material.
            if args["path"].endswith("/ecies_keys.json") or args["path"] == "/var/run/reboot-required":
                return {"stat": {"exists": True}}
            return self._execute_module(module_name="ansible.builtin.stat", module_args=args, task_vars=task_vars)
        if action == "service_facts":
            state = (fixtures / "state").read_text()
            service = dict(state=state, status="enabled")
            units = {} if host == "dev" else {"cosmovisor-cosmos.service": service}
            if (fixtures / "patch").exists():
                units = {} if host == "alpha" else {"horcrux.service": service}
            return {"ansible_facts": {"services": units}}
        if action == "uri" and args.get("method") == "HEAD":
            return {"changed": False, "status": 200}
        if action == "command":
            argv = args.get("argv", [])
            if len(argv) == 4 and argv[1].endswith("/maintenance.py") and argv[2] == "restore":
                args = dict(args, argv=[argv[0], "/review/tests/integration/maintenance_job.py", *argv[1:]])
            return self._execute_module(module_name="ansible.builtin.command", module_args=args, task_vars=task_vars)
        if action == "get_url":
            if args["url"] == "https://example.test/snapshot.tar.lz4":
                data = (fixtures / "snapshot").read_bytes()
                digest = "sha256:" + hashlib.sha256(data).hexdigest()
                if args.get("checksum", digest) != digest:
                    return {"failed": True, "msg": "Checksum mismatch"}
                path = Path(args["dest"])
                assert path.parent == Path("/home/cosmos/alpha")
                path.write_bytes(data)
                with (fixtures / "downloads").open("a") as log:
                    print(path.name, file=log)
                return {"changed": True}
            if args["url"].startswith("https://snapshots.polkachu.com/"):
                Path(args["dest"]).write_text('{"chain_id":"cosmoshub-4"}')
                return {"changed": True}
            if not args["url"].startswith("https://github.com/cosmos/gaia/"):
                return {"failed": True, "msg": "Unexpected artifact"}
            path = Path(args["dest"])
            if (fixtures / "binary").exists():
                data = (fixtures / "binary").read_bytes()
                if "sha256:" + hashlib.sha256(data).hexdigest() != args.get("checksum"):
                    return {"failed": True, "msg": "Unexpected binary checksum"}
                path.write_bytes(data)
            else:
                path.write_text("#!/bin/sh\necho 29.2.0\n")
            path.chmod(0o755)
            return {"changed": True}
        if action == "systemd":
            if self._play_context.become_user != "root":
                return {"failed": True, "msg": "Expected service control as root"}
            event = args.get("state", "enabled" if args.get("enabled") else "reload")
            if args.get("daemon_reload"):
                (fixtures / "uninstalled").unlink(missing_ok=True)
            with (fixtures / "events").open("a") as out:
                print(host, event, file=out)
            if (fixtures / ("fail-" + event)).exists():
                return {"failed": True, "msg": "Simulated service failure"}
            if event in ("started", "restarted") and not (fixtures / "stale").exists():
                (fixtures / "version").write_text("29.2.0")
            return {"changed": True}
        if action == "reboot" or (action == "apt" and args.get("upgrade")):
            with (fixtures / "events").open("a") as out:
                print(host, action, file=out)
            return {"changed": True}
        if action in ("apt", "ufw", "cloudflare_dns"):
            return {"changed": False}
        return {"failed": True, "msg": "Unexpected fixture action"}
