import json
import os
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.fabric import fabric_settings

KEYCHAIN = "fabric-ospf"   # V300 lowers keychain names
ALGORITHM = "hmac-sha-256"
EOS_ALGORITHM = "sha256"
# When a key starts to be accepted. A fixed past date: rolls never depend on a switch's clock.
RECEIVE_FROM = "00:00 2020-01-01"


class MissingOspfKey(Exception):
    pass


def ospf_auth(device: Any) -> dict:
    """The fabric's OSPF authentication (`fabric.ospf_auth`): `site`, `enabled`, `keys` [key IDs],
    `send` (the ID switches send with). Kept with `enabled` false once on, so the removal is owned."""
    return ((device.config_context or {}).get("fabric") or {}).get("ospf_auth") or {}


def keys(auth: dict) -> list[tuple[int, str]]:
    """(key ID, key) of each key in intent, from OSPF_KEYS."""
    stored = json.loads(os.environ.get("OSPF_KEYS") or "{}").get(auth["site"]) or {}
    for key_id in auth["keys"]:
        if str(key_id) not in stored:
            raise MissingOspfKey(f"OSPF key {key_id} of {auth['site']} is not in OSPF_KEYS: "
                                 "only the orchestrator's runs have the keys")
    return [(key_id, stored[str(key_id)]) for key_id in auth["keys"]]


def eos_link_lines(device: Any) -> Iterator[tuple[str, ...]]:
    """EOS (vEOS-lab 4.33) has no OSPFv2 keychain: each link carries its keys (16 characters at most,
    stored encrypted) and sends with the highest key ID. A key added on one end first keeps the
    adjacency up (EOS matches the key ID in the packet), so a roll's middle step changes nothing
    there."""
    auth = ospf_auth(device)
    if not auth.get("enabled"):
        return
    yield ("ip ospf authentication message-digest",)
    for key_id, key in keys(auth):
        yield "ip ospf message-digest-key", str(key_id), EOS_ALGORITHM, "0", key


class OspfKeychain(PartialGenerator):
    """The keychain OSPF authenticates fabric links with.

    Keys are random, kept in the platform database and given to each run in OSPF_KEYS, never in
    NetBox. A roll is three deploys with no clock involved: a new key accepted everywhere, then
    `default send-key-id` moved to it, then the old key removed. V300 refuses overlapping send
    times, so keys have no send time. The Ospf generator writes each link's line.
    """

    TAGS = ["underlay", "ospf"]

    def acl_huawei(self, device: Any) -> str:
        return f"keychain {KEYCHAIN} ~\n    ~ %global" if ospf_auth(device) else ""

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        auth = ospf_auth(device)
        if not auth.get("enabled"):
            return
        fabric_settings(device)   # fails on a missing fabric context, as every generator
        with self.block("keychain", KEYCHAIN, "mode absolute"):
            for key_id, key in keys(auth):
                with self.block("key-id", key_id):
                    yield "algorithm", ALGORITHM
                    yield "key-string cipher", key
                    yield "receive-time", RECEIVE_FROM, "duration infinite"
                    if key_id == auth["send"]:
                        yield "default send-key-id"
