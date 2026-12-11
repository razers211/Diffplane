"""Masking secrets in what the API returns."""

from orchestrator.redact import MASK, redact


def test_vrp_cipher_text_is_masked_in_every_form():
    lines = [
        '- snmp-agent community read cipher %@%##!!!!"!!!!#AbCd:*Ef!!%@%# alias ro-0a1b2c3d',
        "  key-string cipher %^%#a1b2%^%#",
        "snmp-agent usm-user v3 nms authentication-mode sha2-256 cipher %+%#x y%+%#",
        "  authentication-mode hmac-sha256 password %$%$q%w$e%$%$",
    ]
    masked = redact("\n".join(lines)).splitlines()
    assert masked == [
        f"- snmp-agent community read cipher {MASK} alias ro-0a1b2c3d",
        f"  key-string cipher {MASK}",
        f"snmp-agent usm-user v3 nms authentication-mode sha2-256 cipher {MASK}",
        f"  authentication-mode hmac-sha256 password {MASK}",
    ]


def test_text_without_cipher_is_unchanged(monkeypatch):
    monkeypatch.setenv("SNMP_COMMUNITY", "s3cret")
    assert redact("ping 50%%#done and 100%") == "ping 50%%#done and 100%"
    assert redact("community s3cret") == f"community {MASK}"


def test_cipher_masking_matches_the_rule_in_linear_time():
    import random
    import time

    from orchestrator.redact import MASK, VRP_CIPHER, _mask_cipher

    rng = random.Random(7)
    for _ in range(3000):
        text = "".join(rng.choice(["%@%#", "%^%#", "%+%#", "%$%$", "%", "@", "#", "a", " ", "\n"])
                       for _ in range(rng.randint(0, 40)))
        assert _mask_cipher(text) == VRP_CIPHER.sub(MASK, text), repr(text)
    hostile = "".join(f"%{a}%{b}" for a in "@^+$" for b in "#$") * 2000   # no delimiter closes twice... and many open
    start = time.perf_counter()
    _mask_cipher(hostile + "x" * 50000)
    assert time.perf_counter() - start < 1


def test_eos_type_7_cipher_text_is_masked():
    """EOS's type 7 is reversible: the cipher text is the secret (vEOS-lab 4.33 stores keys this way)."""
    text = ("no radius-server host 192.0.2.20 vrf MGMT key 7 1443475859522F2D257F\n"
            "   ip ospf message-digest-key 1 sha256 7 0123abcd456ef==\n"
            "   neighbor 192.0.2.1 password 7 Zx9/Ab==\n"
            "ip address 192.0.2.7 255.255.255.0")
    assert redact(text) == (f"no radius-server host 192.0.2.20 vrf MGMT key 7 {MASK}\n"
                            f"   ip ospf message-digest-key 1 sha256 7 {MASK}\n"
                            f"   neighbor 192.0.2.1 password 7 {MASK}\n"
                            "ip address 192.0.2.7 255.255.255.0")
