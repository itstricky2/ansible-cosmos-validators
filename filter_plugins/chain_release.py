"""Strict release checks for Cosmos daemons and the live ABCI endpoint."""
import re

from ansible.errors import AnsibleFilterError


def release_version(value):
    result = str(value).strip().removeprefix("v")
    if not re.fullmatch(r"\d+(?:\.\d+)*(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", result):
        raise AnsibleFilterError("Expected a single daemon version, optionally prefixed by v")
    return result


def release_matches(reported, expected):
    target = release_version(expected)
    try:
        return release_version(reported) == target
    except AnsibleFilterError:
        return False


def _precedence(value):
    version, _, pre = release_version(value).split("+")[0].partition("-")
    parts = tuple(map(int, version.split(".")))
    # A final release sorts above any prerelease. Numeric identifiers sort first.
    suffix = tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre.split("."))
    return parts, not pre, suffix


def release_newer(reported, expected):
    return _precedence(reported) > _precedence(expected)


class FilterModule:
    def filters(self):
        return {"release_matches": release_matches, "release_newer": release_newer}
