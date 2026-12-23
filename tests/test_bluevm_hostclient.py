# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/hostclient.py, the client of bluevm-host for the
GUI (section 9.2 of docs/rancangan/FASE4-BLUEVM-HOST.md).

No test starts pkexec or a real bluevm-host. fakes.FakeSpawn takes the place
of subprocess.run(): it answers as pkexec 127 did in the trial, or it runs
bluevm-host in this process on a fake host. The only real child is
sys.executable.
"""

import ast
import contextlib
import inspect
import io
import itertools
import json
import logging
import os
import subprocess
import sys
import types

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostcheck, hostcli, hostclient, hostrun, txn
from virtinst.bluevm.hostfs import HostFS
from virtinst.buildconfig import BuildConfig

HELPER = "/usr/bin/bluevm-host"
CHECKOUT = os.path.join(utils.TOPDIR, "bluevm-host")
PKEXEC = ["/usr/bin/pkexec", "--disable-internal-agent"]
DIGEST = "sha256:" + "0123456789abcdef" * 4
CONFIRM = ["--yes", "--json", "--expect-plan", DIGEST]
TXID = "20261221T101500Z-setup-vfio-0001"

# The command lines of the GUI: those that change the host, those that read
# without root, and those that read what only root can
CHANGES = [
    ["setup-iommu"],
    ["setup-iommu", "--iommu-pt"],
    ["setup-vfio"],
    ["setup-vfio", "--gpu", "0000:01:00.0"],
    ["remove-vfio"],
    ["install-hooks"],
    ["remove-hooks"],
    ["setup-looking-glass"],
    ["hugepages", "alloc", "--profile", "default"],
    ["hugepages", "alloc", "--profile", "balanced", "--page-size", "1G"],
    ["hugepages", "alloc", "--page-size", "2M", "--gib", "8"],
    ["hugepages", "free"],
    ["hugepages", "free", "--stale"],
    ["rollback", "--last"],
    ["rollback", TXID],
    ["rollback", "--abandon", TXID],
]
READS = [["check", "--setup-only"], ["history"], ["hugepages", "status"]]
ROOT_READS = [["check"], ["history", TXID]]

# A value of each option that takes one
VALUES = {
    "TXID": TXID,
    "--gpu": "0000:01:00.0",
    "--gib": "8",
    "--profile": "default",
    "--page-size": "2M",
}
# The options that the client adds itself, and the ones of argparse
COMMON = {"--help", "--json", "--dry-run", "--yes", "--expect-plan"}

BAD_COMMANDS = [
    ["bash", "-c", "id"],
    ["/usr/bin/bash"],
    ["", "check"],
    ["check;id"],
    # Two words in one, and an option of bluevm-host in front
    ["check --setup-only"],
    ["hugepages status"],
    ["--debug", "check"],
    ["--version"],
    ["TXID"],
    ["hugepages"],
    ["hugepages", "reset"],
    ["hugepages", "--json", "status"],
    ["hugepages", "alloc --gib 8"],
    ["hugepages", "status", "status"],
]
BAD_ARGUMENTS = [
    # Options of another command, abbreviated ones and "--option=value"
    ["check", "--iommu-pt"],
    ["check", "--setup"],
    ["remove-vfio", "--gpu", "0000:01:00.0"],
    ["setup-vfio", "--gpu=0000:01:00.0"],
    ["hugepages", "status", "--stale"],
    # Only the command line may install the hook of a checkout
    ["install-hooks", "--from-source"],
    # Twice
    ["check", "--setup-only", "--setup-only"],
    ["setup-vfio", "--gpu", "0000:01:00.0", "--gpu", "0000:02:00.0"],
    ["rollback", TXID, TXID],
    # Without the value
    ["setup-vfio", "--gpu"],
    ["hugepages", "alloc", "--gib"],
    ["hugepages", "alloc", "--profile"],
    ["hugepages", "alloc", "--gib", "8", "--page-size"],
    # Not exactly one of two
    ["rollback"],
    ["rollback", "--abandon"],
    ["rollback", TXID, "--last"],
    ["hugepages", "alloc"],
    ["hugepages", "alloc", "--page-size", "2M"],
    ["hugepages", "alloc", "--profile", "default", "--gib", "8"],
    # A word where there is no argument
    ["check", TXID],
    ["setup-iommu", "on"],
    ["setup-vfio", "0000:01:00.0"],
    # The name that the table gives to the transaction id
    ["rollback", "TXID"],
]
BAD_VALUES = {
    "TXID": [
        "setup-vfio",
        "20261221T101500Z-setup-vfio-1",
        "20261221T101500Z-setup-vfio-0001x",
        "20261221T101500Z-Setup-vfio-0001",
        "20261221T101500-setup-vfio-0001",
        "../transactions/" + TXID,
    ],
    "--gpu": [
        "0000:01:00",
        "0000:01:00.8",
        "0000:01:20.0",
        "10000:01:00.0",
        "1:0.0",
        "0000:0g:00.0",
        "pci_0000_01_00_0",
        "--last",
    ],
    "--gib": ["0", "4097", "-8", "+8", "8.5", "1e3", "0x8", "eight"],
    "--profile": ["Default", "compute", "defaults"],
    "--page-size": ["4K", "2m", "1", "2048", "1GiB"],
}
# What no value may hold: words of a shell, paths, other lines and alphabets
FOREIGN = [";id", "$(id)", "`id`", "|sh", "&", ">x", "*", "'", '"', "%s", "/", "..", " ", ",8"]
FOREIGN += ["\n", "\r", "\0", "\x1b[2J", "\u202e", "\uff11"]

ANSWER = {"format": 1, "tool": "bluevm-host", "command": "history", "exit": 0}


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch):
    """No locale and no opt-in from whoever runs the tests"""
    for name in list(os.environ):
        if name in ("LANG", "LANGUAGE", "BLUEVM_DEV_PKEXEC") or name.startswith("LC_"):
            monkeypatch.delenv(name)


@pytest.fixture(name="opt_in")
def _opt_in(monkeypatch):
    """The developer allows this checkout to run as root"""
    monkeypatch.setenv("BLUEVM_DEV_PKEXEC", "1")


def _json_text(**fields):
    return json.dumps(dict(ANSWER, **fields)) + "\n"


def _argv(words, privileged, **kwargs):
    return hostclient.build_argv(words[0], words[1:], privileged, helper=HELPER, **kwargs)


################
# Command line #
################


@pytest.mark.parametrize("words", CHANGES, ids=" ".join)
def test_bluevm_hostclient_change_argv(words):
    # Only the confirmed change can change the host; all else is a dry run
    assert _argv(words, True, digest=DIGEST) == PKEXEC + [HELPER] + words + CONFIRM
    assert _argv(words, True) == PKEXEC + [HELPER] + words + ["--dry-run", "--json"]
    assert _argv(words, False) == [HELPER] + words + ["--dry-run", "--json"]
    with pytest.raises(ValueError, match="no plan to confirm"):
        _argv(words, False, digest=DIGEST)


@pytest.mark.parametrize("words", READS + ROOT_READS, ids=" ".join)
def test_bluevm_hostclient_read_argv(words):
    # A command that only reads has no plan and none of its options
    assert _argv(words, True) == PKEXEC + [HELPER] + words + ["--json"]
    for privileged in (True, False):
        with pytest.raises(ValueError, match="no plan to confirm"):
            _argv(words, privileged, digest=DIGEST)
    if words in READS:
        assert _argv(words, False) == [HELPER] + words + ["--json"]
    else:
        with pytest.raises(ValueError, match="needs root"):
            _argv(words, False)


def test_bluevm_hostclient_values_normalized():
    # What the helper gets is what the validator returned
    for given, wanted in (("01:00.0", "0000:01:00.0"), ("0000:0A:1F.7", "0000:0a:1f.7")):
        assert _argv(["setup-vfio", "--gpu", given], False)[1:4] == ["setup-vfio", "--gpu", wanted]
    words = ["hugepages", "alloc", "--gib", "008"]
    assert _argv(words, False)[1:5] == ["hugepages", "alloc", "--gib", "8"]
    # The caller's list stays as it was
    assert words == ["hugepages", "alloc", "--gib", "008"]
    assert _argv(("rollback", TXID), True) == _argv(["rollback", TXID], True)


def _refused(words):
    """No call builds a command line from ``words``, and nothing starts"""
    spawn = fakes.FakeSpawn()
    subcommand, args = words[0], words[1:]
    for call in (
        # Without ``helper``: the arguments are checked before the program
        lambda: hostclient.build_argv(subcommand, args, True, digest=DIGEST),
        lambda: hostclient.build_argv(subcommand, args, True),
        lambda: hostclient.build_argv(subcommand, args, False),
        lambda: hostclient.preview(subcommand, args, spawn=spawn),
        lambda: hostclient.preview(subcommand, args, spawn=spawn, privileged=True),
        lambda: hostclient.apply(subcommand, args, DIGEST, spawn=spawn),
    ):
        with pytest.raises(ValueError):
            call()
    assert not spawn.calls


@pytest.mark.parametrize("words", BAD_COMMANDS + BAD_ARGUMENTS, ids=repr)
def test_bluevm_hostclient_refused_arguments(words):
    _refused(words)


def test_bluevm_hostclient_refused_extras():
    # Nothing can be added to any command line, least of all the options
    # that the client decides about
    extras = [[name] for name in sorted(COMMON) + ["-y", "-h", "-d", "--debug", "--version"]]
    extras += [["--expect-plan", DIGEST], ["--"], ["-"], [""], ["/etc/passwd"], ["extra"]]
    for words in CHANGES + READS + ROOT_READS:
        for extra in extras:
            _refused(words + extra)
            if words[0] != "hugepages":
                _refused(words[:1] + extra + words[1:])


def test_bluevm_hostclient_refused_values():
    lines = {
        "TXID": ["rollback"],
        "--gpu": ["setup-vfio", "--gpu"],
        "--gib": ["hugepages", "alloc", "--gib"],
        "--profile": ["hugepages", "alloc", "--profile"],
        "--page-size": ["hugepages", "alloc", "--gib", "8", "--page-size"],
    }
    for name, words in lines.items():
        good = VALUES[name]
        assert _argv(words + [good], True)[3:-2] == words + [good]
        bad = [""] + BAD_VALUES[name]
        for text in FOREIGN:
            bad += [text, good + text, text + good, good[:1] + text + good[1:]]
        for value in bad:
            _refused(words + [value])


def test_bluevm_hostclient_refusal_texts():
    # Whoever writes the GUI reads these; no user ever does
    for words, digest, text in (
        (["check;id"], None, "'check;id' is no command of bluevm-host"),
        (["hugepages"], None, "'hugepages' is no command of bluevm-host"),
        (["rollback", 8], None, "bluevm-host takes only texts: ['rollback', 8]"),
        (["check", "--iommu-pt"], None, "bluevm-host check does not take '--iommu-pt' here"),
        (["rollback"], None, "bluevm-host rollback needs one of TXID, --last"),
        (["setup-vfio", "--gpu", "x"], None, "--gpu: x is not a PCI address such as 0000:01:00.0"),
        (
            ["hugepages", "alloc", "--profile", "x"],
            None,
            "--profile: 'x' is not one of default, balanced",
        ),
        (["check", "--setup-only"], DIGEST, "There is no plan to confirm in 'check --setup-only'"),
        (["remove-vfio"], "x", "--expect-plan: x is not a plan digest (sha256:...)"),
    ):
        with pytest.raises(ValueError) as caught:
            _argv(words, True, digest=digest)
        assert str(caught.value) == text
    with pytest.raises(ValueError) as caught:
        _argv(["history", TXID], False)
    assert str(caught.value) == "'history %s' needs root" % TXID
    with pytest.raises(ValueError) as caught:
        hostclient.apply("remove-vfio", [], None)
    assert str(caught.value) == "A change needs the digest of its plan"


def test_bluevm_hostclient_refused_types():
    # A number or None is no text, also where str() of it would do
    for words in (
        ["hugepages", "alloc", "--gib", 8],
        ["rollback", None],
        ["check", ["--setup-only"]],
        [None],
        [["check"]],
    ):
        with pytest.raises(ValueError, match="only texts"):
            hostclient.build_argv(words[0], words[1:], True, helper=HELPER)
    # One text instead of a list of them
    for subcommand, text in (("check", "--setup-only"), ("rollback", TXID)):
        with pytest.raises(ValueError):
            hostclient.build_argv(subcommand, text, True, helper=HELPER)
    # What can be read only once does not get lost
    words = ["setup-vfio", "--gpu", "0000:01:00.0"]
    argv = hostclient.build_argv(words[0], iter(words[1:]), False, helper=HELPER)
    assert argv == [HELPER] + words + ["--dry-run", "--json"]


def test_bluevm_hostclient_digest(opt_in):  # pylint: disable=unused-argument
    # Only the digest of a plan confirms a change. Without one apply() must
    # not run at all: as a dry run it would look like a change that worked.
    spawn = fakes.FakeSpawn()
    bad = [None, "", "sha256:", DIGEST[:-1], DIGEST + "0", DIGEST.upper(), DIGEST + "\n"]
    bad += ["md5:" + DIGEST[7:], DIGEST[7:], "--yes", "sha256:" + "g" * 64, DIGEST.encode(), 0]
    for digest in bad:
        with pytest.raises(ValueError):
            hostclient.apply("remove-hooks", [], digest, spawn=spawn)
        if digest is not None:
            with pytest.raises(ValueError):
                _argv(["remove-hooks"], True, digest=digest)
    assert not spawn.calls


def _parsed(parser, words):
    """What the parser of bluevm-host makes of ``words``, None when it refuses them"""
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            return parser.parse_args(words)
        except SystemExit:
            return None


def _tables():
    """(words of the command, its table) for every command of SUBCOMMAND_ARGS"""
    for subcommand, table in hostclient.SUBCOMMAND_ARGS.items():
        if subcommand == "hugepages":
            for action, options in table.items():
                yield (subcommand, action), options
        else:
            yield (subcommand,), table


def test_bluevm_hostclient_agrees_with_parser():
    # For every set of options: the client builds a command line exactly
    # when bluevm-host takes it, and what the client adds is right too
    parser, _operations = hostcli.build_parser()
    built = refused = 0
    for command, options in _tables():
        pieces = []
        for name, check in options.items():
            pieces.append(([] if name == "TXID" else [name]) + ([VALUES[name]] if check else []))
        for chosen in itertools.product((False, True), repeat=len(pieces)):
            extra = [word for take, piece in zip(chosen, pieces) if take for word in piece]
            words = list(command) + extra
            args = _parsed(parser, words)
            if args is None:
                refused += 1
                _refused(words)
                continue
            built += 1
            changing = hasattr(args, "dry_run")
            args = _parsed(parser, _argv(words, True)[3:])
            assert args.json
            if changing:
                assert (args.dry_run, args.yes, args.expect_plan) == (True, False, None)
                args = _parsed(parser, _argv(words, True, digest=DIGEST)[3:])
                assert (args.dry_run, args.yes, args.expect_plan) == (False, True, DIGEST)
                assert args.json
            else:
                with pytest.raises(ValueError):
                    _argv(words, True, digest=DIGEST)
    assert (built, refused) == (23, 8)


def _parser_options(parser, words=()):
    """{words of a command: its long options and positional names} of an argparse parser"""
    found = {}
    names = set()
    for action in parser._actions:  # pylint: disable=protected-access
        if isinstance(action.choices, dict):
            for name, subparser in action.choices.items():
                found.update(_parser_options(subparser, words + (name,)))
        else:
            names.add(action.option_strings[-1] if action.option_strings else action.metavar)
    return found or {words: names}


def test_bluevm_hostclient_knows_every_option():
    # An option that bluevm-host gets later has to be decided about here
    parser, _operations = hostcli.build_parser()
    known = _parser_options(parser)
    known[("install-hooks",)].remove("--from-source")
    tables = {command: set(options) for command, options in _tables()}
    assert {command: names - COMMON for command, names in known.items()} == tables
    assert set(hostclient.SUBCOMMAND_ARGS) == set(hostcli.SUBCOMMANDS)
    assert set(VALUES) == {
        name for options in dict(_tables()).values() for name, check in options.items() if check
    }


###############
# helper_path #
###############


def _installation(tmp_path, prefix="/usr"):
    """A fake host with an installed bluevm-host"""
    build = fakes.SysfsBuilder(tmp_path / "root")
    build.write(prefix + "/bin/bluevm-host", "#!/usr/bin/python3 -IB\n", 0o755)
    return build


def _installed_path(build, prefix="/usr", privileged=True, **kwargs):
    kwargs.setdefault("trusted_uid", os.getuid())
    return hostclient.helper_path(privileged, prefix=prefix, fs=HostFS(build.root), **kwargs)


def test_bluevm_hostclient_helper_installed(tmp_path):
    build = _installation(tmp_path)
    for privileged in (True, False):
        assert _installed_path(build, privileged=privileged) == (HELPER, False)
        # The opt-in of the developer is about the checkout
        environ = {"BLUEVM_DEV_PKEXEC": "1"}
        assert _installed_path(build, privileged=privileged, environ=environ) == (HELPER, False)
    build = _installation(tmp_path / "opt", "/opt/blue vm")
    wanted = "/opt/blue vm/bin/bluevm-host"
    assert _installed_path(build, prefix="/opt/blue vm") == (wanted, False)


@pytest.mark.parametrize("mode", [0o700, 0o555, 0o610, 0o601], ids=oct)
def test_bluevm_hostclient_helper_modes(tmp_path, mode):
    # Root can run a file with any execute bit. When only the user cannot,
    # the failed start says so, not a text about a missing program.
    build = _installation(tmp_path)
    os.chmod(build.local(HELPER), mode)
    for privileged in (True, False):
        assert _installed_path(build, privileged=privileged) == (HELPER, False)


def _linked_directory(target):
    """/usr/bin is a link to ``target``; "/usr/real" is where the program really is"""

    def spoil(build):
        os.rename(build.local("/usr/bin"), build.local("/usr/real"))
        build.symlink("/usr/bin", target)

    return spoil


def _linked_program(build):
    os.rename(build.local(HELPER), build.local(HELPER + ".real"))
    build.symlink(HELPER, HELPER + ".real")


def _directory(build):
    build.remove(HELPER)
    build.mkdir(HELPER)


def _mode(path, mode):
    return lambda build: os.chmod(build.local(path), mode)


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda build: build.remove(HELPER), id="missing"),
        pytest.param(lambda build: build.remove("/usr/bin"), id="no directory"),
        pytest.param(_mode(HELPER, 0o775), id="group can write"),
        pytest.param(_mode(HELPER, 0o757), id="others can write"),
        pytest.param(_mode(HELPER, 0o644), id="not executable"),
        pytest.param(_mode("/usr/bin", 0o775), id="directory of a group"),
        pytest.param(_mode("/usr", 0o757), id="open top directory"),
        pytest.param(_directory, id="a directory"),
        pytest.param(_linked_program, id="a link"),
        pytest.param(_linked_directory("/usr/real"), id="below a link"),
        pytest.param(_linked_directory("bin"), id="below a loop"),
        pytest.param(_linked_directory("../../usr/real"), id="below a link out of the root"),
    ],
)
def test_bluevm_hostclient_helper_untrusted(tmp_path, spoil):
    build = _installation(tmp_path)
    spoil(build)
    for privileged in (True, False):
        with pytest.raises(hostclient.HelperUnavailable) as error:
            _installed_path(build, privileged=privileged, environ={"BLUEVM_DEV_PKEXEC": "1"})
        assert str(error.value) == (
            "/usr/bin/bluevm-host is missing, or it is not a program that only root can change."
        )


def test_bluevm_hostclient_helper_owner(tmp_path):
    build = _installation(tmp_path)
    with pytest.raises(hostclient.HelperUnavailable):
        _installed_path(build, trusted_uid=os.getuid() + 1)
    # By default only root is trusted; CI runs the tests as root
    assert inspect.signature(hostclient.helper_path).parameters["trusted_uid"].default == 0
    if os.getuid() == 0:
        assert hostclient.helper_path(True, prefix="/usr", fs=HostFS(build.root)) == (HELPER, False)
    else:
        with pytest.raises(hostclient.HelperUnavailable):
            hostclient.helper_path(True, prefix="/usr", fs=HostFS(build.root))


def test_bluevm_hostclient_helper_default_installed(tmp_path, monkeypatch):
    # An installed blueVM finds its own prefix, and looks at the real host
    monkeypatch.setattr(BuildConfig, "running_from_srcdir", False)
    monkeypatch.setattr(BuildConfig, "prefix", "/opt/bluevm")
    build = _installation(tmp_path, "/opt/bluevm")
    path = "/opt/bluevm/bin/bluevm-host"
    for privileged in (True, False):
        found = _installed_path(build, prefix=None, privileged=privileged)
        assert found == (path, False)
        with fakes.expect_violations("HostAccessForbidden"):
            with pytest.raises(hostrun.HostAccessForbidden):
                hostclient.helper_path(privileged)


def test_bluevm_hostclient_helper_checkout(tmp_path, monkeypatch):
    # The tests run from a source tree: without root its script may run. It is
    # the tree that virtinst comes from, never the current directory.
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        assert hostclient.helper_path(False) == (CHECKOUT, True)
    assert os.access(CHECKOUT, os.X_OK)
    refused = (
        "blueVM is running from a source tree; set BLUEVM_DEV_PKEXEC=1 to run this checkout "
        "as root."
    )
    for value in (None, "", "0", "true", "yes", "01", "1 ", "2"):
        environ = {} if value is None else {"BLUEVM_DEV_PKEXEC": value}
        assert hostclient.helper_path(False, environ=environ) == (CHECKOUT, True)
        with pytest.raises(hostclient.HelperUnavailable) as error:
            hostclient.helper_path(True, environ=environ)
        assert str(error.value) == refused
    assert hostclient.helper_path(True, environ={"BLUEVM_DEV_PKEXEC": "1"}) == (CHECKOUT, True)
    # By default the environment of this process decides
    spawn = fakes.FakeSpawn(answers=[(0, _json_text(), "")])
    for run in (
        lambda: hostclient.helper_path(True),
        lambda: hostclient.build_argv("check", [], True),
        lambda: hostclient.preview("check", [], spawn=spawn, privileged=True),
        lambda: hostclient.apply("remove-hooks", [], DIGEST, spawn=spawn),
    ):
        with pytest.raises(hostclient.HelperUnavailable, match="BLUEVM_DEV_PKEXEC"):
            run()
    assert not spawn.calls
    monkeypatch.setenv("BLUEVM_DEV_PKEXEC", "1")
    assert hostclient.helper_path(True) == (CHECKOUT, True)
    assert hostclient.build_argv("check", [], True) == PKEXEC + [CHECKOUT, "check", "--json"]
    with pytest.raises(hostclient.HelperUnavailable):
        hostclient.helper_path(True, environ={})
    # Another tree
    environ = {"BLUEVM_DEV_PKEXEC": "1"}
    assert hostclient.helper_path(True, srcdir="/src", environ=environ) == (
        "/src/bluevm-host",
        True,
    )


############
# Spawning #
############


def test_bluevm_hostclient_spawn_arguments(monkeypatch, opt_in):  # pylint: disable=unused-argument
    # The whole call, for each kind of run. A run as root has no time limit,
    # because only the limit could end it while it changes the host.
    monkeypatch.setenv("LANG", "C.UTF-8")
    spawn = fakes.FakeSpawn(answers=[(0, _json_text(), "")] * 5)
    results = [
        hostclient.preview("install-hooks", [], spawn=spawn),
        hostclient.preview("history", [], spawn=spawn),
        hostclient.preview("install-hooks", [], spawn=spawn, privileged=True),
        hostclient.preview("check", [], spawn=spawn, privileged=True),
        hostclient.apply("install-hooks", [], DIGEST, spawn=spawn),
    ]
    as_root = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    }
    as_user = dict(as_root, timeout=120)
    assert spawn.calls == [
        ([CHECKOUT, "install-hooks", "--dry-run", "--json"], as_user),
        ([CHECKOUT, "history", "--json"], as_user),
        (PKEXEC + [CHECKOUT, "install-hooks", "--dry-run", "--json"], as_root),
        (PKEXEC + [CHECKOUT, "check", "--json"], as_root),
        (PKEXEC + [CHECKOUT, "install-hooks"] + CONFIRM, as_root),
    ]
    assert hostclient.PREVIEW_TIMEOUT == 120
    for result in results:
        assert (result.exit_code, result.data, result.message) == (0, ANSWER, None)


def _environment(run):
    """The environment that ``run(spawn)`` gives to the child"""
    spawn = fakes.FakeSpawn(answers=[(0, _json_text(), "")])
    run(spawn)
    assert len(spawn.calls) == 1
    return spawn.calls[0][1]["env"]


def test_bluevm_hostclient_environment(monkeypatch, opt_in):  # pylint: disable=unused-argument
    # A fixed PATH and the caller's locale, and nothing else of the caller.
    # The foreign values are harmless, so that only the names keep them out.
    locale = {
        "LANG": "id_ID.UTF-8",
        "LANGUAGE": "id:en_GB:en",
        "LC_ALL": "C.UTF-8",
        "LC_MESSAGES": "",
        "LC_TIME": "de_DE.UTF-8@euro",
        "LC_IDENTIFICATION": "en_GB",
    }
    foreign = ("PATH", "HOME", "SHELL", "DISPLAY", "PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD")
    foreign += ("LINGUAS", "LANGUAGES", "XLC_ALL", "lc_all", "LC", "BASH_ENV")
    for name in foreign:
        monkeypatch.setenv(name, "foreign")
    for name, value in locale.items():
        monkeypatch.setenv(name, value)
    before = dict(os.environ)
    wanted = dict(locale, PATH="/usr/bin:/bin")
    for run in (
        lambda spawn: hostclient.preview("history", [], spawn=spawn),
        lambda spawn: hostclient.apply("remove-hooks", [], DIGEST, spawn=spawn),
    ):
        assert _environment(run) == wanted
    assert dict(os.environ) == before


@pytest.mark.parametrize("name", ["LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES"])
def test_bluevm_hostclient_environment_refused(monkeypatch, name):
    # pkexec ends with 127 before it asks when a value holds one of these
    # [F: 6.3]; without the variable the texts are only in another language
    monkeypatch.setenv("LC_TIME", "id_ID.UTF-8")
    for value in ("en/x", "/", "../en", "a..b", "en_US%s", "%", "id:en/x"):
        monkeypatch.setenv(name, value)
        assert _environment(lambda spawn: hostclient.preview("history", [], spawn=spawn)) == {
            "PATH": "/usr/bin:/bin",
            "LC_TIME": "id_ID.UTF-8",
        }


CHILD = """
import json, os, sys

