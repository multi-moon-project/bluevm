# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/hostcli.py: the parser and argument validation,
the exit codes, confirmation, the text and JSON output, logging and the
check command (sections 3 and 4.4 of docs/rancangan/FASE4-BLUEVM-HOST.md).
"""

import argparse
import builtins
import errno
import hashlib
import io
import json
import logging
import os
import select
import subprocess
import sys
import threading
import time
import types

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst import cli, log
from virtinst.bluevm import hostcheck, hostcli, hostclient, hostrun
from virtinst.connection import VirtinstConnection

EXPECTED_EXIT_CODES = {
    "EXIT_OK": 0,
    "EXIT_ERROR": 1,
    "EXIT_USAGE": 2,
    "EXIT_NOT_CONFIRMED": 3,
    "EXIT_CHECK_WARNINGS": 4,
    "EXIT_CHECK_ERRORS": 5,
    "EXIT_FAILED_RESTORED": 6,
    "EXIT_RESTORE_INCOMPLETE": 7,
    "EXIT_REFUSED": 8,
    "EXIT_NEEDS_ROOT": 9,
    "EXIT_PLAN_CHANGED": 10,
    "EXIT_BUSY": 11,
}
BASE_KEYS = {"format", "tool", "version", "command", "privileged", "dry_run"}
CHECK_KEYS = BASE_KEYS | {"results", "summary", "complete_view", "exit"}
CHANGE_KEYS = BASE_KEYS | {"plan", "result", "exit"}
RESULT_KEYS = {"id", "status", "title", "detail", "advice", "action", "note"}

DEMO = "demo-change"
DEMO_TARGET = "/etc/bluevm-demo.conf"
DEMO_TXID = "20261221T101500Z-demo-change-0001"
OTHER_DIGEST = "sha256:" + "0" * 64
# What the check of root on the configured host says while it works
READING = "Reading the boot images; this can take a minute.\n"
UNCHANGED = "Interrupted; nothing was changed."


###########
# Helpers #
###########


def _env(tmp_path, prepare=None, **kwargs):
    """make_env() over the configured reference_host(), connected to bluevm-ref.xml"""
    kwargs.setdefault("connect", fakes.reference_connect())
    env = fakes.make_env(tmp_path, **kwargs)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.reference_host(fresh=False)
    if prepare is not None:
        prepare(builder)
    return env


def _nested_off(builder):
    builder.write("/sys/module/kvm_amd/parameters/nested", "0\n")


def _no_kvm(builder):
    builder.remove("/dev/kvm")


def _one_json(out):
    objects = fakes.json_objects(out)
    assert len(objects) == 1, out
    return objects[0]


def _split_lines(text):
    """``text`` split at "\\n" only, without an empty last piece"""
    pieces = text.split("\n") if text else []
    return pieces[:-1] if pieces and not pieces[-1] else pieces


def _expected_check_text(obj):
    """The text of section 3.6, built from a check's JSON object"""
    lines = ["blueVM host check", ""]
    for result in obj["results"]:
        title = hostrun.printable(result["title"])
        lines.append("[%s] %s" % (hostcheck.status_text(result["status"]), title))
        texts = [result["detail"] or ""]
        if result["advice"]:
            texts.append("How to fix: " + result["advice"])
        lines += [
            "     " + hostrun.printable(line) for text in texts for line in _split_lines(text)
        ]
    lines.append(obj["summary"]["text"])
    return "\n".join(lines) + "\n"


def _refusing_connect(calls):
    """An env.connect that records its use and fails the test"""

    def connect():
        calls.append("connect")
        raise AssertionError("env.connect() must not be called")

    return connect


def _logging_state():
    root = logging.getLogger()
    return (
        log.handlers[:],
        log.level,
        root.handlers[:],
        root.level,
        sys.excepthook,
        cli.get_global_state(),
    )


##########################
# Test check providers   #
##########################

_PROVIDER_CALLS = []


def check_demo_info(env, conn):
    _PROVIDER_CALLS.append((env, conn))
    return [
        hostcheck.CheckResult(
            "demo-info",
            hostcheck.STATUS_INFO,
            _("Demo provider \x1b[31m"),
            _("A detail line\nand a second one"),
            None,
            "setup-demo",
        )
    ]


def check_demo_broken(_env, _conn):
    raise RuntimeError("provider \x1b broke")


def check_demo_interrupted(_env, _conn):
    raise KeyboardInterrupt


def check_demo_crash(_env, _conn):
    raise fakes.SimulatedCrash("check provider")


# Every character that str.splitlines() splits at, besides "\n" (section
# 3.6, SEC-24): none may start a line of its own
_ESCAPE_DETAIL = (
    "A detail \x1b[2J\nand a second line \u202e\n"
    "split \x0b\x0c\x1c\x1d\x1e\x85\r here\u2028[OK] forged\u2029end"
)
_ESCAPE_ADVICE = "Do it \x1b[31m\u2028[OK] also forged"


def check_demo_escapes(_env, _conn):
    return [
        hostcheck.CheckResult(
            "demo-escapes", hostcheck.STATUS_WARNING, "Escapes", _ESCAPE_DETAIL, _ESCAPE_ADVICE
        )
    ]


#################################
# A test-only changing command  #
#################################

_SCENARIO = {}


class _Change:
    """A change shaped like txn.Change (section 5.3)"""

    __slots__ = ("change_id", "kind", "action", "target", "params", "summary", "diff", "details")

    def __init__(self, target, content):
        self.change_id = "file:" + target
        self.kind = "file"
        self.action = "create"
        self.target = target
        self.params = {
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "mode": 0o644,
            "owner": "root:root",
        }
        self.summary = _("Create %(path)s (0644 root:root)") % {"path": target}
        self.diff = "".join("+" + line + "\n" for line in content.splitlines())
        self.details = [_("A root-only detail")]


class _Refusal:
    __slots__ = ("code", "message", "advice")

    def __init__(self, code, message, advice=None):
        self.code = code
        self.message = message
        self.advice = advice


class _Plan:
    """A plan shaped like txn.Plan, with the digest of section 5.3"""

    def __init__(self, changes=(), refusals=(), notes=(), warnings=(), satisfied=False):
        self.operation = DEMO
        self.changes = list(changes)
        self.refusals = list(refusals)
        self.notes = list(notes)
        self.warnings = list(warnings)
        self.satisfied = satisfied
        self.reboot_required = False
        self.complete_view = True
        self.backup_bytes = 0

    def digest(self):
        payload = {
            "format": 1,
            "operation": self.operation,
            "changes": [[c.change_id, c.kind, c.action, c.target, c.params] for c in self.changes],
        }
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return "sha256:" + hashlib.sha256(data.encode("ascii")).hexdigest()


class _Result:
    def __init__(self, exit_code=0, state="applied", messages=(), manual_steps=()):
        self.exit_code = exit_code
        self.state = state
        self.txid = DEMO_TXID
        self.messages = list(messages)
        self.manual_steps = list(manual_steps)


def _demo_arguments(parser):
    parser.add_argument("--gpu", type=hostcli.bdf_arg)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--profile", choices=("default", "balanced"))
    group.add_argument("--gib", type=hostcli.gib_arg)
    parser.add_argument("txid", nargs="?", type=hostcli.txid_arg)


def _demo_inspect(env, args):
    _SCENARIO["inspected"].append(args)
    if _SCENARIO.get("inspect_error") is not None:
        raise _SCENARIO["inspect_error"]
    return {"present": env.hostfs.exists(DEMO_TARGET)}


