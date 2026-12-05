"""EOS SNMPv3 users (vEOS-lab 4.33): the generator writes `snmp-server user <u> <group> v3` (the
password job types the passwords), and EOS then stores
    snmp-server user <u> <group> v3 localized <engine ID> auth <alg> <key> priv <alg> <key>
so two rows are the same user when their first five words are equal. A user in another group is
a change (the user is retyped without passwords, then the password job types them again)."""

from typing import Any

from annet.annlib.rulebook.common import default_diff
from annet.annlib.types import Op


def _user(row: str) -> tuple[str, ...]:
    return tuple(row.split()[:5])


def user_diff(old: Any, new: Any, diff_pre: Any, _pops: Any = (Op.AFFECTED,)) -> list:
    diff = default_diff(old, new, diff_pre, _pops)
    removed = {_user(item.row) for item in diff if item.op == Op.REMOVED}
    added = {_user(item.row) for item in diff if item.op == Op.ADDED}
    same = removed & added
    return [item for item in diff if _user(item.row) not in same]


def user_undo(rule: dict[str, Any], key: tuple[str, ...], diff: Any, **kwargs: Any) -> Any:
    """A removed user goes with `no snmp-server user <u> <group> v3` (vEOS-lab 4.33), never its
    stored line with the localized key."""
    from annet.rulebook import common

    if diff[Op.REMOVED] and not (diff[Op.ADDED] or diff[Op.AFFECTED] or diff[Op.MOVED]):
        yield False, "no " + " ".join(_user(diff[Op.REMOVED][0]["row"])), None
        return
    yield from common.default(rule, key, diff, **kwargs)