answer = {"format": 1, "argv": sys.argv[1:], "environ": dict(os.environ), "input": sys.stdin.read()}
print(json.dumps(answer))
print("a note", file=sys.stderr)
sys.exit(6)
"""


def test_bluevm_hostclient_real_child(monkeypatch, opt_in):  # pylint: disable=unused-argument
    # subprocess.run() takes the arguments of the client as they are
    def spawn(argv, **kwargs):
        return subprocess.run([sys.executable, "-c", CHILD] + argv, check=False, **kwargs)

    # LC_ALL also keeps Python from setting LC_CTYPE in the child by itself
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("PYTHONPATH", "/nonexistent")
    for result, argv in (
        (hostclient.preview("history", [], spawn=spawn), [CHECKOUT, "history", "--json"]),
        (
            hostclient.apply("remove-vfio", [], DIGEST, spawn=spawn),
            PKEXEC + [CHECKOUT, "remove-vfio"] + CONFIRM,
        ),
    ):
        assert (result.exit_code, result.stderr, result.message) == (6, "a note\n", None)
        assert result.data == {
            "format": 1,
            "argv": argv,
            "environ": {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
            "input": "",
        }


def test_bluevm_hostclient_killed_child(opt_in):  # pylint: disable=unused-argument
    # pkexec becomes bluevm-host through execv(), and so does this child with
    # its program: nothing turns the signal that ends it into an exit status
    becomes = "import os, sys; os.execv(sys.executable, [sys.executable, '-c', sys.argv[1]])"
    dies = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"

    def spawn(_argv, **kwargs):
        return subprocess.run([sys.executable, "-c", becomes, dies], check=False, **kwargs)

    result = hostclient.apply("remove-vfio", [], DIGEST, spawn=spawn)
    assert (result.exit_code, result.data, result.stderr) == (-9, None, "")
    assert (result.cancelled, result.not_authorized) == (False, False)
    assert result.message == "bluevm-host gave no usable answer (exit status -9)."


def test_bluevm_hostclient_default_spawn(monkeypatch):
    # In the test suite the default raises before it starts anything; on a
    # real host it is subprocess.run() and gives every exit status back
    argv = [sys.executable, "-c", "import sys; print('out'); sys.exit(7)"]
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(hostrun.HostAccessForbidden) as caught:
            hostclient.default_spawn(argv, stdout=subprocess.PIPE)
    assert str(caught.value).endswith(" would start " + sys.executable)
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(hostrun.HostAccessForbidden):
            hostclient.preview("history", [])
    monkeypatch.setattr(hostclient, "tripwire_armed", lambda: False)
    proc = hostclient.default_spawn(argv, stdout=subprocess.PIPE)
    assert (proc.args, proc.returncode, proc.stdout, proc.stderr) == (argv, 7, b"out\n", None)
    # The default is the one that runs without a spawn
    spawn = fakes.FakeSpawn(answers=[(0, _json_text(), "")])
    monkeypatch.setattr(hostclient, "default_spawn", spawn)
    assert hostclient.preview("history", []).data == ANSWER
    assert len(spawn.calls) == 1


def test_bluevm_hostclient_ends_no_child():
    # The client never gets hold of a process that it could signal, and
    # knows no shell: these are all the names it takes from the two modules
    tree = ast.parse(inspect.getsource(hostclient))
    used = {"os": set(), "subprocess": set()}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            used.get(node.value.id, set()).add(node.attr)
        if isinstance(node, ast.ImportFrom):
            assert node.module not in used
        if isinstance(node, ast.keyword):
            assert node.arg not in ("shell", "preexec_fn", "executable")
    assert used == {
        "os": {"environ", "path"},
        "subprocess": {"DEVNULL", "PIPE", "TimeoutExpired", "run"},
    }


###########
# Answers #
###########

NOT_AUTHORIZED = "Not authorized, or pkexec is missing."
PKEXEC_MESSAGES = {
    "cancelled": "Authentication was cancelled.",
    "wrong-password": NOT_AUTHORIZED
    + " Details: Error executing command as another user: Not authorized",
    "no-agent": NOT_AUTHORIZED
    + " Details: Error executing command as another user: No authentication agent found.",
    "refused-value": NOT_AUTHORIZED
    + " Details: The value for environment variable LANGUAGE contains suspicious content",
    "missing-helper": NOT_AUTHORIZED
    + " Details: Error accessing /usr/bin/bluevm-host: No such file or directory",
}


def _as_root(spawn):
    """A result of each kind of run through pkexec"""
    return [
        hostclient.preview("check", [], spawn=spawn, privileged=True),
        hostclient.preview("remove-vfio", [], spawn=spawn, privileged=True),
        hostclient.apply("remove-vfio", [], DIGEST, spawn=spawn),
    ]


@pytest.mark.parametrize("name", sorted(fakes.PKEXEC_ANSWERS))
def test_bluevm_hostclient_pkexec_exit(opt_in, name):  # pylint: disable=unused-argument
    # pkexec did not start bluevm-host, and its own words say why
    code, stderr = fakes.PKEXEC_ANSWERS[name]
    for result in _as_root(fakes.FakeSpawn(answers=[name] * 3)):
        assert (result.exit_code, result.data, result.stderr) == (code, None, stderr)
        assert result.cancelled is (code == 126)
        assert result.not_authorized is (code == 127)
        assert result.message == PKEXEC_MESSAGES[name]
    # Without pkexec the two numbers mean nothing special
    result = hostclient.preview("history", [], spawn=fakes.FakeSpawn(answers=[name]))
    assert (result.exit_code, result.data) == (code, None)
    assert (result.cancelled, result.not_authorized) == (False, False)
    assert result.message.startswith(
        "bluevm-host gave no usable answer (exit status %d). Details: " % code
    )


def test_bluevm_hostclient_pkexec_details(opt_in):  # pylint: disable=unused-argument
    # The last line that says something, and none when there is none
    closing = "This incident has been reported.\n"
    for stderr, details in (
        ("", None),
        ("\n \n", None),
        (closing, None),
        ("first\nlast\n", "last"),
        ("last", "last"),
        ("first\n  last \r\n\n" + closing + "\n", "last"),
        ("a\x1b[2Jb\x85c\n", "a\\x1b[2Jb\\x85c"),
        (b"\xff broken\n", "\ufffd broken"),
    ):
        for result in _as_root(fakes.FakeSpawn(answers=[(127, "", stderr)] * 3)):
            text = "" if details is None else " Details: " + details
            assert result.message == NOT_AUTHORIZED + text
    # 126 has one meaning, so its text needs no details
    for result in _as_root(fakes.FakeSpawn(answers=[(126, "", "some text\n")] * 3)):
        assert result.message == "Authentication was cancelled."


def test_bluevm_hostclient_pkexec_stdout(opt_in):  # pylint: disable=unused-argument
    # The status alone says that pkexec did not start bluevm-host, which
    # never uses these two itself: what is on stdout is no answer of it
    for code in (126, 127):
        for result in _as_root(fakes.FakeSpawn(answers=[(code, _json_text(), "")] * 3)):
            assert (result.exit_code, result.data) == (code, None)
            assert (result.cancelled, result.not_authorized) == (code == 126, code == 127)


def test_bluevm_hostclient_pkexec_missing(opt_in):  # pylint: disable=unused-argument
    # The shell would say 127 for it, and so does the client
    error = FileNotFoundError(2, "No such file or directory", "/usr/bin/pkexec")
    for result in _as_root(fakes.FakeSpawn(answers=[error] * 3)):
        assert (result.exit_code, result.data) == (127, None)
        assert (result.cancelled, result.not_authorized) == (False, True)
        assert result.message == (
            NOT_AUTHORIZED + " Details: [Errno 2] No such file or directory: '/usr/bin/pkexec'"
        )


def test_bluevm_hostclient_not_started(opt_in):  # pylint: disable=unused-argument
    # A program that cannot start has changed nothing, and the GUI says so
    errors = [
        PermissionError(13, "Permission denied", "/usr/bin/pkexec"),
        OSError(8, "Exec format error", "/usr/bin/pkexec"),
        BlockingIOError(11, "Resource temporarily unavailable"),
    ]
    for error in errors:
        spawn = fakes.FakeSpawn(answers=[error] * 2)
        for run in (
            lambda spawn=spawn: hostclient.apply("remove-vfio", [], DIGEST, spawn=spawn),
            lambda spawn=spawn: hostclient.preview("history", [], spawn=spawn),
        ):
            with pytest.raises(hostclient.HelperUnavailable) as caught:
                run()
            assert str(caught.value) == "Could not start bluevm-host: %s" % error
            assert caught.value.__cause__ is error
    # Only pkexec can be missing without the package being broken
    error = FileNotFoundError(2, "No such file or directory", CHECKOUT)
    with pytest.raises(hostclient.HelperUnavailable) as caught:
        hostclient.preview("history", [], spawn=fakes.FakeSpawn(answers=[error]))
    assert str(caught.value) == "Could not start bluevm-host: %s" % error
    # printable(): a name cannot hide a part of the message
    error = OSError(5, "Input/output\x1b[2J error")
    with pytest.raises(hostclient.HelperUnavailable) as caught:
        hostclient.preview("history", [], spawn=fakes.FakeSpawn(answers=[error]))
    assert str(caught.value) == (
        "Could not start bluevm-host: [Errno 5] Input/output\\x1b[2J error"
    )


def test_bluevm_hostclient_lost_answer(opt_in):  # pylint: disable=unused-argument
    # Nobody but root can signal the helper once it runs. That error names no
    # file and reaches the GUI, which must not say that nothing was started.
    error = PermissionError(1, "Operation not permitted")
    spawn = fakes.FakeSpawn(answers=[error] * 3)
    for run in (
        lambda: hostclient.apply("remove-vfio", [], DIGEST, spawn=spawn),
        lambda: hostclient.preview("remove-vfio", [], spawn=spawn, privileged=True),
        lambda: hostclient.preview("history", [], spawn=spawn),
    ):
        with pytest.raises(PermissionError) as caught:
            run()
        assert caught.value is error


# It waits until somebody has tried to end it, and makes its change after that
CHANGES_LATER = """
import os, sys, time

