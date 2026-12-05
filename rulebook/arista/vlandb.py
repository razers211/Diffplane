"""EOS VLAN removal (vEOS-lab 4.33): `no vlan <n>` is refused while the VLAN is in the trunk group
of the MLAG peer-link ("VLAN<n> is a member of the trunk group ... no vlans deleted"); leaving the
trunk group inside the VLAN first is accepted (a warning only). So a removed VLAN with a trunk
group (the bypass and the MLAG VRF peering VLANs) has its rows undone first; the rest is Annet's
own ranged-VLAN logic.
"""

from typing import Any

from annet.annlib.types import Op
from annet.rulebook.arista import vlandb
from annet.rulebook.generic.vlandb import parse_row


def _rows(children: dict) -> list[str]:
    return [each["row"] for entry in (children or {}).values() for item in entry["items"].values()
            for actions in item.values() for each in actions]


def trunk_group_first(rule: dict[str, Any], key: tuple[str, ...], diff: dict, **kwargs: Any):
    kept = {v for action in diff[Op.ADDED] for v in parse_row(action["row"])[1]}
    for action in diff[Op.REMOVED]:
        if not set(parse_row(action["row"])[1]) & kept and any(r.startswith("trunk group") for r in _rows(action["children"])):
            yield True, action["row"], action["children"]
    # `no vlan` itself: Annet's, sent after the VLAN blocks (rulebook/texts/arista.order)
    yield from vlandb.simple(rule, key, diff, **kwargs)