def _demo_plan(snapshot, _args):
    if _SCENARIO["refusal"]:
        refusal = _Refusal(
            "demo-refused", _("The demo cannot run here \x1b[2J."), _("Do something else.")
        )
        return _Plan(refusals=[refusal], notes=[_("Restart required \x1b[2J.")])
    changes = [] if snapshot["present"] else [_Change(DEMO_TARGET, _SCENARIO["content"])]
    return _Plan(
        changes,
        notes=[_("After the change: nothing else.")],
        warnings=[_("A demo warning.")],
        satisfied=_SCENARIO["satisfied"],
    )


def _demo_apply(env, op, argv, plan, replan):
    _SCENARIO["applied"].append((op.name, list(argv), plan.digest(), replan().digest()))
    fakes.SysfsBuilder(env.root).write(DEMO_TARGET, _SCENARIO["content"])
    return _Result(
        messages=[_("Applied the demo.")],
        manual_steps=[_("Restart the demo.")],
    )


def _demo_operation():
    return hostcli.Operation(
        DEMO,
        "A changing test operation",
        inspect=_demo_inspect,
        plan=_demo_plan,
        add_arguments=_demo_arguments,
        examples=((), ("--dry-run",)),
        apply=_demo_apply,
    )


@pytest.fixture(name="demo")
def demo_fixture(monkeypatch):
    """Register "demo-change"; the test changes its behaviour in the dict"""
    monkeypatch.setitem(hostcli.SUBCOMMANDS, DEMO, (__name__, "_demo_operation"))
    _SCENARIO.clear()
    _SCENARIO.update(content="option=1\n", refusal=False, satisfied=False, inspected=[], applied=[])
    yield _SCENARIO
    _SCENARIO.clear()


def _local(env, hostpath):
    return os.path.join(env.root, hostpath.lstrip("/"))


################################
# Exit codes, parser, help     #
################################


def test_bluevm_hostcli_exit_codes():
    codes = {name: getattr(hostcli, name) for name in dir(hostcli) if name.startswith("EXIT_")}
    assert codes == EXPECTED_EXIT_CODES
    # pkexec uses 126 and 127 (section 3.5)
    assert not {126, 127} & set(codes.values())
    assert hostcli.JSON_FORMAT == 1


def test_bluevm_hostcli_registries():
    # S1 provides "check" and no setup-check provider; later slices add theirs
    assert hostcli.SUBCOMMANDS["check"] == ("virtinst.bluevm.hostcli", "check_operation")
    for name in hostcli.SUBCOMMANDS:
        op = hostcli.load_operation(name)
        assert op.name == name
        assert op.examples
    assert isinstance(hostcli.CHECK_PROVIDERS, list)


def test_bluevm_hostcli_operation():
    def run(_env, _args, _out):
        return 0

    for kwargs in ({}, {"run": run, "inspect": run, "plan": run}, {"plan": run}, {"inspect": run}):
        with pytest.raises(ValueError, match="run\\(\\), or inspect\\(\\) and plan\\(\\)"):
            hostcli.Operation("x", "help", **kwargs)
    op = hostcli.Operation("x", "help", run=run)
    assert not op.changing
    assert not op.json_output
    assert op.examples == [[]]
    op = hostcli.Operation("x", "help", inspect=run, plan=run, examples=[("--dry-run",)])
    assert op.changing
    assert op.json_output
    assert op.examples == [["--dry-run"]]


def test_bluevm_hostcli_help_before_hostenv(monkeypatch, capsys, demo):
    # --help, --version and usage errors return before any HostEnv exists
    def no_hostenv(**_fields):
        raise AssertionError("a HostEnv was built")

    monkeypatch.setattr(hostrun, "HostEnv", no_hostenv)
    assert hostcli.main(["--help"]) == hostcli.EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("usage: bluevm-host")
    for name in hostcli.SUBCOMMANDS:
        assert name in out
    assert DEMO in out
    assert hostcli.main(["--version"]) == hostcli.EXIT_OK
    version = ("bluevm-host " + getattr(hostcli, "_version")()).strip()
    assert capsys.readouterr().out == version + "\n"
    assert hostcli.main(["check", "--help"]) == hostcli.EXIT_OK
    out = capsys.readouterr().out
    assert "Examples:\nbluevm-host check\nbluevm-host check --setup-only\n" in out
    assert "--setup-only" in out
    assert "--json" in out
    assert hostcli.main([DEMO, "--help"]) == hostcli.EXIT_OK
    out = capsys.readouterr().out
    for option in ("--dry-run", "--yes", "--expect-plan", "--json", "--gpu"):
        assert option in out
    for argv in ([], ["nope"], ["check", "--bogus"], ["--json"], ["check", "extra"]):
        assert hostcli.main(argv) == hostcli.EXIT_USAGE
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "usage: bluevm-host" in captured.err
    assert not demo["inspected"]


def test_bluevm_hostcli_usage_errors(tmp_path, capsys, demo):
    env = fakes.make_env(tmp_path)
    argsfile = tmp_path / "args.txt"
    argsfile.write_text("check\n--setup-only\n")
    gpu = "is not a PCI address such as 0000:01:00.0"
    txid = "is not a transaction id"
    digest = "is not a plan digest (sha256:...)"
    gib = "is not a whole number of GiB from 1 to 4096"
    # (argv, the message of the validator that refuses it; None when
    # argparse itself refuses it)
    bad = [
        ([DEMO, "--gpu", "01:00"], gpu),
        ([DEMO, "--gpu", "0000:01:00.8"], gpu),
        ([DEMO, "--gpu", "0000:01:00.9"], gpu),
        ([DEMO, "--gpu", "0000:01:0.0"], gpu),
        ([DEMO, "--gpu", "0000:01:20.0"], gpu),
        ([DEMO, "--gpu", "01:00.0;reboot"], gpu),
        ([DEMO, "--gpu", "\x1b[2J"], gpu),
        ([DEMO, "20261221T101500Z-Demo-0001"], txid),
        ([DEMO, "20261221T101500Z-demo-change-00g1"], txid),
        ([DEMO, "../../etc/passwd"], txid),
        ([DEMO, "--expect-plan", "sha256:ABC"], digest),
        ([DEMO, "--expect-plan", OTHER_DIGEST.upper()], digest),
        # Section 3.3: lower-case hex digits only
        ([DEMO, "--expect-plan", "sha256:" + "A" * 64], digest),
        ([DEMO, "--expect-plan", "md5:" + "0" * 32], digest),
        ([DEMO, "--gib", "0"], gib),
        ([DEMO, "--gib", "4097"], gib),
        ([DEMO, "--gib", "-1"], gib),
        ([DEMO, "--gib", "1.5"], gib),
        ([DEMO, "--gib", "\uff11"], gib),
        ([DEMO, "--profile", "huge"], None),
        ([DEMO, "--profile", "default", "--gib", "4"], None),
        ([DEMO, "--dry"], None),
        ([DEMO, "--expect", OTHER_DIGEST], None),
        ([DEMO, "--js"], None),
        (["che"], None),
        (["@" + str(argsfile)], None),
        (["check", "@" + str(argsfile)], None),
        ([DEMO, "@" + str(argsfile)], None),
        (["check", "--json", "--bogus"], None),
    ]
    for argv, message in bad:
        code, out, err = fakes.run_cli(env, argv)
        assert code == hostcli.EXIT_USAGE, argv
        # Usage errors go to stderr only, also with --json
        assert out == "", argv
        assert "usage: bluevm-host" in err, argv
        assert "\x1b" not in err, argv
        # A bad value gets its validator's message, never argparse's
        # "invalid <function> value" for an exception other than
        # ArgumentTypeError
        if message:
            assert message in err, argv
        assert "_arg value" not in err, argv
    assert not demo["inspected"]
    assert capsys.readouterr().out == ""
    # The values that pass, normalized
    for argv, expected in (
        ([DEMO, "--dry-run", "--gpu", "01:00.0"], ("gpu", "0000:01:00.0")),
        ([DEMO, "--dry-run", "--gpu", "0000:0A:00.1"], ("gpu", "0000:0a:00.1")),
        ([DEMO, "--dry-run", "--gpu", "0000:01:1F.7"], ("gpu", "0000:01:1f.7")),
        ([DEMO, "--dry-run", "--gib", "4096"], ("gib", 4096)),
        ([DEMO, "--dry-run", "--gib", "1"], ("gib", 1)),
        ([DEMO, "--dry-run", "--profile", "balanced"], ("profile", "balanced")),
        ([DEMO, "--dry-run", DEMO_TXID], ("txid", DEMO_TXID)),
        ([DEMO, "--dry-run", "--expect-plan", OTHER_DIGEST], ("expect_plan", OTHER_DIGEST)),
    ):
        code, _out, _err = fakes.run_cli(env, argv)
        assert code == hostcli.EXIT_OK, argv
        assert getattr(demo["inspected"][-1], expected[0]) == expected[1]


