"""What the observe commands say about serve, gate and core [opensrm-dhd5]."""
from __future__ import annotations

import json

import pytest
import structlog

from nthlayer_workers.cli import SERVE_MODULES
from nthlayer_workers.observe import cli

SERVICE = ("--service", "svc")
PROMETHEUS = ("--prometheus-url", "http://127.0.0.1:9")
COMMANDS = {
    "collect": ("--specs-dir", "specs", *PROMETHEUS),
    "drift": (*SERVICE, *PROMETHEUS),
    "verify": ("--specs-dir", "specs", *PROMETHEUS),
    "discover": PROMETHEUS,
    "dependencies": SERVICE,
    "blast-radius": SERVICE,
    "portfolio": (),
    "scorecard": (),
    "check-deploy": SERVICE,
    "explain": (),
    "verify-records": ("--decision-store", "records.db"),
}
assert len(COMMANDS) == 11
REPLACED = {
    "collect": "observe.collect", "drift": "observe.drift",
    "dependencies": "observe.topology", "blast-radius": "observe.topology",
    "portfolio": "observe.collect", "check-deploy": "nthlayer-workers gate",
}
READS_THE_STORE = {"portfolio", "scorecard", "check-deploy", "explain"}


@pytest.mark.parametrize("command", COMMANDS)
def test_each_command_says_what_replaced_it_and_what_it_reads(command, monkeypatch, capsys):
    ran = []
    handler = "_cmd_" + command.replace("-", "_")
    monkeypatch.setattr(cli, handler, lambda args: ran.append(args.command) or 7)
    assert cli.main([command, *COMMANDS[command]]) == 7
    assert ran == [command]
    out, err = capsys.readouterr()
    assert out == ""
    notes = err.splitlines()
    expected = []
    if command in REPLACED:
        assert REPLACED[command] in notes[0]
        expected.append(f"note: {command} is replaced by {cli.REPLACED_BY[command]}")
    if command in READS_THE_STORE:
        expected.append("note: reading assessments.db, a file serve does not write")
    assert notes == expected


def test_the_modules_named_are_ones_serve_runs():
    named = {new for new in REPLACED.values() if new.startswith("observe.")}
    assert named <= SERVE_MODULES.keys()


def test_usage_shows_a_command_that_exists(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    assert out.startswith("usage: python -m nthlayer_workers.observe ")
    text = "".join(out.split())  # argparse wraps, inside words with a hyphen too
    assert all(f"{command}by{new}".replace(" ", "") in text
               for command, new in cli.REPLACED_BY.items())


def test_json_output_holds_no_log_lines(capsys, monkeypatch):
    """structlog prints to stdout unless told otherwise."""
    from nthlayer_workers.observe.discovery import client

    structlog.reset_defaults()  # as in a new process

    def discover(_args) -> int:
        client.logger.warning("a_log_line")
        print(json.dumps({"metrics": []}))
        return 0

    monkeypatch.setattr(cli, "_cmd_discover", discover)
    cli.main(["discover", *PROMETHEUS, "--format", "json"])
    out, err = capsys.readouterr()
    assert json.loads(out) == {"metrics": []}
    assert "a_log_line" in err
