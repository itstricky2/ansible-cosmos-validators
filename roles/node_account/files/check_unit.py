"""Verify the loaded service and the local writer agree on the node home."""
import os
import pwd
import re
import shlex
import subprocess
import sys
from pathlib import Path


def check_unit(unit, user, directory, daemon, operation="existing"):
    account = pwd.getpwuid(os.geteuid())
    home = Path(directory)
    if (account.pw_name != user or account.pw_uid == 0 or home.parent != Path(account.pw_dir)
            or home.resolve() != home or home.name in ("", ".", "..")):
        raise SystemExit("Unexpected runtime account or node home.")
    for path in (home, home / "config", home / "data"):
        if path.is_symlink() or (path.exists() and (not path.is_dir() or path.stat().st_uid != account.pw_uid)):
            raise SystemExit("Reconcile node directory ownership and links offline.")
    properties = ("LoadState,FragmentPath,NeedDaemonReload,User,Group,MainPID,ExecStart,"
                  "Environment,EnvironmentFiles,UnsetEnvironment")
    # Unit arguments and environment can contain credentials. Never echo the response.
    result = subprocess.run(["systemctl", "show", unit, "--all", "--property=" + properties],
                            capture_output=True, text=True, timeout=15)
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    fragment = Path(f"/etc/systemd/system/{unit}.service")
    if (fields.get("LoadState") == "not-found" and operation == "install"
            and result.returncode in (0, 4) and not os.path.lexists(fragment)):
        return "not-found"
    if result.returncode or fields.get("LoadState") != "loaded" or fields.get("NeedDaemonReload") != "no":
        raise SystemExit("Load the expected systemd unit and run daemon-reload before maintenance.")
    if (unit != "horcrux" and operation in ("install", "remove")
            and (fields.get("FragmentPath") != str(fragment) or fragment.is_symlink())):
        raise SystemExit("Migrate the loaded unit to the managed systemd path before reset or removal.")
    if fields.get("User") != user or fields.get("Group", "") not in ("", user):
        raise SystemExit("Never replace a service under the wrong identity. Migrate the unit offline first.")
    pid = int(fields["MainPID"])
    if pid and Path(f"/proc/{pid}").stat().st_uid != account.pw_uid:
        raise SystemExit("The running service still belongs to another account. Stop it offline.")
    signer = unit == "horcrux"
    expected = str(home.parent / "go/bin" / ("horcrux" if signer else "cosmovisor"))
    start = fields.get("ExecStart", "")
    commands = re.findall(r"(?:^|\s)argv\[\]=(.*?) ;", start)
    try:
        argv = shlex.split(commands[0]) if len(commands) == 1 else []
        env = dict(item.split("=", 1) for item in shlex.split(fields.get("Environment", "")) if "=" in item)
    except ValueError:
        raise SystemExit("Cannot verify the service unit paths.") from None
    homes = [arg.split("=", 1)[1] if "=" in arg else (argv[i + 1:i + 2] or [""])[0]
             for i, arg in enumerate(argv) if arg == "--home" or arg.startswith("--home=")]
    if (f" path={expected} ;" not in start or not argv or argv[0] != expected or homes != [directory]
            or fields.get("EnvironmentFiles") or fields.get("UnsetEnvironment")
            or (not signer and (env.get("DAEMON_HOME") != directory or env.get("DAEMON_NAME") != daemon))):
        raise SystemExit("Verify the unit paths, --home and daemon environment before continuing.")
    return "loaded"


if __name__ == "__main__":
    print(check_unit(*sys.argv[1:]))
