import asyncio
import sys

import pytest
from fastapi.testclient import TestClient

from orchestrator.annet import PARALLEL, AnnetError, AnnetRunner
from orchestrator.app import app, get_annet, get_netbox
from orchestrator.netbox import NetBoxError
from tests.seed.fake_netbox import FakeNetBox


class FakeAnnet:
    def __init__(self, result: str | Exception = "sysname leaf1\n"):
        self.result = result
        self.calls: list[str] = []

    async def gen(self, device: str) -> str:
        self.calls.append(device)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def netbox() -> FakeNetBox:
    nb = FakeNetBox()
    asyncio.run(nb.create("dcim/devices", {"name": "leaf1", "site": 1}))
    return nb


def client(netbox, annet) -> TestClient:
    app.dependency_overrides[get_netbox] = lambda: netbox
    app.dependency_overrides[get_annet] = lambda: annet
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_overrides():
    yield
    app.dependency_overrides.clear()


def test_returns_generated_config(netbox):
    annet = FakeAnnet()

    response = client(netbox, annet).get("/devices/leaf1/config")

    assert response.status_code == 200
    assert response.json() == {"device": "leaf1", "config": "sysname leaf1\n"}
    assert annet.calls == ["leaf1"]


def test_unknown_device_is_404_without_running_annet(netbox):
    annet = FakeAnnet()

    response = client(netbox, annet).get("/devices/leaf9/config")

    assert response.status_code == 404
    assert annet.calls == []


def test_annet_failure_is_500(netbox):
    response = client(netbox, FakeAnnet(AnnetError("annet gen failed: boom"))).get("/devices/leaf1/config")

    assert response.status_code == 500
    assert "boom" in response.json()["detail"]


def test_netbox_down_is_503(netbox):
    class Down(FakeNetBox):
        async def find(self, endpoint, **filters):
            raise NetBoxError("cannot reach NetBox")

    response = client(Down(), FakeAnnet()).get("/devices/leaf1/config")

    assert response.status_code == 503


# -- AnnetRunner against a fake `annet` executable ------------------------------

FAKE_ANNET = """
import os, sys
args = sys.argv[1:]
device, command = args[-1], args[0]
suffix = ".patch" if command == "patch" else ".cfg"
def label(text):
    print("# " + "-" * 20 + " " + text + " " + "-" * 20)
if device == "broken":
    print("Traceback: generator exploded", file=sys.stderr)
    sys.exit(1)
if device == "slow":
    import time; time.sleep(5)
if device == "missing":
    print("[10:27:42]   ERROR MainProcess - gen.py:829 - No devices found for NetboxQuery", file=sys.stderr)
    sys.exit(0)
if device == "genfail":   # annet exits 0 and prints the failure as a section labelled with the device
    label("genfail")
    print("Traceback (most recent call last):")
    print("generators.fabric.UnknownSegment: VNI 999 is not a known segment")
    sys.exit(0)
if device == "rejected":   # gnetcli writes a transcript, annet logs only the device's error
    import pathlib, time
    out = pathlib.Path(os.environ["FAKE_LOGS"]) / "2026-10-06-23-00" / f"rejected_{time.time():.0f}"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("t: cmd: ip vpn-instance FW\\nt: cmd: ip route-static vpn-instance FW 10.100.0.0 255.255.255.0 "
                   "vpn-instance web-500\\nt: Error: The configure is invalid, because the vrf-session not exist.\\n")
    print("[22:00:42]   ERROR MainProcess - rejected - Error: The configure is invalid", file=sys.stderr)
    sys.exit(0)
if device == "logged":
    print("[10:27:42]   ERROR MainProcess - something went wrong", file=sys.stderr)
if device == "quiet":
    sys.exit(0)
if device == "garbage":
    print("not a label")
    sys.exit(0)
if "--no-label" not in args:
    label(device + suffix)
print("args=" + " ".join(args))
print("exact=" + os.environ.get("NETBOX_EXACT_HOST_FILTER", ""))
"""


def runner(tmp_path, timeout=10.0) -> AnnetRunner:
    script = tmp_path / "fake_annet.py"
    script.write_text(FAKE_ANNET)
    return AnnetRunner(command=[sys.executable, str(script)], cwd=tmp_path, timeout=timeout)


def test_runner_calls_gen_for_one_device_with_exact_filter(tmp_path):
    output = asyncio.run(runner(tmp_path).gen("leaf1"))

    assert output == "args=gen --no-color leaf1\nexact=true\n"


def test_runner_reports_stderr_on_failure(tmp_path):
    with pytest.raises(AnnetError, match="generator exploded"):
        asyncio.run(runner(tmp_path).gen("broken"))


