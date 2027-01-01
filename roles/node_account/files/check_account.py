"""Read-only account checks. No account records or cron contents go to Ansible."""
import grp
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path


def check_cron(operator, chain):
    if not chain or not shutil.which("crontab"):
        return
    listing = subprocess.run(["crontab", "-u", operator, "-l"], capture_output=True, text=True,
                             env={**os.environ, "LC_ALL": "C"}, timeout=15)
    if listing.returncode == 1 and listing.stderr.strip() == f"no crontab for {operator}":
        return
    if listing.returncode:
        raise SystemExit("Cannot check the old operator's crontab. Check it offline.")
    markers = {f"#Ansible: {chain} {job}" for job in ("snapshot", "resync")}
    scripts = (f"/snapshot/{chain}.sh", f"/state_sync/resync/{chain}_resync.sh")
    for raw in listing.stdout.splitlines():
        line = raw.strip()
        if line in markers or (not line.startswith("#") and any(path in line for path in scripts)):
            raise SystemExit("Disable the legacy cron jobs under the SSH operator before migrating.")


def check_account(name, directory, operator, operation, chain):
    home = Path(directory)
    admin = pwd.getpwnam(operator)
    if (not re.fullmatch(r"/(?:home|srv|archive|var/lib)(?:/[A-Za-z0-9_-]+)+", directory)
            or home.resolve() != home or home.is_relative_to(Path(admin.pw_dir).resolve())):
        raise SystemExit("Use a dedicated private runtime home outside the operator's home.")
    privileged = {"root", "sudo", "admin", "wheel", "docker", "lxd", "disk"}
    if name in privileged:
        raise SystemExit("Do not reuse a privileged group for the runtime account.")
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        if operation == "provision" and not home.exists():
            return
        raise SystemExit("Provision a dedicated runtime account with its own home first.") from None

    if (account.pw_uid in (0, admin.pw_uid) or account.pw_dir != directory
            or account.pw_shell not in ("/bin/false", "/sbin/nologin", "/usr/sbin/nologin")
            or grp.getgrgid(account.pw_gid).gr_name != name):
        raise SystemExit("Choose a dedicated runtime account with its own group, home and non-login shell.")
    groups = {grp.getgrgid(group).gr_name for group in os.getgrouplist(name, account.pw_gid)}
    if groups.intersection(privileged):
        raise SystemExit("Remove the runtime account from every privileged group first.")
    # Query policy only. Never invoke a command as the service user or reveal its sudo rules.
    policy = subprocess.run(["sudo", "-n", "-l", "-U", name, "/bin/sh"], capture_output=True, timeout=15)
    if policy.returncode == 0:
        raise SystemExit("Remove broad sudo rights from the service account before proceeding.")
    if policy.returncode != 1:
        raise SystemExit("Cannot verify service account sudo policy.")
    if (not home.is_dir() or home.stat().st_uid != account.pw_uid
            or (operation != "provision" and
                (home.stat().st_gid != account.pw_gid or home.stat().st_mode & 0o777 != 0o700))):
        raise SystemExit("Use a private runtime home owned by the service account and group with mode 0700.")
    check_cron(operator, chain)


if __name__ == "__main__":
    check_account(*sys.argv[1:])
