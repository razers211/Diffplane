"""EOS OSPF keys (vEOS-lab 4.33): the generator writes `ip ospf message-digest-key <id> sha256 0 <key>`
and EOS stores `... sha256 7 <encrypted>`, so two rows are the same key when their key IDs are
equal (key IDs are never reused with another key). A key is removed with
`no ip ospf message-digest-key <id>`."""

from typing import Any

from annet.annlib.rulebook.common import default_diff
from annet.annlib.types import Op


def _key(row: str) -> tuple[str, ...]:
    return tuple(row.split()[:4])


def key_diff(old: Any, new: Any, diff_pre: Any, _pops: Any = (Op.AFFECTED,)) -> list:
    diff = default_diff(old, new, diff_pre, _pops)
    same = ({_key(item.row) for item in diff if item.op == Op.REMOVED}
            & {_key(item.row) for item in diff if item.op == Op.ADDED})
    return [item for item in diff if _key(item.row) not in same]


def key_undo(rule: dict[str, Any], key: tuple[str, ...], diff: Any, **kwargs: Any) -> Any:
    from annet.rulebook import common

    if diff[Op.REMOVED] and not (diff[Op.ADDED] or diff[Op.AFFECTED] or diff[Op.MOVED]):
        yield False, "no " + " ".join(_key(diff[Op.REMOVED][0]["row"])), None
        return
    yield from common.default(rule, key, diff, **kwargs)