def test_runner_times_out(tmp_path):
    with pytest.raises(AnnetError, match="timed out"):
        asyncio.run(runner(tmp_path, timeout=0.5).gen("slow"))


@pytest.mark.parametrize("name", ["-h", "--dest=/tmp", "leaf1 leaf2", "", "../x", "a;b"])
def test_runner_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(AnnetError, match="invalid device name"):
        asyncio.run(runner(tmp_path).gen(name))


def test_secrets_are_masked_in_returned_config(netbox, monkeypatch):
    monkeypatch.setenv("SNMP_COMMUNITY", "ANNET-TEST")
    annet = FakeAnnet("snmp-agent community read ANNET-TEST alias ro-0a1b2c3d\nsysname leaf1\n")

    body = client(netbox, annet).get("/devices/leaf1/config").json()

    assert "ANNET-TEST" not in body["config"]
    assert "snmp-agent community read ****** alias ro-0a1b2c3d" in body["config"]


def test_runner_diff_arguments_and_empty_result(tmp_path):
    output = asyncio.run(runner(tmp_path).diff("leaf1"))

    assert output.splitlines()[0] == "args=diff --no-color --no-progress leaf1"


def test_runner_empty_output_means_no_changes(tmp_path):
    assert asyncio.run(runner(tmp_path).diff("quiet")) == ""
    assert asyncio.run(runner(tmp_path).patch("quiet")) == ""


@pytest.mark.parametrize("device, message", [
    ("genfail", "failed for genfail"),       # exit 0, failure printed as its own section
    ("missing", "not found in NetBox"),      # exit 0, only an ERROR log line
    ("logged", "reported errors"),
    ("garbage", "unexpected annet output"),
])
def test_runner_never_reads_a_failure_as_no_changes(tmp_path, device, message):
    for call in ("gen", "diff", "patch"):
        with pytest.raises(AnnetError, match=message):
            asyncio.run(getattr(runner(tmp_path), call)(device))


def test_runner_patch_and_deploy_arguments(tmp_path):
    r = runner(tmp_path)

    assert asyncio.run(r.patch("leaf1", ["Snmp", "Ntp"])).splitlines()[0] == (
        "args=patch --no-color --no-progress -g Snmp,Ntp leaf1"
    )
    assert asyncio.run(r.deploy("leaf1")).splitlines()[0] == (
        "args=deploy --no-ask-deploy --no-progress --no-label --no-color leaf1"
    )


def test_runner_rejects_bad_generator_names(tmp_path):
    with pytest.raises(AnnetError, match="invalid generator"):
        asyncio.run(runner(tmp_path).patch("leaf1", ["Snmp; rm"]))


def test_failed_deploy_shows_the_end_of_the_transcript(tmp_path, monkeypatch):
    logs = tmp_path / "deploy-logs"
    monkeypatch.setenv("FAKE_LOGS", str(logs))
    run = runner(tmp_path)
    run.logs_dir = logs

    with pytest.raises(AnnetError) as excinfo:
        asyncio.run(run.deploy("rejected"))

    message = str(excinfo.value)
    assert "cmd: ip route-static vpn-instance FW 10.100.0.0 255.255.255.0 vpn-instance web-500" in message
    assert message.index("Error: The configure is invalid") < message.index("last lines of the deploy transcript")


def test_failed_deploy_without_transcript_keeps_the_error(tmp_path):
    run = runner(tmp_path)
    run.logs_dir = tmp_path / "none"

    with pytest.raises(AnnetError, match="something went wrong") as excinfo:
        asyncio.run(run.deploy("logged"))
    assert "transcript" not in str(excinfo.value)



def test_switch_commands_overlap_up_to_the_bound_each_on_its_own_gnetcli_port(tmp_path):
    """gnetcli_server's fixed port broke a second run at once: each run now asks for a
    free port (deploy/annet/context.yml, tests/generators/test_context.py), and at most PARALLEL
    connect at the same time."""
    script = tmp_path / "slow_annet.py"
    script.write_text(
        "import sys, time\n"
        "start = time.time(); time.sleep(0.4)\n"
        "print(f'# -------------------- {sys.argv[-1]}.diff --------------------')\n"
        "print(f'{start} {time.time()}')\n")
    annet = AnnetRunner(command=[sys.executable, str(script)], cwd=tmp_path)
    devices = [f"leaf{i}" for i in range(PARALLEL + 1)]

    async def every():
        return await asyncio.gather(*(annet._labelled("diff", d, ".diff") for d in devices))

    runs = [tuple(map(float, out.split())) for out in asyncio.run(every())]
    most = max(sum(s <= t < e for s, e in runs) for t, _ in runs)
    assert most == PARALLEL                                  # side by side, never more than the bound