def test_bluevm_hostcli_validators():
    assert hostcli.bdf_arg("01:00.0") == "0000:01:00.0"
    assert hostcli.gib_arg("12") == 12
    assert hostcli.txid_arg(DEMO_TXID) == DEMO_TXID
    assert hostcli.digest_arg(OTHER_DIGEST) == OTHER_DIGEST
    for function, text in (
        (hostcli.bdf_arg, "\x1b[2J"),
        (hostcli.gib_arg, "\x1b[2J"),
        (hostcli.txid_arg, "\x1b[2J"),
        (hostcli.digest_arg, "\x1b[2J"),
        (hostcli.txid_arg, DEMO_TXID + "\n"),
        (hostcli.digest_arg, OTHER_DIGEST + "\n"),
        (hostcli.bdf_arg, "01:00.0\n"),
        # Each validator refuses with ArgumentTypeError itself, also where
        # a later parse would raise another error
        (hostcli.bdf_arg, "0000:01:00.8"),
        (hostcli.bdf_arg, "0000:01:20.0"),
        (hostcli.digest_arg, "sha256:" + "A" * 64),
        (hostcli.txid_arg, "20261221T101500Z-Demo-0001"),
    ):
        with pytest.raises(argparse.ArgumentTypeError) as error:
            function(text)
        assert "\x1b" not in str(error.value)
        assert "\n" not in str(error.value)


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_hostcli_no_uri_option(tmp_path, monkeypatch, euid):
    # There is no URI option: each attempt is a usage error before any
    # connection (SEC-01)
    opened = []
    monkeypatch.setattr(cli, "getConnection", lambda *args, **kwargs: opened.append(args))
    monkeypatch.setattr(VirtinstConnection, "open", lambda *args, **kwargs: opened.append(args))
    connects = []
    env = fakes.make_env(tmp_path, euid=euid, connect=_refusing_connect(connects))
    uris = [
        "qemu+ext:///system?command=/x",
        "qemu:///system?socket=/tmp/s",
        "test:///etc/passwd",
        "__virtinst_test__test:///etc/passwd,predictable",
    ]
    for uri in uris:
        for argv in (
            ["check", "--connect", uri],
            ["check", "--connect=" + uri],
            ["check", "-c", uri],
            ["--connect", uri, "check"],
            ["-c", uri, "check"],
            ["check", "--json", "--connect", uri],
        ):
            code, out, err = fakes.run_cli(env, argv)
            assert code == hostcli.EXIT_USAGE, argv
            assert out == ""
            assert "usage: bluevm-host" in err
    assert not opened
    assert not connects
    # Neither the main parser nor a subcommand has one
    parser, _operations = hostcli.build_parser()
    parsers = [parser]
    for action in getattr(parser, "_actions"):
        if isinstance(action.choices, dict):
            parsers += list(action.choices.values())
    assert len(parsers) == 1 + len(hostcli.SUBCOMMANDS)
    options = {
        option
        for each in parsers
        for action in getattr(each, "_actions")
        for option in action.option_strings
    }
    assert "--setup-only" in options
    assert not options & {"-c", "--connect", "--uri"}


###############
# Output      #
###############


class _BrokenStream(io.StringIO):
    """A stream whose writes fail with ``number``"""

    def __init__(self, number):
        super().__init__()
        self.number = number

    def write(self, text):
        raise OSError(self.number, os.strerror(self.number))


def test_bluevm_hostcli_write_best_effort():
    for number in (errno.EPIPE, errno.EIO):
        hostcli.write_best_effort(_BrokenStream(number), "text\n")
    for number in (errno.ENOSPC, errno.EBADF):
        with pytest.raises(OSError) as error:
            hostcli.write_best_effort(_BrokenStream(number), "text\n")
        assert error.value.errno == number
    stream = io.StringIO()
    hostcli.write_best_effort(stream, "text\n")
    assert stream.getvalue() == "text\n"
    # No stream at all: Python sets sys.stdout to None when fd 1 was closed
    # at exec
    hostcli.write_best_effort(None, "text\n")


def test_bluevm_hostcli_write_best_effort_discards(tmp_path, monkeypatch):
    # After EPIPE the descriptor of the stream points at the null device,
    # so the text left in its buffer flushes later without an error, and
    # the flush at exit cannot replace the exit status with 120. A file
    # stands in for /dev/null.
    null = tmp_path / "null"
    null.write_bytes(b"")
    monkeypatch.setattr(os, "devnull", str(null))
    read_end, write_end = os.pipe()
    os.close(read_end)
    with open(write_end, "w", encoding="utf-8") as stream:
        hostcli.write_best_effort(stream, "text\n")
        assert os.path.samestat(os.fstat(write_end), os.stat(null))
        stream.write("more\n")
        stream.flush()
    assert null.read_bytes() == b"text\nmore\n"
    # A stream without a descriptor stays as it is
    for stream in (io.StringIO(), None):
        hostcli.discard_output(stream)
    assert null.read_bytes() == b"text\nmore\n"

    # Best effort: a descriptor that cannot be moved, or no null device,
    # leaves the stream as it is and raises nothing
    class Gone(io.StringIO):
        def __init__(self, fd):
            super().__init__()
            self.fd = fd

        def write(self, _text):
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")

        def fileno(self):
            return self.fd

    with open(tmp_path / "kept", "wb") as kept:
        before = os.fstat(kept.fileno())
        hostcli.write_best_effort(Gone(-1), "text\n")
        monkeypatch.setattr(os, "devnull", str(tmp_path / "missing" / "null"))
        hostcli.write_best_effort(Gone(kept.fileno()), "text\n")
        assert os.path.samestat(os.fstat(kept.fileno()), before)
    assert null.read_bytes() == b"text\nmore\n"


def test_bluevm_hostcli_no_streams(tmp_path):
    # fd 1 and fd 2 closed at exec: sys.stdout and sys.stderr are None, and
    # the HostEnv defaults take them as they are. The output is lost, the
    # exit status stays (SEC-03).
    cases = [(["check", "--setup-only"], 0), (["check"], 5), (["check", "--json"], 5)]
    for index, (argv, code) in enumerate(cases):
        env = fakes.make_env(tmp_path / str(index), stdout=None, stderr=None)
        fakes.SysfsBuilder(env.root, env).reference_host(fresh=False)
        assert hostcli.main(argv, env=env) == code, argv


