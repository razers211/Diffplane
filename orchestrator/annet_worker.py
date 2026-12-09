"""One Annet worker process (orchestrator/annet.py keeps a pool of them).

It loads Annet, the generators and the rulebook once, then runs one command at a time for the
orchestrator: Annet's own command functions (`annet.cli`), called in this process with options
parsed by Annet's own parser. Their results are not printed: an output driver hands each one back
as it is, (label, text, failed), so nothing is parsed from text. Errors Annet logs are sent back
with them, since Annet reports some failures only in its log ("No devices found").

Protocol, one JSON object per line: the request on stdin
    {"argv": [...annet arguments...], "env": {...}, "approved": {"device", "patch", "masks"} or absent}
and the reply on the original stdout
    {"code": int, "items": [[label, text, failed], ...], "errors": ["LEVEL message", ...],
     "covered": [switches a patch covered], "passed": [switches a deploy's gate let through]}
Everything else Annet prints goes to stderr. `env` replaces the environment for that run, so a
setting changed in the platform (a login, a community) applies to the next run.

`covered`: for a switch without changes Annet gives no result, and for a name it does not find
none either ("No devices found" is logged only when none is found); a patch for several switches
(AnnetRunner.patch_many) needs the list to tell the two apart.

`approved`: a deploy sends only that patch. The patch the run computed from the running config,
masked as the API masks it, must be it; Annet asks `Deployer.ask_deploy` right before it connects
to deploy (also with --no-ask-deploy), and "n" makes it return first, so nothing is sent.
"""

import io
import json
import logging
import os
import sys


class _Collected(logging.Handler):
    """Log records at ERROR or above during one run."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {record.getMessage()}")


def _driver(items: list):
    from annet.annlib.output import OutputWriter
    from annet.output import OutputDriverBasic

    class Collecting(OutputDriverBasic):
        """Results handed back instead of written (labels as Annet's own output gives them)."""

        def write_output(self, arg_out, results, query_result_count=1):
            for label, output, failed in results:
                text = io.StringIO()
                (output if isinstance(output, OutputWriter) else OutputWriter(output)).write(text)
                items.append([os.path.normpath(label), text.getvalue(), bool(failed)])

    return Collecting


def _hooks(run: dict) -> None:
    """Installed once; each reads the current run's state from `run`."""
    from annet import api
    from annet.adapters.netbox.v42.storage import NetboxV42Adapter

    from orchestrator.redact import redact

    patch, diff_and_patch, ask_deploy = api.patch, api._diff_and_patch, api.Deployer.ask_deploy

    def naming(args, loader):
        success, fail = patch(args, loader)
        for key in [*success, *fail]:
            key = key[0] if isinstance(key, tuple) else key   # as Annet's own format_fails reads a failure
            run["covered"].append(str(loader.device_fqdns.get(key, key)))
        return success, fail

    def computing(device, *args, **kwargs):
        diff, tree = diff_and_patch(device, *args, **kwargs)
        if run["approved"] is not None:
            text = api._format_patch_blocks(tree, device.hw, "  ")   # as `annet patch` gives it
            text = redact(text.strip("\n") + "\n" if text.strip() else "")
            for secret in run["approved"]["masks"]:
                text = text.replace(secret, "******")
            run["computed"][device.fqdn] = text
        return diff, tree

    def gate(self) -> str:
        approved = run["approved"]
        if approved is None:
            return ask_deploy(self)
        name = approved["device"]
        if [d.fqdn for d in self.deploy_cmds] == [name] and run["computed"].get(name) == approved["patch"]:
            run["passed"].append(name)
            return "y"
        run["refused"] = True
        return "n"   # adeploy returns before it connects to deploy, with exit code 4

    # Annet asks NetBox for 100 interfaces at a time, one page after another (an M-LAG pair with its
    # spines: three requests, over a second). 1000 is NetBox's largest page; Annet still follows `next`.
    def interfaces(self, device_ids):
        return self.convert_interfaces(self.netbox.dcim_all_interfaces(device_id=device_ids, page_size=1000).results)

    api.patch = naming   # annet.cli calls these at run time
    api._diff_and_patch = computing   # CliDeployerJob.parse_result looks it up at run time
    api.Deployer.ask_deploy = gate
    NetboxV42Adapter.list_interfaces_by_devices = interfaces


def main() -> int:
    reply = os.fdopen(os.dup(1), "w")   # the protocol; Annet's prints go to stderr
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    import annet
    from annet import argparse, cli, diff, generators, hardware, output, rulebook

    items: list = []
    parser = argparse.ArgParser()
    cli.fill_base_args(parser, annet.__name__, "configs/logging.yaml")
    rulebook.rulebook_provider_connector.set(rulebook.DefaultRulebookProvider)
    hardware.hardware_connector.set(hardware.AnnetHardwareProvider)
    diff.file_differ_connector.set(diff.UnifiedFileDiffer)
    output.output_driver_connector.set(_driver(items))
    parser.add_commands([*parser.find_subcommands(cli.list_subcommands()), *parser.find_entry_point_commands()])
    started = False
    collected = _Collected()
    run: dict = {}
    _hooks(run)

    for line in sys.stdin:
        request = json.loads(line)
        os.environ.clear()
        os.environ.update(request["env"])
        items.clear()
        collected.lines.clear()
        run.update(covered=[], passed=[], computed={}, refused=False, approved=request.get("approved"))
        code = 0
        try:
            ns = parser.parse_args(request["argv"])
            if not started:   # logging and colours, as `annet` does before its first command
                annet.init(ns)
                logging.getLogger().addHandler(collected)
                started = True
            values = [getattr(ns, arg.dest) if isinstance(arg, argparse.Arg) else arg.construct_from(ns)
                      for arg in parser.func_opts(ns.func)]
            code = ns.func(*values) or 0
        except (generators.GeneratorError, annet.ExecError) as exc:   # as `annet` reports them
            collected.lines.append(f"ERROR {exc}")
            code = 1
        except SystemExit as exc:   # argparse refusing the arguments
            collected.lines.append(f"ERROR invalid annet arguments (exit {exc.code})")
            code = 2
        except BaseException as exc:   # noqa: BLE001  the worker survives; the run fails with the reason
            collected.lines.append(f"ERROR {getattr(exc, 'formatted_output', None) or repr(exc)}")
            code = 1
        if run["refused"] and code == 4:   # nothing was sent: an answer (`passed` empty), not a failure
            code = 0
        reply.write(json.dumps({"code": code, "items": items, "errors": collected.lines,
                                "covered": run["covered"], "passed": run["passed"]}) + "\n")
        reply.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
