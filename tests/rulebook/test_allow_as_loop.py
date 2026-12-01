"""A firewall session's allow-as-loop, both directions: one line added or undone in the service's
BGP family, the session itself untouched. V300 displays `allow-as-loop 1` bare."""

from pathlib import Path

import pytest

from tests.rulebook.patch import patch, use_our_rulebook

AFTER = (Path(__file__).parents[1] / "golden" / "example-fw-filters" / "leaf1.cfg").read_text()
LINE = "    peer FD00:255::2 allow-as-loop\n"
BEFORE = AFTER.replace(LINE, "")


@pytest.fixture(autouse=True)
def our_rulebook(monkeypatch):
    use_our_rulebook(monkeypatch)


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_allow_as_loop_on_adds_one_line_in_the_family():
    assert LINE in AFTER
    on = lines(patch(BEFORE, AFTER))
    assert on.index("ipv6-family vpn-instance FW") < on.index("peer FD00:255::2 allow-as-loop")
    assert [line for line in on if line.startswith(("peer", "undo"))] == ["peer FD00:255::2 allow-as-loop"]


def test_allow_as_loop_off_undoes_only_that_line():
    off = lines(patch(AFTER, BEFORE))
    assert [line for line in off if line.startswith(("peer", "undo"))] == ["undo peer FD00:255::2 allow-as-loop"]
