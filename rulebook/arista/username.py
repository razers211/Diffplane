"""EOS local accounts (vEOS-lab 4.33): the generator writes `username <n> <rights> secret 0 <password>`
and EOS stores `... secret sha512 <hash>`, a new hash at every write, so two rows are the same account
when everything before `secret` is equal: the password is compared by presence (a reset is delete,
deploy, add). Changes and removals are Annet's own rule (`no username <n>`, rights retyped)."""

from typing import Any

from annet.annlib.rulebook.common import default_diff
from annet.annlib.types import Op


def _account(row: str) -> str:
    return row.split(" secret ", 1)[0]


def user_diff(old: Any, new: Any, diff_pre: Any, _pops: Any = (Op.AFFECTED,)) -> list:
    diff = default_diff(old, new, diff_pre, _pops)
    same = ({_account(item.row) for item in diff if item.op == Op.REMOVED}
            & {_account(item.row) for item in diff if item.op == Op.ADDED})
    return [item for item in diff if _account(item.row) not in same]