refused, changed = sys.argv[1:]
for _attempt in range(1000):
    if os.path.exists(refused):
        time.sleep(0.2)
        os.mkdir(changed)
        break
    time.sleep(0.01)
"""


@pytest.mark.usefixtures("opt_in")
def test_bluevm_hostclient_lost_answer_child(monkeypatch, tmp_path):
    # Where that error comes from: the client fails while it waits, and
    # subprocess.run() cannot end a helper that runs as root, but waits for
    # it all the same. When the error arrives the helper has made its change.
    refused, changed = tmp_path / "refused", tmp_path / "changed"

    def communicate(*_args, **_kwargs):
        raise MemoryError

    def kill(_pid, _signum):
        refused.mkdir()
        raise PermissionError(1, "Operation not permitted")

    def spawn(_argv, **kwargs):
        argv = [sys.executable, "-c", CHANGES_LATER, str(refused), str(changed)]
        return hostclient.default_spawn(argv, **kwargs)

    monkeypatch.setattr(hostclient, "tripwire_armed", lambda: False)
    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    monkeypatch.setattr(os, "kill", kill)
    with pytest.raises(PermissionError):
        hostclient.apply("remove-vfio", [], DIGEST, spawn=spawn)
    assert changed.exists()


def test_bluevm_hostclient_timeout():
    spawn = fakes.FakeSpawn(answers=[subprocess.TimeoutExpired([CHECKOUT], 120)])
    with pytest.raises(hostclient.HelperUnavailable) as caught:
        hostclient.preview("history", [], spawn=spawn)
    assert str(caught.value) == "bluevm-host did not answer within 120 seconds."


def test_bluevm_hostclient_helper_exit(opt_in):  # pylint: disable=unused-argument
    # The exit status and the JSON of bluevm-host arrive as they are. Only an
    # error has a message: refusals are in the plan, a restore in the result.
    changed = "The plan changed: it is sha256:1 now, not sha256:0."
    for code, fields, message in (
        (hostcli.EXIT_OK, {"result": {"state": "applied"}}, None),
        (hostcli.EXIT_FAILED_RESTORED, {"result": {"state": "failed-restored"}}, None),
        (hostcli.EXIT_REFUSED, {"plan": {"refusals": [{"code": "busy"}]}}, None),
        (
            hostcli.EXIT_PLAN_CHANGED,
            {"plan": {"digest": "sha256:1"}, "error": {"code": "x", "message": changed}},
            changed,
        ),
        (hostcli.EXIT_ERROR, {"error": {"code": "error", "message": "Interrupted"}}, "Interrupted"),
    ):
        text = _json_text(exit=code, **fields)
        for result in _as_root(fakes.FakeSpawn(answers=[(code, text, "a warning\n")] * 3)):
            assert (result.exit_code, result.data) == (code, dict(ANSWER, exit=code, **fields))
            assert (result.cancelled, result.not_authorized) == (False, False)
            assert (result.stderr, result.message) == ("a warning\n", message)


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "Traceback (most recent call last):\n",
        '{"format": 1, "exit": 0',
        '{"format": 1}{"format": 1}',
        'note\n{"format": 1}',
        '{"format": 2, "exit": 0}',
        '{"format": "1", "exit": 0}',
        '{"exit": 0}',
        "[1]",
        "1",
        "null",
        b'{"format": 1, "text": "\xff"}',
        "[" * 100000,
    ],
    ids=lambda value: repr(value)[:24],
)
def test_bluevm_hostclient_bad_json(opt_in, stdout):  # pylint: disable=unused-argument
    # Whatever the exit status says, nothing that cannot be read is a success
    for code in (0, 1, 8, -9):
        results = _as_root(fakes.FakeSpawn(answers=[(code, stdout, "")] * 3))
        for result in results:
            assert (result.exit_code, result.data) == (code, None)
            assert result.message == ("bluevm-host gave no usable answer (exit status %d)." % code)
    spawn = fakes.FakeSpawn(answers=[(1, stdout, "first\nImportError: no\x1b module\n")])
    result = hostclient.preview("history", [], spawn=spawn)
    assert result.message == (
        "bluevm-host gave no usable answer (exit status 1). Details: ImportError: no\\x1b module"
    )


def test_bluevm_hostclient_progress(opt_in):  # pylint: disable=unused-argument
    # What bluevm-host says while it works is not why it ended
    working = "".join(
        hostcli.PROGRESS_PREFIX + line + "\n"
        for line in ("Building the boot image for 7.1. This can take several minutes.", "Wait.")
    )
    for stderr, details in (
        (working, ""),
        ("MemoryError\n" + working, " Details: MemoryError"),
        (working + "MemoryError\n" + working, " Details: MemoryError"),
    ):
        for result in _as_root(fakes.FakeSpawn(answers=[(-9, "", stderr)] * 3)):
            assert result.stderr == stderr
            assert result.message == (
                "bluevm-host gave no usable answer (exit status -9)." + details
            )


def test_bluevm_hostclient_result():
    result = hostclient.HelperResult(0)
    assert [getattr(result, name) for name in hostclient.HelperResult.__slots__] == [
        0,
        None,
        "",
        False,
        False,
    ]
    assert not hasattr(result, "__dict__")
    text = "<HelperResult exit_code=126 cancelled=True not_authorized=False>"
    assert repr(hostclient.HelperResult(126, cancelled=True)) == text


def test_bluevm_hostclient_log(caplog):
    # The debug log of the GUI holds the command line, what came on stderr and
    # why the answer cannot be read
    caplog.set_level(logging.DEBUG, logger="virtinst")
    answers = [(3, "no JSON", "line 1\nline 2\n"), (0, '{"format": 2}', "")]
    spawn = fakes.FakeSpawn(answers=answers)
    for _answer in answers:
        hostclient.preview("history", [], spawn=spawn)
    lines = [record.getMessage() for record in caplog.records]
    assert "Running %s history --json" % CHECKOUT in lines
    assert "bluevm-host ended with exit status 3, stderr 'line 1\\nline 2\\n'" in lines
    with pytest.raises(ValueError) as caught:
        json.loads("no JSON")
    assert "No JSON from bluevm-host: %s" % caught.value in lines
    assert "Unknown JSON from bluevm-host" in lines


###########
# Reading #
###########


def _with_journal(tmp_path, text):
    build = fakes.SysfsBuilder(tmp_path / "root")
    build.write(txn.JOURNAL, text)
    return build


def _user_view(root):
    """The files of the host as a normal user sees them"""
    return HostFS(root, deny=hostrun.ROOT_ONLY_PATHS)


def test_bluevm_hostclient_history(tmp_path):
    # Every state comes through, also those that only the journal knows
    states = txn.JOURNAL_STATES
    assert {"applied", "interrupted", "lost", "invalid"} <= set(states)
    entries = [
        {
            "txid": "20261221T1015%02dZ-install-hooks-%04x" % (index, index),
            "operation": "install-hooks",
            "state": state,
            "created": "2026-12-21T10:15:%02dZ" % index,
            "reboot_required": state == "lost",
        }
        for index, state in enumerate(states)
    ]
    build = _with_journal(tmp_path, json.dumps({"format": 1, "transactions": entries}))
    assert hostclient.read_history(_user_view(build.root)) == entries


def test_bluevm_hostclient_history_missing(tmp_path):
    # Nothing was ever changed: no file, no directory, or no /var/lib at all
    build = fakes.SysfsBuilder(tmp_path / "root")
    assert hostclient.read_history(_user_view(build.root)) == []
    build.mkdir(txn.TRANSACTIONS, 0o700)
    assert hostclient.read_history(_user_view(build.root)) == []
    build = fakes.SysfsBuilder(tmp_path / "other")
    build.write(txn.STATE_DIR, "a file")
    assert hostclient.read_history(_user_view(build.root)) == []


def test_bluevm_hostclient_history_unreadable(tmp_path):
    # An unreadable journal is no empty one
    build = _with_journal(tmp_path, "{")
    for text in ("{", "[]", '{"format": 2, "transactions": []}', '{"format": 1}', "\0"):
        build.write(txn.JOURNAL, text)
        with pytest.raises(txn.JournalUnreadable, match="journal.json is not valid"):
            hostclient.read_history(_user_view(build.root))
    denied = HostFS(build.root, deny=[(txn.JOURNAL, "file")])
    build.write(txn.JOURNAL, json.dumps({"format": 1, "transactions": []}))
    assert hostclient.read_history(_user_view(build.root)) == []
    with pytest.raises(txn.JournalUnreadable) as caught:
        hostclient.read_history(denied)
    assert str(caught.value).startswith("/var/lib/bluevm/journal.json cannot be read: ")
    build.remove(txn.JOURNAL)
    build.mkdir(txn.JOURNAL)
    with pytest.raises(txn.JournalUnreadable, match="cannot be read"):
        hostclient.read_history(_user_view(build.root))
    # HostFS raises ValueError for a link that leads out of the host
    build.remove(txn.JOURNAL)
    build.symlink(txn.JOURNAL, "../../../../journal.json")
    with pytest.raises(txn.JournalUnreadable, match="cannot be read"):
        hostclient.read_history(_user_view(build.root))

    def broken(_path):
        raise OSError(5, "Input/output\x1b[2J error")

    with pytest.raises(txn.JournalUnreadable, match=r"\[Errno 5\] Input/output\\x1b\[2J error$"):
        hostclient.read_history(types.SimpleNamespace(read_bytes=broken))


def _fields(result):
    return tuple(vars(result).values())


def test_bluevm_hostclient_check_results():
    results = [
        hostcheck.CheckResult("kvm", hostcheck.STATUS_OK, "KVM", "It works."),
        hostcheck.CheckResult("nested", hostcheck.STATUS_INFO, "Nested", "2\nlines", note=True),
        hostcheck.CheckResult(
            "iommu-params", hostcheck.STATUS_ERROR, "IOMMU", "It is off.", "Do it.", "setup-iommu"
        ),
        hostcheck.CheckResult("hook", hostcheck.STATUS_INFO, "Hook", "Needs root.", "Try root."),
    ]
    data = json.loads(json.dumps(hostcli.check_json(results)))
    read = hostclient.check_results(data)
    assert [_fields(result) for result in read] == [_fields(result) for result in results]
    # The page counts them once more. Without its note, a complete answer
    # would be a check that could not be completed.
    assert hostcheck.summarize(read) == (data["summary"]["status"], data["summary"]["text"])
    assert hostcheck.summarize(read[:2]) == (hostcheck.STATUS_OK, "No problems found.")
    assert "could not be completed" in hostcheck.summarize(read[3:])[1]
    # A failed run has no results, which is not the same as none to report
    with pytest.raises(KeyError):
        hostclient.check_results({"format": 1, "error": {"code": "error", "message": "x"}})


def test_bluevm_hostclient_gui_actions():
    # setup-vfio stays out of the GUI until H-9 is verified (SEC-21)
    assert hostclient.GUI_ACTIONS == {
        "install-hooks": True,
        "rollback": True,
        "setup-iommu": True,
        "setup-looking-glass": False,
        "setup-vfio": False,
    }
    assert set(hostclient.GUI_ACTIONS) < set(hostcli.SUBCOMMANDS)


###########################
# With bluevm-host itself #
###########################


def _reference(tmp_path):
    """The reference host before any setup, as root sees it"""
    env = fakes.make_env(tmp_path, connect=fakes.reference_connect())
    fakes.SysfsBuilder(env.root, env).reference_host(fresh=True)
    return env


def test_bluevm_hostclient_fake_spawn(tmp_path, opt_in):  # pylint: disable=unused-argument
    # The stand-in of this file: bluevm-host runs as root behind pkexec and
    # otherwise as a normal user, who sees the same host at the same time
    env = _reference(tmp_path)
    user = fakes.user_env(env)
    assert (env.euid, user.euid, user.root, user.clock) == (0, 1000, env.root, env.clock)
    spawn = fakes.FakeSpawn(env, answers=[None, "cancelled", (3, b"[]", "text")])
    results = [
        hostclient.preview("check", ["--setup-only"], spawn=spawn, privileged=privileged)
        for privileged in (False, True, True, True, False)
    ]
    assert [result.exit_code for result in results][1:3] == [126, 3]
    assert [result.data and result.data["privileged"] for result in results] == [
        False,
        None,
        None,
        True,
        False,
    ]
    assert not spawn.answers
    assert [argv[0] == PKEXEC[0] for argv, _kwargs in spawn.calls] == [
        False,
        True,
        True,
        True,
        False,
    ]


def test_bluevm_hostclient_reads_images(tmp_path, opt_in):  # pylint: disable=unused-argument
    # The check of root says that it takes long, which is no error
    env = fakes.make_env(tmp_path, connect=fakes.reference_connect())
    fakes.SysfsBuilder(env.root, env).reference_host(fresh=False)
    line = hostcli.PROGRESS_PREFIX + "Reading the boot images; this can take a minute.\n"
    spawn = fakes.FakeSpawn(env)
    answer = hostclient.preview("check", [], spawn=spawn, privileged=True)
    assert (answer.stderr, answer.message) == (line, None)
    titles = [result.title for result in hostclient.check_results(answer.data)]
    assert "The rescue entry is the fallback" in titles
    # A normal user cannot read them
    answer = hostclient.preview("check", ["--setup-only"], spawn=spawn)
    assert (answer.stderr, answer.message) == ("", None)


def _hook_check(answer):
    assert answer.message is None
    [result] = [
        result for result in hostclient.check_results(answer.data) if result.check_id == "hook"
    ]
    return result


def test_bluevm_hostclient_flow(tmp_path, opt_in):  # pylint: disable=unused-argument
    # What the GUI does to install the hook and to take it back
    env = _reference(tmp_path)
    spawn = fakes.FakeSpawn(env)
    before = fakes.host_tree(env.root)

    def history():
        return [
            (entry["txid"], entry["state"])
            for entry in hostclient.read_history(_user_view(env.root))
        ]

    shown = hostclient.preview("install-hooks", [], spawn=spawn)
    assert (shown.exit_code, shown.message) == (hostcli.EXIT_OK, None)
    assert (shown.data["dry_run"], shown.data["privileged"]) == (True, False)
    digest = shown.data["plan"]["digest"]

    # Another plan than the one that the user has seen: nothing happens, and
    # the answer has the present one
    result = hostclient.apply("install-hooks", [], DIGEST, spawn=spawn)
    assert result.exit_code == hostcli.EXIT_PLAN_CHANGED
    assert result.data["plan"]["digest"] == digest
    assert result.message == "The plan changed: it is %s now, not %s." % (digest, DIGEST)
    assert (history(), fakes.host_tree(env.root)) == ([], before)

    # Nor when the user closes the password dialog; the plan stays valid
    spawn.answers.append("cancelled")
    assert hostclient.apply("install-hooks", [], digest, spawn=spawn).cancelled
    assert (history(), fakes.host_tree(env.root)) == ([], before)

    result = hostclient.apply("install-hooks", [], digest, spawn=spawn)
    assert (result.exit_code, result.message) == (hostcli.EXIT_OK, None)
    assert result.data["privileged"]
    txid = result.data["result"]["txid"]
    assert history() == [(txid, "applied")]

    # Only root can see the hook, so the check runs once as root
    result = _hook_check(hostclient.preview("check", ["--setup-only"], spawn=spawn))
    assert (result.status, result.note) == (hostcheck.STATUS_INFO, False)
    answer = hostclient.preview("check", [], spawn=spawn, privileged=True)
    assert _hook_check(answer).status == hostcheck.STATUS_OK
    assert answer.data["complete_view"]
    assert [item["id"] for item in answer.data["results"]][:2] == ["kvm", "nested"]

    # Nor can a normal user read the record that a rollback needs
    result = hostclient.preview("rollback", [txid], spawn=spawn)
    assert (result.exit_code, result.data["plan"]) == (hostcli.EXIT_NEEDS_ROOT, None)
    assert result.message.startswith("Needs root")
    shown = hostclient.preview("rollback", [txid], spawn=spawn, privileged=True)
    assert (shown.exit_code, shown.message) == (hostcli.EXIT_OK, None)
    assert history() == [(txid, "applied")]
    result = hostclient.apply("rollback", [txid], shown.data["plan"]["digest"], spawn=spawn)
    assert (result.exit_code, result.message) == (hostcli.EXIT_OK, None)
    assert history() == [(txid, "rolled-back")]
    assert fakes.host_tree(env.root) == before


@pytest.mark.usefixtures("opt_in")
@pytest.mark.parametrize("words", CHANGES, ids=" ".join)
def test_bluevm_hostclient_dry_run_as_user(tmp_path, words):
    # The user sees the plan that root makes, and gives the password once.
    # Only a rollback needs root for its plan too, because nobody else can
    # read the record (P4-10, section 3.9).
    spawn = fakes.FakeSpawn(_reference(tmp_path))
    user, root = [
        hostclient.preview(words[0], words[1:], spawn=spawn, privileged=privileged)
        for privileged in (False, True)
    ]
    assert root.exit_code != hostcli.EXIT_NEEDS_ROOT
    if words[0] == "rollback":
        assert (user.exit_code, user.data["plan"]) == (hostcli.EXIT_NEEDS_ROOT, None)
        assert user.message.startswith("Needs root")
    else:
        assert user.exit_code == root.exit_code
        assert user.data["plan"]["digest"] == root.data["plan"]["digest"]


def _intel_without_iommu(builder):
    builder.cpu("GenuineIntel")
    builder.remove("/sys/firmware/acpi/tables/IVRS")
    builder.acpi_table("DMAR")
    for name in os.listdir(builder.local("/sys/kernel/iommu_groups")):
        builder.remove("/sys/kernel/iommu_groups/" + name)


def test_bluevm_hostclient_offered_actions(tmp_path, opt_in):  # pylint: disable=unused-argument
    # GUI_ACTIONS decides about every action that the checks offer, and the
    # client can run each of them
    def offered(env):
        spawn = fakes.FakeSpawn(env)
        answer = hostclient.preview("check", ["--setup-only"], spawn=spawn, privileged=True)
        return {result.action for result in hostclient.check_results(answer.data)} - {None}

    env = _reference(tmp_path)
    seen = offered(env)
    assert seen == {"install-hooks", "setup-vfio"}
    other = _reference(tmp_path / "intel")
    _intel_without_iommu(fakes.SysfsBuilder(other.root, other))
    seen |= offered(other)
    # The computer went off in the middle of a change
    env.faults.at("runner:before", path="*try-reload-or-restart*", crash=True)
    fakes.run_cli(env, ["install-hooks", "--yes"], expect_crash=True)
    env = fakes.recover(env.faults.frozen)
    seen |= offered(env)
    # The owner starts setup-looking-glass, no check
    assert seen == set(hostclient.GUI_ACTIONS) - {"setup-looking-glass"}

    # Its rollback, as the page offers it: the journal has the transaction
    [entry] = hostclient.read_history(_user_view(env.root))
    assert entry["state"] in txn.OPEN_STATES
    spawn = fakes.FakeSpawn(env)
    shown = hostclient.preview("rollback", [entry["txid"]], spawn=spawn, privileged=True)
    digest = shown.data["plan"]["digest"]
    result = hostclient.apply("rollback", [entry["txid"]], digest, spawn=spawn)
    assert (result.exit_code, result.data["result"]["state"]) == (hostcli.EXIT_OK, "rolled-back")
    assert "rollback" not in offered(env)
