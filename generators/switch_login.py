import json
import os
from collections.abc import Iterator
from typing import Any

from annet.generators import PartialGenerator

from generators.fabric import fabric_settings, management_vrf

NAME = "fab-radius"   # the template and both schemes
VPN = "_management_vpn_"   # referenced only, never changed
AUTH_PORT, ACCT_PORT = 1812, 1813


class MissingRadiusKey(Exception):
    pass


def switch_login(device: Any) -> dict:
    """`fabric.switch_login`: `site`, `enabled`, `domain`, `servers` [addresses]. Kept with `enabled`
    false once set, so the removal is owned."""
    return ((device.config_context or {}).get("fabric") or {}).get("switch_login") or {}


def local_accounts(device: Any) -> dict:
    """`fabric.local_accounts`: `site`, `accounts` {name: level}, `owned` [every name it ever had]."""
    return ((device.config_context or {}).get("fabric") or {}).get("local_accounts") or {}


def _key(login: dict) -> str:
    key = json.loads(os.environ.get("RADIUS_KEYS") or "{}").get(login["site"])
    if not key:
        raise MissingRadiusKey(f"the RADIUS key of {login['site']} is not in RADIUS_KEYS: "
                               "only the orchestrator's runs have it")
    return key


class SwitchLogin(PartialGenerator):
    """People's logins over RADIUS (amending "never manage the management
    plane" for exactly these items): a separate domain, so `user@<domain>` goes to RADIUS then local
    and the default domain, the platform's accounts, stays local-only. Accounting on, no command
    authorization; the privilege comes from the RADIUS answer.

    It also writes people's local accounts made from the GUI (`fabric.local_accounts`): owned by exact
    name, so hand-made accounts and the platform's own are never touched. The password is the initial
    one: VRP makes the user change it at first login, and the rule compares it by presence.

    These lines reach a switch only under `commit trial` (`DeployJobs._deploy_login`). The ACL names
    exactly the platform's objects: never `domain default`, a default scheme or a `local-user`.
    """

    TAGS = ["management"]

    def acl_huawei(self, device: Any) -> str:
        login, accounts = switch_login(device), local_accounts(device)
        if not login and not accounts:
            return ""
        acl = ["aaa %cant_delete=1"]
        if login:
            acl[:0] = [f"radius-server template {NAME}", "    ~ %global"]
            acl += [f"    authentication-scheme {NAME}", "        ~ %global",
                    f"    accounting-scheme {NAME}", "        ~ %global",
                    f"    domain {login['domain']}", "        ~ %global"]
        acl += [f"    local-user {name} ~" for name in accounts.get("owned", [])]
        return "\n".join(acl)

    # EOS has no login domains: local accounts are tried first and only names the switch does not
    # have go to RADIUS (`local group radius`). `group radius local` would use local accounts only
    # while every server is unreachable: a server's reject locks the platform's own accounts out
    # (vEOS-lab 4.33). The privilege comes from the RADIUS answer (`shell:priv-lvl`), else 1.
    # The switch's RADIUS client is the platform's here: hand-made servers show as removals.
    # People's local accounts are owned by exact name, as on VRP; EOS hashes the password
    # (`secret sha512 ...`), so it is compared by presence (rulebook.arista.username).
    # With switch login or local accounts, EOS command authorization is on: with no enable password,
    # any privilege-1 session could `enable` into config (vEOS-lab 4.33), so each person's role
    # decides; a RADIUS answer without a role gets no command at all ("Unknown role", vEOS-lab 4.33).
    def acl_arista(self, device: Any) -> str:
        owned = local_accounts(device).get("owned", [])
        acl = [f"username {name} ~" for name in owned]
        if switch_login(device) or owned:
            acl += ["aaa authorization exec default ~", "aaa authorization commands all default ~"]
        if switch_login(device):
            acl += ["radius-server host ~", "ip radius vrf * source-interface ~",
                    "aaa authentication login default ~", "aaa accounting exec default ~"]
        return "\n".join(acl)

    def run_arista(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        login, accounts = switch_login(device), local_accounts(device)
        passwords = json.loads(os.environ.get("LOCAL_PASSWORDS") or "{}").get(accounts.get("site")) or {}
        for name, level in sorted((accounts.get("accounts") or {}).items()):
            if name not in passwords:
                raise MissingRadiusKey(f"the password of {name} is not in LOCAL_PASSWORDS")
            # level 3 may change config; EOS stores privilege 1 (the default) without the word
            rights = "privilege 15 role network-admin" if level == 3 else "role network-operator"
            yield f"username {name} {rights} secret 0", passwords[name]   # 0: clear text, hashed by EOS
        if not login.get("enabled"):
            if accounts.get("accounts"):
                yield "aaa authorization exec default local"   # land at the account's own privilege
                yield "aaa authorization commands all default local"
            return
        key, vrf = _key(login), management_vrf(device)
        for server in login["servers"]:
            yield "radius-server host", server, "vrf", vrf, "key", key   # stored as `key 7 <cipher>`
        yield "ip radius vrf", vrf, "source-interface Management1"
        yield "aaa authentication login default local group radius"
        yield "aaa authorization exec default local group radius"
        yield "aaa authorization commands all default local"   # RADIUS gives no command answers: the role does
        yield "aaa accounting exec default start-stop group radius"

    def run_huawei(self, device: Any) -> Iterator[str | tuple[str, ...]]:
        login, accounts = switch_login(device), local_accounts(device)
        if not login.get("enabled") and not accounts.get("accounts"):
            return
        fabric_settings(device)   # fails on a missing fabric context, as every generator
        if login.get("enabled"):
            key = _key(login)
            with self.block("radius-server template", NAME):
                yield "radius-server user-name domain-included"   # VRP adds it (a test switch)
                yield "radius-server shared-key cipher", key
                for server in login["servers"]:
                    yield "radius-server accounting", server, ACCT_PORT, "vpn-instance", VPN, "weight 80"
                    yield "radius-server authentication", server, AUTH_PORT, "vpn-instance", VPN, "weight 80"
        with self.block("aaa"):
            if login.get("enabled"):
                with self.block("authentication-scheme", NAME):
                    yield "authentication-mode radius local"
                with self.block("accounting-scheme", NAME):
                    yield "accounting-mode radius"
                with self.block("domain", login["domain"]):
                    yield "authentication-scheme", NAME
                    yield "accounting-scheme", NAME
                    yield "radius-server", NAME
            passwords = json.loads(os.environ.get("LOCAL_PASSWORDS") or "{}").get(accounts.get("site")) or {}
            for name, level in sorted((accounts.get("accounts") or {}).items()):
                if name not in passwords:
                    raise MissingRadiusKey(f"the password of {name} is not in LOCAL_PASSWORDS")
                yield f"local-user {name} password irreversible-cipher", passwords[name]
                yield f"local-user {name} privilege level", level
                yield f"local-user {name} service-type ssh"