# A sys.executable child: main() on make_env() with the real sys.stdout,
# whose reader went away before the first write
_READER_GONE_CHILD = """\
import sys

sys.path.insert(0, sys.argv[1])
from tests import bluevm_fakes as fakes
from virtinst.bluevm import hostcheck, hostcli


def check_demo_warning(_env, _conn):
    return [hostcheck.CheckResult("demo", hostcheck.STATUS_WARNING, "Demo", "A warning")]


if sys.argv[3] == "warning":
    hostcli.CHECK_PROVIDERS.append(("__main__", "check_demo_warning"))
env = fakes.make_env(sys.argv[2], stdout=sys.stdout, stderr=sys.stderr)
fakes.SysfsBuilder(env.root, env).reference_host(fresh=False)
sys.exit(hostcli.main(sys.argv[4:], env=env))
"""


@pytest.mark.parametrize(
    ("mode", "argv", "code"),
    [
        ("ok", ["check", "--setup-only"], 0),
        ("warning", ["check", "--setup-only", "--json"], 4),
        ("ok", ["check"], 5),
        ("ok", ["check", "--json"], 5),
    ],
)
def test_bluevm_hostcli_reader_gone(tmp_path, mode, argv, code):
    # The reader of stdout is gone: the process exits with the status that
    # main() returned, not 120 from the flush at exit (SEC-03)
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", _READER_GONE_CHILD, utils.TOPDIR, str(tmp_path), mode]
            + argv,
            stdout=write_end,
            stderr=subprocess.PIPE,
            check=False,
            timeout=120,
        )
    finally:
        os.close(write_end)
    assert result.returncode == code, result.stderr
    assert b"Exception ignored" not in result.stderr
    assert b"BrokenPipeError" not in result.stderr


def test_bluevm_hostcli_output(tmp_path):
    env = fakes.make_env(tmp_path)
    out = hostcli.Output(env)
    out.line("human")
    out.error("problem")
    assert not out.emitted
    out.emit({"b": 1, "a": "\x1b"})
    assert out.emitted
    assert env.stdout.getvalue() == 'human\n{"a": "\\u001b", "b": 1}\n'
    assert env.stderr.getvalue() == "problem\n"
    # --json: human text and problems only with --debug, on stderr
    for debug in (False, True):
        env = fakes.make_env(tmp_path)
        out = hostcli.Output(env, json_mode=True, debug=debug)
        out.line("human")
        out.error("problem")
        out.emit({"exit": 0})
        assert env.stdout.getvalue() == '{"exit": 0}\n'
        assert env.stderr.getvalue() == ("human\nproblem\n" if debug else "")


def test_bluevm_hostcli_progress(tmp_path):
    # Always on stderr, and with --json marked as no error
    for json_mode, prefix in ((False, ""), (True, "progress: ")):
        env = fakes.make_env(tmp_path)
        out = hostcli.Output(env, json_mode=json_mode)
        for text, kwargs in (
            ("first", {"first": True}),
            ("first", {"first": True}),
            ("build \x1b", {}),
            ("build \x1b", {}),
            ("not first", {"first": True}),
            ("wait", {"once": True}),
            ("wait", {"once": True}),
        ):
            out.progress(text, **kwargs)
        lines = ["first", "build \\x1b", "build \\x1b", "wait"]
        assert env.stderr.getvalue() == "".join(prefix + line + "\n" for line in lines)
        assert env.stdout.getvalue() == ""


def test_bluevm_hostcli_progress_lost(tmp_path):
    # Half a change is worse than a lost line, whatever the reason. A signal
    # handler that writes to a stream in use gets a RuntimeError.
    class Broken(io.StringIO):
        def __init__(self, error):
            super().__init__()
            self.error = error

        def write(self, _text):
            raise self.error

    errors = [OSError(number, "x") for number in (errno.EPIPE, errno.ENOSPC, errno.EIO)]
    env = fakes.make_env(tmp_path)
    out = hostcli.Output(env)
    for error in (*errors, ValueError("closed"), RuntimeError("reentrant call")):
        env.stderr = Broken(error)
        out.progress("text")
    env.stderr = None
    out.progress("text")


def test_bluevm_hostcli_progress_stopped(tmp_path):
    # Ctrl+S stops a terminal until Ctrl+Q, and whoever writes to it waits.
    # A change must not: it holds every lock.
    env = fakes.make_env(tmp_path)
    master, slave = os.openpty()

    def press(key, stopped):
        # The kernel acts on it a moment later
        os.write(master, key)
        deadline = time.monotonic() + 10
        while bool(select.select([], [slave], [], 0)[1]) is stopped:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    def waits(text):
        thread = threading.Thread(target=out.progress, args=(text,), daemon=True)
        thread.start()
        thread.join(5)
        return thread.is_alive()

    try:
        with open(slave, "w", encoding="utf-8", closefd=False) as env.stderr:
            out = hostcli.Output(env)
            assert not waits("one")
            press(b"\x13", True)
            found = waits("two")
            press(b"\x11", False)
            assert not found
            assert not waits("three")
        said = b""
        while not said.endswith(b"three\r\n") and select.select([master], [], [], 5)[0]:
            said += os.read(master, 1024)
        assert said == b"one\r\nthree\r\n"
    finally:
        os.close(slave)
        os.close(master)


def test_bluevm_hostcli_confirm(tmp_path):
    answers = {
        "y": True,
        "yes": True,
        " Y ": True,
        "YES": True,
        "n": False,
        "no": False,
        "": False,
        "yess": False,
        "y y": False,
    }
    for answer, expected in answers.items():
        env = fakes.make_env(tmp_path, tty_answers=[answer])
        assert hostcli.confirm(env, "Apply these changes?") is expected, answer
        assert env.stdout.getvalue() == "Apply these changes? [y/N] "
    # End of file, and a stdin that cannot be read
    env = fakes.make_env(tmp_path, tty_answers=[])
    assert hostcli.confirm(env, "Go?") is False

    class Unreadable:
        def __init__(self, error):
            self.error = error

        def readline(self):
            raise self.error

    for error in (OSError(errno.EIO, "gone"), ValueError("closed")):
        env.stdin = Unreadable(error)
        assert hostcli.confirm(env, "Go?") is False


#########
# check #
#########


@pytest.mark.parametrize(
    ("prepare", "code", "status", "summary"),
    [
        (None, 0, "ok", "No problems found."),
        (_nested_off, 4, "warning", "1 check has a warning."),
        (_no_kvm, 5, "error", "1 check failed."),
    ],
)
def test_bluevm_hostcli_check(tmp_path, prepare, code, status, summary):
    # T-NF-06: the documented text and JSON on reference_host() with a
    # test-driver connection on bluevm-ref.xml
    env = _env(tmp_path / "text", prepare)
    result, out, err = fakes.assert_read_only(env, ["check"])
    assert result == code
    assert err == READING
    deadline = fakes.InlineDeadline()
    env = _env(tmp_path / "json", prepare, call_with_deadline=deadline)
    result, json_out, err = fakes.assert_read_only(env, ["check", "--json"])
    assert result == code
    assert err == hostcli.PROGRESS_PREFIX + READING
    obj = _one_json(json_out)
    assert set(obj) == CHECK_KEYS
    assert obj["format"] == 1
    assert obj["tool"] == "bluevm-host"
    assert obj["version"] == getattr(hostcli, "_version")()
    assert obj["command"] == "check"
    assert obj["privileged"] is True
    assert obj["dry_run"] is False
    assert obj["complete_view"] is True
    assert obj["exit"] == code
    assert obj["summary"] == {"status": status, "text": summary}
    for item in obj["results"]:
        assert set(item) == RESULT_KEYS
    ids = [item["id"] for item in obj["results"]]
    assert ids[:8] == ["kvm", "nested", "iommu", "vfio", "hugepages", "firmware", "tpm", "spice"]
    assert "gpu-iommu:0000:01:00.0" in ids
    assert out == _expected_check_text(obj)
    lines = out.splitlines()
    assert lines[:3] == [
        "blueVM host check",
        "",
        "[%s] KVM virtualization" % ("Error" if code == 5 else "OK"),
    ]
    assert lines[-1] == summary
    if code == 4:
        assert "[Warning] Nested virtualization" in lines
        assert any(line.startswith("     How to fix: Turn it on") for line in lines)
    # Every libvirt call has the deadline: connect, the host checks, then
    # what the setup checks ask
    assert len(deadline.calls) >= 2
    assert set(deadline.calls) == {hostrun.LIBVIRT_DEADLINE_SECONDS}


