"""Run Annet as a subprocess.

A subprocess keeps Annet's process-wide state (connectors, generator imports) out of
the API process and lets long runs be cancelled. It runs in the repository root (the
container's /app, or ANNET_WORKDIR) so the `generators` package named in the Annet
context is importable.
"""

import asyncio
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from orchestrator.timing import measure

# gnetcli writes one transcript per deploy here (every command and the device's reply);
# deploy/annet/context.yml sets the same path as the deployer's logs_dir.
DEPLOY_LOGS = Path("/tmp/annet-deploy-logs")
TRANSCRIPT_TAIL = 30

DEVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# Commands that reach a switch through gnetcli. Each Annet process starts its own gnetcli_server, by
# default on the fixed 127.0.0.1:50051, so two at once failed ("bind: address already in use").
# deploy/annet/context.yml gives each server a free port of its own instead (port 0),
# so runs may overlap; PARALLEL bounds how many at once.
CONNECTING = ("diff", "patch", "deploy", "show")
PARALLEL = 8   # Annet processes connecting to switches at once (each about 90 MB at its peak)


class AnnetError(Exception):
    pass


class AnnetRunner:
    def __init__(
        self, command: list[str] | None = None, cwd: Path | None = None, timeout: float = 120.0,
        deploy_timeout: float = 600.0, logs_dir: Path | None = None,
        before_connect: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.command = command or [sys.executable, "-m", "annet"]
        self.cwd = cwd or Path(os.environ.get("ANNET_WORKDIR", ".")).resolve()
        self.timeout = timeout
        self.deploy_timeout = deploy_timeout
        self.logs_dir = logs_dir or DEPLOY_LOGS
        # Runs before every command that connects to the device (diff, patch, deploy): the
        # orchestrator checks its SSH host key is pinned (orchestrator/hostkeys.py).
        self.before_connect = before_connect
        self._gnetcli = asyncio.Semaphore(PARALLEL)   # switch-connecting runs at once (CONNECTING)

    async def _connecting(self, device: str) -> None:
        self._check(device)
        if self.before_connect is not None:
            await self.before_connect(device)

    async def gen(self, device: str) -> str:
        """Return the generated config for one device, as `annet gen` prints it."""
        self._check(device)
        output = await self._labelled("gen", device, ".cfg")
        return output.rstrip("\n") + "\n" if output.strip() else ""

    async def diff(self, device: str) -> str:
        """`annet diff` for one device: fetches the running config, compares with generated.
        Empty when the device matches NetBox."""
        await self._connecting(device)
        output = await self._labelled("diff", device, ".cfg", "--no-progress")
        return output.strip("\n") + "\n" if output.strip() else ""

    async def current(self, device: str) -> str:
        """`annet show current`: the device's running config, fetched over SSH (pinned host key).
        It holds secrets: callers parse it in memory and never store or return it (import)."""
        await self._connecting(device)
        stdout, stderr = await self._run("show", "current", device)
        _raise_on_annet_errors("show current", device, stderr)
        sections = parse_sections(stdout)
        for label, body in sections:
            if label != f"{device}.cfg":
                raise AnnetError(f"annet show current failed for {label}")   # body may hold secrets: not shown
        return "".join(body for _, body in sections)

    async def patch(self, device: str, generators: list[str] | None = None) -> str:
        """`annet patch`: the commands a deploy would send. Empty when nothing to do."""
        await self._connecting(device)
        output = await self._labelled("patch", device, ".patch", "--no-progress", *_gens(generators))
        return output.strip("\n") + "\n" if output.strip() else ""

    async def deploy(self, device: str, generators: list[str] | None = None, excluded: str | None = None) -> str:
        """`annet deploy` without its interactive confirmation: the approval happened in the GUI."""
        await self._connecting(device)
        started = time.time()
        try:
            stdout, stderr = await self._run(
                "deploy", "--no-ask-deploy", "--no-progress", "--no-label", "--no-color", *_gens(generators),
                *(["-G", excluded] if excluded else []), device, timeout=self.deploy_timeout,
            )
            _raise_on_annet_errors("deploy", device, stderr)
        except AnnetError as exc:
            # The device's error alone does not say which command it rejected.
            if transcript := deploy_transcript(self.logs_dir, device, started):
                raise AnnetError(f"{exc}\n\nlast lines of the deploy transcript:\n{transcript}") from exc
            raise
        return stdout

    async def commands(self, device: str, ip: str, steps: list) -> list[str]:
        """Send switch commands outside a config patch (orchestrator/switch_cli.py) through a gnetcli
        server of their own, so under the same bound and host-key check as Annet's runs."""
        from orchestrator import switch_cli

        await self._connecting(device)
        async with self._gnetcli:
            with measure("switch-cli"):
                return await switch_cli.run(device, ip, steps)

    async def trial(self, device: str, ip: str, patch: str, check, hide: tuple[str, ...]) -> None:
        """The patch under `commit trial`: reverts by itself unless `check` finds both logins work.
        The whole session holds a connection slot, so its `check` connects with switch_cli directly."""
        from orchestrator import switch_cli

        await self._connecting(device)
        async with self._gnetcli:
            with measure("switch-cli"):
                await switch_cli.run(device, ip, switch_cli.trial_steps(patch, check, hide), abort=switch_cli.ABORT_TRIAL)

    def _check(self, device: str) -> None:
        if not DEVICE_NAME.fullmatch(device):
            raise AnnetError(f"invalid device name: {device!r}")

    async def _labelled(self, command: str, device: str, suffix: str, *options: str) -> str:
        """Run a command that prints labelled sections and return the device's section.

        Annet exits 0 even when a device fails: the failure is printed as a section
        labelled with the bare device name, and "No devices found" only goes to the log.
        Both must be errors here; read as empty output they would mean "no changes".
        """
        stdout, stderr = await self._run(command, "--no-color", *options, device)
        _raise_on_annet_errors(command, device, stderr)
        sections = parse_sections(stdout)
        for label, body in sections:
            if label != f"{device}{suffix}":
                raise AnnetError(f"annet {command} failed for {label}:\n{body.strip()[-2000:]}")
        return "".join(body for _, body in sections)

    async def _run(self, *args: str, timeout: float | None = None) -> tuple[str, str]:
        if args[0] in CONNECTING:
            async with self._gnetcli:
                return await self._spawn(*args, timeout=timeout)
        return await self._spawn(*args, timeout=timeout)

    async def _spawn(self, *args: str, timeout: float | None = None) -> tuple[str, str]:
        # Exact host filter: "leaf1" must not also match "leaf10".
        env = {**os.environ, "NETBOX_EXACT_HOST_FILTER": "true"}
        process = await asyncio.create_subprocess_exec(
            *self.command, *args,
            cwd=self.cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            with measure(f"annet-{args[0]}"):
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout or self.timeout)
        except asyncio.TimeoutError:
            # Kill it: a stuck annet/gnetcli process blocked later runs.
            process.kill()
            await process.wait()
            raise AnnetError(f"annet {args[0]} timed out after {timeout or self.timeout:.0f}s")
        if process.returncode != 0:
            raise AnnetError(f"annet {args[0]} failed: {stderr.decode(errors='replace').strip()[-2000:]}")
        return stdout.decode(), stderr.decode(errors="replace")


def deploy_transcript(logs_dir: Path, device: str, since: float) -> str:
    """The end of gnetcli's transcript of this device's latest deploy (files are
    <logs_dir>/<date>/<device>_<unix time>). Empty if there is none. Contains
    secrets: callers redact it before showing it."""
    found = [p for p in logs_dir.glob(f"*/{device}_*") if p.stat().st_mtime >= since - 1]
    if not found:
        return ""
    latest = max(found, key=lambda p: p.stat().st_mtime)
    lines = latest.read_text(errors="replace").splitlines()
    return "\n".join(lines[-TRANSCRIPT_TAIL:])


LABEL = re.compile(r"^# -{20} (.+) -{20}$")


def parse_sections(stdout: str) -> list[tuple[str, str]]:
    """Split Annet's labelled output into (label, body). Text outside any section is an error."""
    sections: list[tuple[str, list[str]]] = []
    for line in stdout.splitlines(keepends=True):
        match = LABEL.match(line.rstrip("\n"))
        if match:
            sections.append((match.group(1), []))
        elif sections:
            sections[-1][1].append(line)
        elif line.strip():
            raise AnnetError(f"unexpected annet output: {stdout.strip()[-2000:]}")
    return [(label, "".join(body)) for label, body in sections]


def _raise_on_annet_errors(command: str, device: str, stderr: str) -> None:
    if "No devices found" in stderr:
        raise AnnetError(f"annet {command}: {device} was not found in NetBox")
    errors = [line for line in stderr.splitlines() if " ERROR " in line]
    if errors:
        raise AnnetError(f"annet {command} reported errors for {device}:\n" + "\n".join(errors[-20:]))


GENERATOR_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _gens(generators: list[str] | None) -> list[str]:
    if not generators:
        return []
    bad = [g for g in generators if not GENERATOR_NAME.fullmatch(g)]
    if bad:
        raise AnnetError(f"invalid generator names: {bad}")
    return ["-g", ",".join(generators)]
