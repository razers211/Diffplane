"""EOS RADIUS servers (vEOS-lab 4.33): the generator writes `radius-server host <ip> vrf <v> key <key>`
and EOS stores `... key 7 <cipher>`, a new cipher at every write, so two rows are the same server
when everything before `key` is equal. The key is compared by presence: a new key needs switch login
off and deployed first (orchestrator/switch_login.py). EOS removes a server with the full line."""

from typing import Any

from annet.annlib.rulebook.common import default_diff
from annet.annlib.types import Op


def _server(row: str) -> str:
    return row.split(" key ", 1)[0]


def host_diff(old: Any, new: Any, diff_pre: Any, _pops: Any = (Op.AFFECTED,)) -> list:
    diff = default_diff(old, new, diff_pre, _pops)
    same = ({_server(item.row) for item in diff if item.op == Op.REMOVED}
            & {_server(item.row) for item in diff if item.op == Op.ADDED})
    return [item for item in diff if _server(item.row) not in same]