def test_bluevm_hostcli_check_unprivileged(tmp_path):
    env = _env(tmp_path, euid=1000)
    code, out, _err = fakes.assert_read_only(env, ["check", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_OK
    assert obj["privileged"] is False
    assert obj["complete_view"] is False
    code, out, _err = fakes.assert_read_only(env, ["check"])
    assert code == hostcli.EXIT_OK
    # What needs root is INFO, which the summary line counts
    assert out.splitlines()[-1].startswith("No problems found, but ")


def test_bluevm_hostcli_check_setup_only(tmp_path, monkeypatch):
    calls = []
    deadline = fakes.InlineDeadline()
    env = _env(tmp_path, connect=_refusing_connect(calls), call_with_deadline=deadline)
    code, out, err = fakes.assert_read_only(env, ["check", "--setup-only"])
    assert code == hostcli.EXIT_OK
    assert out.startswith("blueVM host check\n\n[")
    assert out.splitlines()[-1].startswith("No problems found")
    assert err == READING
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", [(__name__, "check_demo_info")])
    _PROVIDER_CALLS.clear()
    code, out, _err = fakes.assert_read_only(env, ["check", "--setup-only", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_OK
    assert [item["id"] for item in obj["results"]] == ["demo-info"]
    assert _PROVIDER_CALLS == [(env, None)]
    assert not calls
    assert not deadline.calls


def test_bluevm_hostcli_check_providers(tmp_path, monkeypatch):
    providers = [
        (__name__, "check_demo_info"),
        (__name__, "check_demo_broken"),
        ("tests.no_such_module", "check_missing"),
        (__name__, "check_demo_info"),
    ]
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", providers)
    _PROVIDER_CALLS.clear()
    env = _env(tmp_path)
    code, out, _err = fakes.assert_read_only(env, ["check", "--json"])
    obj = _one_json(out)
    ids = [item["id"] for item in obj["results"]]
    # The providers come after the libvirt host checks, in their order; a
    # failing one gives a warning and the others still run
    assert ids[-4:] == ["demo-info", "demo-broken", "missing", "demo-info"]
    assert ids[0] == "kvm"
    assert code == obj["exit"] == hostcli.EXIT_CHECK_WARNINGS
    broken = obj["results"][-3]
    assert broken["status"] == "warning"
    assert broken["title"] == "Check demo-broken"
    assert broken["detail"] == "The check failed: provider \\x1b broke"
    info = obj["results"][-1]
    assert info["action"] == "setup-demo"
    assert info["title"] == "Demo provider \x1b[31m"
    assert len(_PROVIDER_CALLS) == 2
    assert all(call[1] is not None for call in _PROVIDER_CALLS)
    # Text: control characters escaped, every detail line indented
    _PROVIDER_CALLS.clear()
    code, out, _err = fakes.assert_read_only(env, ["check"])
    assert code == hostcli.EXIT_CHECK_WARNINGS
    assert "[Information] Demo provider \\x1b[31m" in out.splitlines()
    assert "     A detail line\n     and a second one\n" in out
    assert "\x1b" not in out
    # The last line names the checks that are not complete, cleaned as well
    assert out.splitlines()[-1] == (
        "2 checks have warnings. 2 checks could not be completed: "
        "Demo provider \\x1b[31m, Demo provider \\x1b[31m."
    )


def test_bluevm_hostcli_check_provider_interrupt(tmp_path, monkeypatch):
    # Only an Exception of a provider becomes a warning result: an
    # interrupt ends the run like anywhere else, and a crash is never caught
    calls = []
    env = fakes.make_env(tmp_path, connect=_refusing_connect(calls))
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", [(__name__, "check_demo_interrupted")])
    code, out, err = fakes.run_cli(env, ["check", "--setup-only"])
    assert (code, out, err) == (hostcli.EXIT_ERROR, "", UNCHANGED + "\n")
    code, out, err = fakes.run_cli(env, ["check", "--setup-only", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_ERROR
    assert obj["error"] == {"code": "error", "message": UNCHANGED}
    assert "results" not in obj
    assert err == ""
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", [(__name__, "check_demo_crash")])
    code, out, _err = fakes.run_cli(env, ["check", "--setup-only"], expect_crash=True)
    assert code == fakes.CRASHED
    assert out == ""
    assert not calls


def test_bluevm_hostcli_check_text_escapes(tmp_path, monkeypatch):
    # Detail and advice lines go through printable(), and only "\n" starts
    # a new line: no value can forge a line of its own (section 3.6,
    # SEC-24). The JSON keeps the values as they are.
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", [(__name__, "check_demo_escapes")])
    env = fakes.make_env(tmp_path)
    code, out, err = fakes.run_cli(env, ["check", "--setup-only"])
    assert code == hostcli.EXIT_CHECK_WARNINGS
    assert err == ""
    assert out.split("\n") == [
        "blueVM host check",
        "",
        "[Warning] Escapes",
        "     A detail \\x1b[2J",
        "     and a second line \\u202e",
        "     split \\x0b\\x0c\\x1c\\x1d\\x1e\\x85\\x0d here\\u2028[OK] forged\\u2029end",
        "     How to fix: Do it \\x1b[31m\\u2028[OK] also forged",
        "1 check has a warning.",
        "",
    ]
    code, out, _err = fakes.run_cli(env, ["check", "--setup-only", "--json"])
    result = _one_json(out)["results"][0]
    assert (result["detail"], result["advice"]) == (_ESCAPE_DETAIL, _ESCAPE_ADVICE)
    assert code == hostcli.EXIT_CHECK_WARNINGS


def test_bluevm_hostcli_check_libvirt_unusable(tmp_path, monkeypatch):
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", [(__name__, "check_demo_info")])
    # A connection that raises: the libvirt ERROR, and the setup checks run
    _PROVIDER_CALLS.clear()
    deadline = fakes.InlineDeadline()
    env = _env(tmp_path / "refused", connect=fakes.no_connection, call_with_deadline=deadline)
    code, out, _err = fakes.assert_read_only(env, ["check", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_CHECK_ERRORS
    assert [item["id"] for item in obj["results"]] == ["libvirt", "demo-info"]
    libvirt = obj["results"][0]
    assert libvirt["status"] == "error"
    assert "injected no libvirt connection" in libvirt["detail"]
    assert "virtqemud.socket" in libvirt["advice"]
    assert _PROVIDER_CALLS == [(env, None)]
    assert deadline.calls == [hostrun.LIBVIRT_DEADLINE_SECONDS]
    # A timeout of the connection: no further libvirt call in this run
    _PROVIDER_CALLS.clear()
    deadline = fakes.InlineDeadline(timeouts=1)
    env = _env(tmp_path / "timeout", call_with_deadline=deadline)
    code, out, _err = fakes.assert_read_only(env, ["check"])
    assert code == hostcli.EXIT_CHECK_ERRORS
    # libvirt is there and only busy, so nobody has to install it
    lines = out.splitlines()
    first = lines.index("[Error] libvirt connection")
    assert lines[first + 1 : first + 3] == [
        "     libvirt did not answer within 60 s.",
        "     How to fix: libvirt is busy; a VM may be starting. Try again later.",
    ]
    assert "Install libvirt" not in out
    assert deadline.calls == [hostrun.LIBVIRT_DEADLINE_SECONDS]
    assert _PROVIDER_CALLS == [(env, None)]

    # A timeout of the host checks after the connection
    class SecondCallTimesOut:
        def __init__(self):
            self.calls = []

        def __call__(self, fn, seconds):
            self.calls.append(seconds)
            if len(self.calls) == 2:
                raise hostrun.LibvirtTimeout("libvirt did not answer within %s s." % seconds)
            return fn()

    _PROVIDER_CALLS.clear()
    env = _env(tmp_path / "late", call_with_deadline=SecondCallTimesOut())
    code, out, _err = fakes.assert_read_only(env, ["check", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_CHECK_ERRORS
    assert [item["id"] for item in obj["results"]] == ["libvirt", "demo-info"]
    assert (obj["results"][0]["detail"], obj["results"][0]["advice"]) == (
        "libvirt did not answer within 60 s.",
        "libvirt is busy; a VM may be starting. Try again later.",
    )
    assert _PROVIDER_CALLS == [(env, None)]
    # An empty error message still says what failed
    env = _env(tmp_path / "empty", connect=_raising(OSError()))
    code, out, _err = fakes.assert_read_only(env, ["check", "--json"])
    assert _one_json(out)["results"][0]["detail"] == "Could not connect to qemu:///system."


def _raising(error):
    def connect():
        raise error

    return connect


######################################
# The common flow of changing commands #
######################################


def test_bluevm_hostcli_needs_root(tmp_path, demo):
    env = fakes.make_env(tmp_path, euid=1000)
    code, out, err = fakes.assert_read_only(env, [DEMO])
    assert code == hostcli.EXIT_NEEDS_ROOT
    assert out.startswith("bluevm-host will make these changes:\n\n  Create /etc/bluevm-demo.conf")
    assert err == "Needs root: run 'sudo bluevm-host demo-change'.\n"
    code, out, err = fakes.assert_read_only(env, [DEMO, "--json", "--yes"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_NEEDS_ROOT
    assert set(obj) == CHANGE_KEYS | {"error"}
    assert obj["error"]["code"] == "needs-root"
    assert obj["privileged"] is False
    assert obj["result"] is None
    assert err == ""
    assert not demo["applied"]
    # --dry-run works without root
    code, out, err = fakes.assert_read_only(env, [DEMO, "--dry-run"])
    assert code == hostcli.EXIT_OK
    assert "Plan: sha256:" in out
    code, out, err = fakes.assert_read_only(env, [DEMO, "--dry-run", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_OK
    assert obj["dry_run"] is True
    assert set(obj) == CHANGE_KEYS
    assert not demo["applied"]


@pytest.mark.usefixtures("demo")
@pytest.mark.parametrize(("offered", "way"), [(True, " or use blueVM"), (False, "")])
def test_bluevm_hostcli_needs_root_names_the_gui(tmp_path, monkeypatch, offered, way):
    # Only when it has a button for the command
    monkeypatch.setitem(hostclient.GUI_ACTIONS, DEMO, offered)
    _code, _out, err = fakes.run_cli(fakes.make_env(tmp_path, euid=1000), [DEMO])
    assert err == "Needs root: run 'sudo bluevm-host demo-change'%s.\n" % way


@pytest.mark.usefixtures("demo")
def test_bluevm_hostcli_plan_output(tmp_path):
    env = fakes.make_env(tmp_path)
    code, out, _err = fakes.assert_read_only(env, [DEMO, "--dry-run"])
    assert code == hostcli.EXIT_OK
    plan = _demo_plan({"present": False}, None)
    assert out == (
        "bluevm-host will make these changes:\n"
        "\n"
        "  Create /etc/bluevm-demo.conf (0644 root:root)\n"
        "    +option=1\n"
        "    A root-only detail\n"
        "Warning: A demo warning.\n"
        "After the change: nothing else.\n"
        "Plan: %s\n" % plan.digest()
    )
    code, out, _err = fakes.assert_read_only(env, [DEMO, "--dry-run", "--json"])
    obj = _one_json(out)
    assert obj["plan"] == {
        "operation": DEMO,
        "digest": plan.digest(),
        "changes": [
            {
                "id": "file:" + DEMO_TARGET,
                "kind": "file",
                "action": "create",
                "target": DEMO_TARGET,
                "params": {
                    "sha256": hashlib.sha256(b"option=1\n").hexdigest(),
                    "mode": 420,
                    "owner": "root:root",
                },
                "summary": "Create /etc/bluevm-demo.conf (0644 root:root)",
                "diff": "+option=1\n",
                "details": ["A root-only detail"],
            }
        ],
        "notes": ["After the change: nothing else."],
        "warnings": ["A demo warning."],
        "refusals": [],
        "reboot_required": False,
        "complete_view": True,
        "backup_bytes": 0,
    }


def test_bluevm_hostcli_confirmation(tmp_path, demo):
    # No terminal and no --yes
    env = fakes.make_env(tmp_path / "notty")
    code, out, err = fakes.assert_read_only(env, [DEMO])
    assert code == hostcli.EXIT_NOT_CONFIRMED
    assert "[y/N]" not in out
    assert "Refusing to change the host without confirmation" in err
    # A terminal that answers no, nothing or ends
    for index, answers in enumerate((["n"], [""], ["no"], [])):
        env = fakes.make_env(tmp_path / str(index), tty_answers=answers)
        code, out, err = fakes.assert_read_only(env, [DEMO])
        assert code == hostcli.EXIT_NOT_CONFIRMED, answers
        assert out.endswith("Apply these changes? [y/N] ")
        assert "Nothing was changed." in err
    # --json never prompts, and does not read the terminal
    env = fakes.make_env(tmp_path / "json", tty_answers=["y"])
    code, out, err = fakes.assert_read_only(env, [DEMO, "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_NOT_CONFIRMED
    assert obj["error"]["code"] == "not-confirmed"
    assert "[y/N]" not in out
    assert env.stdin.read() == "y\n"
    assert not demo["applied"]
    # y applies
    env = fakes.make_env(tmp_path / "yes", tty_answers=["y"])
    code, out, err = fakes.run_cli(env, [DEMO])
    assert code == hostcli.EXIT_OK
    assert "Apply these changes? [y/N] Applied the demo.\n  Restart the demo.\n" in out
    assert os.path.exists(_local(env, DEMO_TARGET))
    assert len(demo["applied"]) == 1


def test_bluevm_hostcli_apply(tmp_path, demo):
    env = fakes.make_env(tmp_path)
    code, out, _err = fakes.run_cli(env, [DEMO, "-y", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_OK
    plan = _demo_plan({"present": False}, None)
    assert obj["plan"]["digest"] == plan.digest()
    assert obj["result"] == {
        "state": "applied",
        "txid": DEMO_TXID,
        "messages": ["Applied the demo."],
        "manual_steps": ["Restart the demo."],
    }
    # The engine gets the operation, the argv and a replan function
    assert demo["applied"] == [(DEMO, [DEMO, "-y", "--json"], plan.digest(), plan.digest())]
    # Afterwards there is nothing to do, also without root
    env.euid = 1000
    code, out, _err = fakes.assert_read_only(env, [DEMO])
    assert code == hostcli.EXIT_OK
    assert out == "Nothing to do.\nAfter the change: nothing else.\n"


def test_bluevm_hostcli_expect_plan(tmp_path, demo):
    env = fakes.make_env(tmp_path)
    code, out, err = fakes.assert_read_only(
        env, [DEMO, "-y", "--json", "--expect-plan", OTHER_DIGEST]
    )
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_PLAN_CHANGED
    digest = _demo_plan({"present": False}, None).digest()
    assert obj["plan"]["digest"] == digest
    assert obj["error"]["code"] == "plan-changed"
    assert digest in obj["error"]["message"]
    assert OTHER_DIGEST in obj["error"]["message"]
    assert err == ""
    code, out, err = fakes.assert_read_only(env, [DEMO, "-y", "--expect-plan", OTHER_DIGEST])
    assert code == hostcli.EXIT_PLAN_CHANGED
    assert "The plan changed: it is %s now, not %s." % (digest, OTHER_DIGEST) in err
    assert not demo["applied"]
    code, out, _err = fakes.run_cli(env, [DEMO, "-y", "--json", "--expect-plan", digest])
    assert code == hostcli.EXIT_OK
    assert len(demo["applied"]) == 1


def test_bluevm_hostcli_refusal(tmp_path, demo):
    demo["refusal"] = True
    env = fakes.make_env(tmp_path)
    code, out, _err = fakes.assert_read_only(env, [DEMO, "-y"])
    assert code == hostcli.EXIT_REFUSED
    refused = (
        "bluevm-host cannot make these changes:\n"
        "\n"
        "  Refused (demo-refused): The demo cannot run here \\x1b[2J.\n"
        "    How to fix: Do something else.\n"
    )
    heading = "Nothing was changed. About these changes:\n"
    assert out == refused + heading + "  Restart required \\x1b[2J.\n"
    plan = _demo_plan({"present": False}, None)
    plan.notes = []
    assert hostcli.plan_lines(plan) == refused.splitlines()
    # Also as a dry run, without root, and with --json
    env.euid = 1000
    code, out, _err = fakes.assert_read_only(env, [DEMO, "--dry-run", "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_REFUSED
    assert obj["plan"]["refusals"] == [
        {
            "code": "demo-refused",
            "message": "The demo cannot run here \x1b[2J.",
            "advice": "Do something else.",
        }
    ]
    assert obj["plan"]["changes"] == []
    assert obj["plan"]["notes"] == ["Restart required \x1b[2J."]
    assert not demo["applied"]


def test_bluevm_hostcli_nothing_to_do(tmp_path, demo):
    env = fakes.make_env(tmp_path)
    fakes.SysfsBuilder(env.root).write(DEMO_TARGET, "option=1\n")
    for argv in ([DEMO], [DEMO, "--expect-plan", OTHER_DIGEST]):
        code, out, err = fakes.assert_read_only(env, argv)
        assert code == hostcli.EXIT_OK
        assert out == "Nothing to do.\nAfter the change: nothing else.\n"
        assert err == ""
    code, out, _err = fakes.assert_read_only(env, [DEMO, "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_OK
    assert obj["plan"]["changes"] == []
    assert obj["result"] is None
    # A satisfied plan ends the same way, before the digest comparison
    builder = fakes.SysfsBuilder(env.root)
    builder.remove(DEMO_TARGET)
    demo["satisfied"] = True
    env.euid = 1000
    code, out, _err = fakes.assert_read_only(env, [DEMO, "--expect-plan", OTHER_DIGEST])
    assert code == hostcli.EXIT_OK
    assert out.startswith("Nothing to do.\n")
    assert not demo["applied"]


def test_bluevm_hostcli_broken_stdout(tmp_path, demo):
    # A closed pipe or terminal cannot change the result (SEC-03)
    for number in (errno.EPIPE, errno.EIO):
        for argv in ([DEMO, "-y"], [DEMO, "-y", "--json"]):
            env = fakes.make_env(tmp_path / ("%d-%d" % (number, len(argv))))
            env.stdout = _BrokenStream(number)
            assert hostcli.main(argv, env=env) == hostcli.EXIT_OK
            assert os.path.exists(_local(env, DEMO_TARGET))
    assert len(demo["applied"]) == 4
    # Any other write error is an unexpected error
    env = fakes.make_env(tmp_path / "nospace")
    env.stdout = _BrokenStream(errno.ENOSPC)
    assert hostcli.main([DEMO, "-y"], env=env) == hostcli.EXIT_ERROR
    assert "Unexpected error:" in env.stderr.getvalue()


def test_bluevm_hostcli_unexpected_errors(tmp_path, demo):
    demo["inspect_error"] = RuntimeError("boom \x1b[2J")
    env = fakes.make_env(tmp_path)
    code, out, err = fakes.assert_read_only(env, [DEMO])
    assert code == hostcli.EXIT_ERROR
    assert out == ""
    assert err == ("Unexpected error: boom \\x1b[2J Run it again with --debug for details.\n")
    code, out, err = fakes.assert_read_only(env, [DEMO, "--json"])
    obj = _one_json(out)
    assert code == obj["exit"] == hostcli.EXIT_ERROR
    assert obj["error"]["code"] == "error"
    assert obj["error"]["message"].startswith("Unexpected error: boom")
    assert set(obj) == BASE_KEYS | {"error", "exit"}
    assert err == ""
    # With a log file, the message points there
    env = fakes.make_env(tmp_path / "logged", log_path=str(tmp_path / "bluevm-host.log"))
    code, _out, err = fakes.run_cli(env, [DEMO])
    assert code == hostcli.EXIT_ERROR
    assert err.endswith("Details are in %s.\n" % (tmp_path / "bluevm-host.log"))
    with open(tmp_path / "bluevm-host.log", encoding="utf-8") as f:
        assert "Unexpected error" in f.read()


def test_bluevm_hostcli_interrupted(tmp_path, demo, monkeypatch):
    # Ctrl-C before anything was changed: at any time before the question,
    # and at the question, where the terminal has written "^C" behind it
    def interrupted(*_args):
        raise KeyboardInterrupt

    env = fakes.make_env(tmp_path / "start")
    demo["inspect_error"] = KeyboardInterrupt()
    code, out, err = fakes.assert_read_only(env, [DEMO, "--yes"])
    assert (code, out, err) == (hostcli.EXIT_ERROR, "", UNCHANGED + "\n")
    demo["inspect_error"] = None
    env = fakes.make_env(tmp_path / "question", tty_answers=["y"])
    monkeypatch.setattr(env.stdin, "readline", interrupted)
    code, out, err = fakes.assert_read_only(env, [DEMO])
    assert code == hostcli.EXIT_ERROR
    assert out.endswith("Apply these changes? [y/N] ")
    assert err == "\n" + UNCHANGED + "\n"
    # Once the change has begun, nobody can say that
    monkeypatch.setitem(demo, "applied", types.SimpleNamespace(append=interrupted))
    env = fakes.make_env(tmp_path / "change", tty_answers=["y"])
    code, _out, err = fakes.run_cli(env, [DEMO])
    assert (code, err) == (hostcli.EXIT_ERROR, "\nInterrupted\n")
    code, out, err = fakes.run_cli(env, [DEMO, "--yes", "--json"])
    assert _one_json(out)["error"] == {"code": "error", "message": "Interrupted"}
    assert (code, err) == (hostcli.EXIT_ERROR, "")


def test_bluevm_hostcli_untrusted_code_dir(tmp_path):
    setup = fakes.FakeProcessSetup()
    env = _env(tmp_path, process_setup=setup)
    os.chmod(_local(env, fakes.CODE_DIR), 0o777)
    code, out, err = fakes.run_cli(env, ["check", "--setup-only"])
    assert code == hostcli.EXIT_OK
    assert out.endswith("No problems found.\n")
    assert err == (
        "Running as root from /usr/share/virt-manager, which is not owned by root: "
        "anyone who can write there can run commands as root.\n" + READING
    )
    assert setup.calls == 1
    # Without root there is nothing to warn about
    env.euid = 1000
    code, out, err = fakes.run_cli(env, ["check", "--setup-only"])
    assert code == hostcli.EXIT_OK
    assert err == ""
    os.chmod(_local(env, fakes.CODE_DIR), 0o755)
    # The privileged log keeps the warning too, also for a --json run
    # without --debug (the GUI), whose stderr stays without it
    log_path = str(tmp_path / "bluevm-host.log")
    warning = "Running as root from /usr/share/virt-manager, which is not owned by root"
    runs = (
        ["check", "--setup-only", "--json"],
        ["check", "--setup-only"],
        ["--debug", "check", "--setup-only", "--json"],
        ["--debug", "check", "--setup-only"],
    )
    for number, argv in enumerate(runs):
        env = _env(tmp_path / str(number), log_path=log_path)
        os.chmod(_local(env, fakes.CODE_DIR), 0o777)
        code, out, err = fakes.run_cli(env, argv)
        os.chmod(_local(env, fakes.CODE_DIR), 0o755)
        assert code == hostcli.EXIT_OK
        if "--json" in argv:
            assert _one_json(out)["exit"] == hostcli.EXIT_OK
        if argv == ["check", "--setup-only", "--json"]:
            assert err == hostcli.PROGRESS_PREFIX + READING
        else:
            # Once: without --debug the log record stays off stderr, and with
            # it only the log record goes there
            assert err.count(warning) == 1
    with open(log_path, encoding="utf-8") as f:
        assert f.read().count(warning) == len(runs)


#####################################
# Data-driven, translation, logging #
#####################################


@pytest.mark.parametrize("name", sorted(hostcli.SUBCOMMANDS))
def test_bluevm_hostcli_examples_json(tmp_path, name):
    # Every registered command and example: with --json, stdout is exactly
    # one JSON object and its "exit" is the exit status (T-22)
    op = hostcli.load_operation(name)
    for index, example in enumerate(op.examples):
        for euid in (0, 1000):
            env = _env(tmp_path / ("%d-%d" % (index, euid)), euid=euid)
            code, out, _err = fakes.run_cli(env, [name] + example + ["--json"])
            obj = _one_json(out)
            assert obj["exit"] == code, example
            assert obj["command"] == name
            assert BASE_KEYS <= set(obj)


def _translate(text):
    return "<<%s>>" % text


def _translate_plural(singular, plural, count):
    return "<<%s>>" % (singular if count == 1 else plural)


def _scenarios(tmp_path, demo, label):
    """The JSON objects of several runs, for the translation test"""
    objects = {}
    env = _env(tmp_path / label / "check", _nested_off)
    objects["check"] = _one_json(fakes.run_cli(env, ["check", "--json"])[1])
    env = _env(tmp_path / label / "libvirt", connect=fakes.no_connection)
    objects["libvirt"] = _one_json(fakes.run_cli(env, ["check", "--json"])[1])
    env = fakes.make_env(tmp_path / label / "apply")
    objects["apply"] = _one_json(fakes.run_cli(env, [DEMO, "-y", "--json"])[1])
    env = fakes.make_env(tmp_path / label / "unconfirmed")
    objects["unconfirmed"] = _one_json(fakes.run_cli(env, [DEMO, "--json"])[1])
    demo["refusal"] = True
    env = fakes.make_env(tmp_path / label / "refused")
    objects["refused"] = _one_json(fakes.run_cli(env, [DEMO, "--json"])[1])
    demo["refusal"] = False
    return objects


def _untranslated(obj):
    """The fields of a JSON object that are never translated"""
    keep = {key: obj[key] for key in sorted(BASE_KEYS | {"exit", "complete_view"}) if key in obj}
    keep["results"] = [
        (item["id"], item["status"], item["action"]) for item in obj.get("results", ())
    ]
    keep["summary"] = obj.get("summary", {}).get("status")
    plan = obj.get("plan") or {}
    keep["plan"] = (
        plan.get("operation"),
        plan.get("digest"),
        [
            (c["id"], c["kind"], c["action"], c["target"], c["params"])
            for c in plan.get("changes", ())
        ],
        [item["code"] for item in plan.get("refusals", ())],
    )
    result = obj.get("result") or {}
    keep["result"] = (result.get("state"), result.get("txid"))
    keep["error"] = (obj.get("error") or {}).get("code")
    return keep


def test_bluevm_hostcli_translation(tmp_path, monkeypatch, demo):
    # A translation that rewrites every string leaves codes, ids, states,
    # paths and digests as they are (T-19)
    plain = _scenarios(tmp_path, demo, "plain")
    monkeypatch.setattr(builtins, "_", _translate, raising=False)
    monkeypatch.setattr(builtins, "ngettext", _translate_plural, raising=False)
    translated = _scenarios(tmp_path, demo, "translated")
    for name, obj in plain.items():
        assert _untranslated(translated[name]) == _untranslated(obj), name
    # The translation was in force
    assert translated["check"]["summary"]["text"].startswith("<<")
    assert translated["check"]["results"][1]["title"] == "<<Nested virtualization>>"
    assert translated["apply"]["result"]["messages"] == ["<<Applied the demo.>>"]
    assert translated["unconfirmed"]["error"]["message"].startswith("<<Refusing")
    assert translated["libvirt"]["results"][0]["title"] == "<<libvirt connection>>"
    # A translated "yes" is accepted too
    env = fakes.make_env(tmp_path / "answer", tty_answers=["<<y>>"])
    assert hostcli.confirm(env, "Go?")


@pytest.mark.parametrize(
    ("argv", "euid", "log_file"),
    [
        (["check"], 0, True),
        (["check"], 0, False),
        (["check", "--json"], 0, True),
        (["--debug", "check"], 0, True),
        (["--debug", "check"], 0, False),
        (["check"], 1000, False),
        (["--debug", "check", "--json"], 1000, False),
    ],
)
def test_bluevm_hostcli_logging_restored(tmp_path, monkeypatch, argv, euid, log_file):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    log_path = str(tmp_path / "bluevm-host.log") if log_file else None
    env = _env(tmp_path, euid=euid, log_path=log_path)
    before = _logging_state()
    code = hostcli.main(argv, env=env)
    assert code == hostcli.EXIT_OK
    assert _logging_state() == before
    if log_file:
        with open(log_path, encoding="utf-8") as f:
            assert "bluevm-host %s, euid %s" % (" ".join(argv), euid) in f.read()
    if "--json" in argv:
        _one_json(env.stdout.getvalue())
    if "--debug" in argv and euid == 0:
        # A privileged run logs to env.stderr; an unprivileged one uses
        # virt-install's setup on sys.stderr
        assert "bluevm-host %s, euid %s" % (" ".join(argv), euid) in env.stderr.getvalue()
    assert not os.path.exists(tmp_path / "cache")
