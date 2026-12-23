# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/hooks.py: install-hooks and remove-hooks with
their crash matrices, the reload of libvirt, and the checks host-devices,
domain-guard, hook and selinux-hooks (sections 4.2 and 6.3 of
docs/rancangan/FASE4-BLUEVM-HOST.md).

The self-test runs the copy that install-hooks wrote into the fake root.
The VMs of domain-guard live on test-driver connections of their own.
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison

import ast
import contextlib
import errno
import fcntl
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import tempfile

import libvirt
import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hooks, hostcli, hostrun, hostwrite, provisioning, qemuhook
from virtinst.bluevm import setupcheck, txn, vfio
from virtinst.bluevm.detect import PCIAddress
from virtinst.bluevm.hostcheck import CheckResult
from virtinst.bluevm.profile import BLUEVM_XMLNS
from virtinst.connection import VirtinstConnection

HOOKS = "/etc/libvirt/hooks"
QEMU_D = HOOKS + "/qemu.d"
HOOK = QEMU_D + "/bluevm"
SOURCE = fakes.CODE_DIR + "/virtinst/bluevm/qemuhook.py"
STRAY = QEMU_D + "/.bluevm-bluevm.0011ff33.tmp"
STATE = "/var/lib/bluevm"

INSTALL = ("install-hooks", "--yes")
REMOVE = ("remove-hooks", "--yes")
UNIT = "virtqemud.service"
OLD_UNIT = "libvirtd.service"
RELOAD = ["/usr/bin/systemctl", "try-reload-or-restart", UNIT]
SELF_TEST = [HOOK, "--self-test"]

IGPU = fakes.SysfsBuilder.IGPU
RTX = fakes.SysfsBuilder.RTX
RTX_AUDIO = fakes.SysfsBuilder.RTX_AUDIO
NVME = fakes.SysfsBuilder.NVME
USB = fakes.SysfsBuilder.USB
NIC = fakes.SysfsBuilder.NIC
UUIDS = tuple("0000000%d-1111-2222-3333-444444444444" % number for number in range(1, 4))

OK, NOTE = "ok", "note"
WARNING, ERROR, INFO = "warning", "error", "info"

PACKAGED = fakes.code_files()[fakes.HOOK_SOURCE]
SHA256 = hashlib.sha256(PACKAGED).hexdigest()
# Blue VM's too, and it runs: an older version of the hook
OLD_HOOK = PACKAGED + b"\n# an older version\n"
FOREIGN = b"#!/bin/sh\nexit 0\n"


#########
# Hosts #
#########


class Libvirt:
    """
    env.connect() and the connection it gives. Each question about the VMs
    gets the next of ``answers``: the names of the VMs that are starting,
    or their Domains, or an exception, or a function that gives one of
    these. After the last one no VM is starting. ``names`` is {uuid: name}.
    No question may come while a ledger lock is held.
    """

    def __init__(self, *answers, names=None):
        self.answers = list(answers)
        self.names = names or {}
        self.asked = []
        self.env = None

    def _ask(self, what):
        assert self.env is None or not self.env.ledger.held, "libvirt under the ledger lock"
        self.asked.append(what)

    def __call__(self):
        self._ask("connect")
        return self

    def listAllDomains(self, _flags=0):
        self._ask("list")
        answer = self.answers.pop(0) if self.answers else ()
        if callable(answer):
            answer = answer() or ()  # pylint: disable=not-callable
        if isinstance(answer, Exception):
            raise answer
        paused = [libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PAUSED_USER]
        starting = [libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PAUSED_STARTING_UP]
        return [Domain("gone", _error(libvirt.VIR_ERR_NO_DOMAIN)), Domain("paused", paused)] + [
            item if isinstance(item, Domain) else Domain(item, starting) for item in answer
        ]

    def lookupByUUIDString(self, uuid):
        self._ask(uuid)
        if uuid not in self.names:
            raise _error(libvirt.VIR_ERR_NO_DOMAIN)
        return Domain(self.names[uuid])


def _error(code):
    """A libvirtError with an error code, which only libvirt itself can set"""
    error = libvirt.libvirtError("libvirt error %d" % code)
    error.get_error_code = lambda: code
    return error


class Domain:
    """What a connection says of a VM; ``reason`` is its state or an exception"""

    def __init__(self, name, reason=None):
        self._name = name
        self.reason = reason

    def name(self):
        return self._name

    def state(self, _flags=0):
        if isinstance(self.reason, Exception):
            raise self.reason
        return self.reason


def _small(path, selinux="enforcing"):
    """A small host at ``path``/root with all that the two commands read"""
    build = fakes.SysfsBuilder(path / "root")
    # Only the hook of the code: make_env() copies the rest otherwise
    build.write(SOURCE, PACKAGED)
    build.mkdir("/etc/libvirt", 0o700)
    build.mkdir("/run")
    build.mkdir("/var/lib")
    build.write("/proc/meminfo", "MemTotal: 32000000 kB\nMemAvailable: 30000000 kB\n")
    build.write("/proc/self/mountinfo", "")
    build.write("/proc/swaps", "")
    for name in ("restorecon", "systemctl", "virtqemud"):
        build.tool(name)
    build.btime(int(fakes.FIXED_NOW.timestamp()) - 3600)
    if selinux != "disabled":
        build.selinux(selinux)
    return build


class Hosts:
    """
    Makes hosts, each in a directory of its own. hosts(prepare) gives the
    env of a small one that prepare(builder) has changed.
    """

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.count = 0

    def _path(self):
        self.count += 1
        path = self.tmp_path / ("host%d" % self.count)
        path.mkdir()
        return path

    @staticmethod
    def _env(path, **kwargs):
        connect = kwargs.setdefault("connect", Libvirt())
        env = fakes.make_env(path, **kwargs)
        if isinstance(connect, Libvirt):
            connect.env = env
        return env

    def __call__(self, prepare=None, selinux="enforcing", **kwargs):
        path = self._path()
        build = _small(path, selinux)
        if prepare is not None:
            prepare(build)
        return self._env(path, **kwargs)

    def reference(self, prepare=None, fresh=True, **kwargs):
        """The env of a whole reference host"""
        path = self._path()
        env = self._env(path, **kwargs)
        build = fakes.SysfsBuilder(env.root, env)
        build.reference_host(fresh=fresh)
        if prepare is not None:
            prepare(build)
        return env


@pytest.fixture(name="hosts")
def _hosts(tmp_path, monkeypatch):
    # A simulated crash copies the files as they are, synced or not
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    yield Hosts(tmp_path)
    shutil.rmtree(tmp_path)


def _installed(build):
    """The state that install-hooks leaves"""
    for path in (HOOKS, QEMU_D):
        build.mkdir(path)
    build.write(HOOK, PACKAGED, 0o755)


def _hook_file(data, mode=0o755):
    """For Hosts: ``data`` is the hook in qemu.d"""

    def prepare(build):
        build.write(HOOK, data, mode)

    return prepare


def _files(*names, mode=0o755):
    """For Hosts: the current hook, and small scripts ``names`` beside it"""

    def prepare(build):
        _installed(build)
        for name in names:
            build.write(name, FOREIGN, mode)

    return prepare


def _run(env, *argv, wanted=hostcli.EXIT_OK):
    """Run bluevm-host and return its standard output"""
    code, out, err = fakes.run_cli(env, argv)
    assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
    return out


def _json(env, *argv, wanted=hostcli.EXIT_OK):
    return json.loads(_run(env, *argv, "--json", wanted=wanted))


def _plan(env, command, wanted=hostcli.EXIT_OK):
    return _json(env, command, "--dry-run", wanted=wanted)["plan"]


def _applied(env, *argv):
    """Run a command that changes the host: (its result, the transaction id)"""
    result = _json(env, *argv)["result"]
    assert result["state"] == "applied"
    return result, result["txid"]


def _local(env, hostpath):
    return os.path.join(env.root, hostpath[1:])


def _read(env, hostpath):
    with open(_local(env, hostpath), "rb") as f:
        return f.read()


def _mode(env, hostpath):
    return os.stat(_local(env, hostpath)).st_mode & 0o7777


def _names(env, hostpath):
    """The names in a directory, or None when it is missing"""
    path = _local(env, hostpath)
    return sorted(os.listdir(path)) if os.path.isdir(path) else None


def _record(env, txid):
    return json.loads(_read(env, txn.TxStore.txdir(txid) + "/record.json"))


def _systemctl(env, active="active", old=None, **modes):
    """Script the units of libvirt: the state of virtqemud.service and of libvirtd.service"""
    units = {name: {"enabled": "enabled", "active": "active"} for name in ("virtqemud.socket",)}
    for name, state in ((UNIT, active), (OLD_UNIT, old)):
        if state is not None:
            units[name] = {"enabled": "enabled", "active": state}
    fake = fakes.FakeSystemctl(env)
    fake.script(units=units, **modes)
    return fake


def _reloads(env):
    return fakes.FakeSystemctl(env).state.load()["reloads"]


def _calls(env, name):
    """The command lines of the tool ``name`` so far"""
    return [argv for argv in env.runner.calls if os.path.basename(argv[0]) == name]


def _codes(plan):
    return [refusal["code"] for refusal in plan["refusals"]]


#############
# Constants #
#############


def test_bluevm_hooks_constants():
    # The hook file, the allowlist, the runner and the package agree
    assert (hooks.HOOKS_DIR, hooks.QEMU_D, hostrun.HOOK_PATH) == (HOOKS, QEMU_D, HOOK)
    assert PACKAGED.startswith(
        b"#!/usr/bin/python3 -IB\n" + hooks.MARKER.encode() + b" %d\n" % qemuhook.HOOK_FORMAT
    )
    assert hooks.UNITS == (UNIT, OLD_UNIT)
    assert hooks.MIN_LIBVIRT == getattr(setupcheck, "_MIN_LIBVIRT") == (6, 5, 0)
    # systemd stops a reload after 45 s; all waits together stay below the
    # time that a user takes for a hang
    assert (hooks.SETTLE_SECONDS, hooks.QUESTION_SECONDS, hooks.NAMES_SECONDS) == (120, 20, 5)
    assert hooks.QUESTION_SECONDS < hostrun.LIBVIRT_DEADLINE_SECONDS


def test_bluevm_hooks_change_ids():
    # remove-hooks never reloads libvirt, and each command stays in its class
    install = {"dir:" + HOOKS, "dir:" + QEMU_D, "strays:" + QEMU_D, "file:" + HOOK}
    assert set(txn.OPERATION_CHANGE_IDS["remove-hooks"]) == install
    assert set(txn.OPERATION_CHANGE_IDS["install-hooks"]) == install | {"service-reload"}
    for command in ("install-hooks", "remove-hooks"):
        assert txn.MANUAL_REMOVAL[command] == "sudo rm -f " + HOOK


#################
# install-hooks #
#################


@pytest.mark.parametrize("selinux", ["enforcing", "permissive", "disabled"])
def test_bluevm_hooks_install(hosts, selinux):
    env = hosts.reference(lambda build: build.selinux(selinux))
    start = fakes.host_tree(env.root)
    _systemctl(env)
    result, txid = _applied(env, *INSTALL)
    # The packaged bytes, and nothing else
    assert _read(env, HOOK) == PACKAGED
    assert (_names(env, HOOKS), _names(env, QEMU_D)) == (["qemu.d"], ["bluevm"])
    assert [_mode(env, path) for path in (HOOKS, QEMU_D, HOOK)] == [0o755] * 3
    # The installed copy has tested itself, and libvirt was reloaded once
    assert _calls(env, "bluevm") == [SELF_TEST] * 2
    assert [argv for argv in _calls(env, "systemctl") if argv[1] != "show"] == [RELOAD]
    assert _reloads(env) == [UNIT]
    label = ["/usr/bin/restorecon", "-n", "-v", HOOK]
    assert (label in _calls(env, "restorecon")) == (selinux != "disabled")
    assert "%s was reloaded; libvirt uses the hook from now on." % UNIT in result["messages"]
    record = _record(env, txid)
    assert record["from_source"] is False
    assert [step["kind"] for step in record["steps"]] == ["dir", "dir", "hook", "service-reload"]
    assert record["steps"][2]["content_sha256"] == SHA256
    assert record["steps"][3]["reloaded"] == [UNIT]
    out = _run(env, "history", txid)
    assert "Reloaded: " + UNIT in out
    # A second run finds nothing to do, and changes nothing
    code, out, _err = fakes.assert_read_only(env, INSTALL)
    assert (code, out) == (0, "Nothing to do.\n")
    # The rollback leaves a clean host, and libvirt alone
    calls = len(_calls(env, "systemctl"))
    preview = _json(env, "rollback", txid, "--dry-run")["plan"]
    assert [change["action"] for change in preview["changes"]] == ["remove"] * 3
    assert any("needs no reload" in note for note in preview["notes"])
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    assert len(_calls(env, "systemctl")) == calls


def test_bluevm_hooks_install_text(hosts):
    # What the user reads before the confirmation: libvirt will be reloaded
    env = hosts()
    out = _run(env, "install-hooks", "--dry-run")
    assert "Do not start a VM until this command has finished" in out
    assert "waits up to 120 s" in out
    assert "The hook acts only on VMs with blueVM metadata. Running VMs keep running." in out
    # A stopped libvirt finds the hook when it starts: no warning, no reload
    for state in ("inactive", "failed", None):
        env = hosts()
        _systemctl(env, active=state)
        out = _run(env, "install-hooks", "--dry-run")
        assert "libvirt is not running now; it finds the hook when it starts." in out
        assert "Do not start a VM" not in out
    # Nobody can tell without systemctl
    env = hosts(lambda build: build.remove("/usr/bin/systemctl"))
    assert "Do not start a VM" in _run(env, "install-hooks", "--dry-run")


def test_bluevm_hooks_confirmation(hosts):
    env = hosts()
    start = fakes.host_tree(env.root)
    assert "Refusing to change" in fakes.run_cli(env, ["install-hooks"])[2]
    env = hosts(tty_answers=["n"])
    _run(env, "install-hooks", wanted=hostcli.EXIT_NOT_CONFIRMED)
    assert fakes.host_tree(env.root) == start
    env = hosts(tty_answers=["y"])
    _run(env, "install-hooks")
    assert _read(env, HOOK) == PACKAGED
    env = hosts(euid=1000)
    _run(env, *INSTALL, wanted=hostcli.EXIT_NEEDS_ROOT)
    assert fakes.host_tree(env.root) == start


def test_bluevm_hooks_update(hosts):
    # A hook that libvirt already runs is replaced: used at once, so no
    # reload, which could only harm a VM that is starting
    env = hosts(_hook_file(OLD_HOOK))
    start = fakes.host_tree(env.root)
    plan = _plan(env, "install-hooks")
    assert "libvirt uses the new hook from the next VM start on." in plan["notes"]
    assert not [note for note in plan["notes"] if "Do not start" in note]
    assert plan["backup_bytes"] == len(OLD_HOOK)
    details = [change["details"] for change in plan["changes"]]
    assert details[0] == ["It is there."]
    assert hashlib.sha256(OLD_HOOK).hexdigest() in details[3][0]
    assert details[4] == ["Not needed: libvirt knows the hook."]
    _result, txid = _applied(env, *INSTALL)
    assert _read(env, HOOK) == PACKAGED
    assert [step["kind"] for step in _record(env, txid)["steps"]] == ["hook"]
    assert _reloads(env) == []
    backup = txn.TxStore.txdir(txid) + "/backup/0-0.bin"
    assert _read(env, backup) == OLD_HOOK
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    assert _read(env, HOOK) == OLD_HOOK


@pytest.mark.parametrize(
    ("mode", "reloads"),
    [(0o644, [UNIT]), (0o600, [UNIT]), (0o744, []), (0o775, []), (0o777, [])],
)
def test_bluevm_hooks_install_repairs_mode(hosts, mode, reloads):
    # A hook that is not executable is a first hook for libvirt
    env = hosts(_hook_file(PACKAGED, mode))
    _applied(env, *INSTALL)
    assert (_mode(env, HOOK), _reloads(env)) == (0o755, reloads)


def test_bluevm_hooks_install_repairs_label(hosts):
    env = hosts(_installed)
    fakes.FakeRestorecon.mislabel(env, HOOK)
    _applied(env, *INSTALL)
    assert _reloads(env) == []
    assert "Nothing to do." in _run(env, *INSTALL)


class _Watch(fakes.FaultPlan):
    """
    A FaultPlan that looks at each point at what libvirt would run now.
    ``failing`` is the arguments of at() for a fault, if any.
    """

    def __init__(self, failing=None):
        super().__init__()
        self.found = set()
        if failing is not None:
            self.at(*failing)

    def hit(self, point, path, env):
        for name in _names(env, QEMU_D) or ():
            content = _read(env, QEMU_D + "/" + name)
            self.found.add((name, hashlib.sha256(content).hexdigest(), _mode(env, HOOK)))
        super().hit(point, path, env)


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("failing", [None, "label", "verify"])
def test_bluevm_hooks_no_other_file(hosts, update, failing):
    # Never a temp file in qemu.d, nor a file that is written halfway: each
    # fault point of the commands and of their undos sees only whole hooks
    old = OLD_HOOK if update else PACKAGED
    whole = {("bluevm", hashlib.sha256(data).hexdigest(), 0o755) for data in (PACKAGED, old)}
    env = hosts(_hook_file(OLD_HOOK) if update else None)
    env.faults = _Watch(failing and (failing, 1, HOOK))
    if failing:
        _run(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)
        assert (_names(env, QEMU_D) or []) == (["bluevm"] if update else [])
    else:
        _result, txid = _applied(env, *INSTALL)
        _run(env, "rollback", txid, "--yes")
        _applied(env, *INSTALL)
        _result, txid = _applied(env, *REMOVE)
        _run(env, "rollback", txid, "--yes")
    # The watch has seen the new hook and the old one, and nothing else
    assert env.faults.found == whole


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_hooks_digest(hosts, euid):
    # Root and an unprivileged user get the same plan on any host, and what
    # only root can see is not in it
    preparations = [
        None,
        _installed,
        _hook_file(OLD_HOOK),
        _hook_file(PACKAGED, 0o644),
        _files(STRAY, QEMU_D + "/other"),
    ]
    for command, digest in (("install-hooks", INSTALL_DIGEST), ("remove-hooks", REMOVE_DIGEST)):
        plans = [_plan(hosts(prepare, euid=euid), command) for prepare in preparations]
        plans += [
            _plan(hosts.reference(fresh=fresh, euid=euid), command) for fresh in (True, False)
        ]
        for plan in plans:
            assert [
                [change[name] for name in ("id", "kind", "action", "target", "params")]
                for change in plan["changes"]
            ] == digest
            assert plan["complete_view"] is (euid == 0)
            text = json.dumps(plan)
            assert (STRAY in text) == (euid == 0 and plan is plans[4])
            needs_root = "Needs root to check: %s." % HOOKS
            assert (needs_root in plan["notes"]) == (euid != 0)
        assert len({plan["digest"] for plan in plans}) == 1


# The changes of both commands: facts that everybody can read
INSTALL_DIGEST = [
    ["dir:" + HOOKS, "dir", "ensure", HOOKS, {"mode": 0o755}],
    ["dir:" + QEMU_D, "dir", "ensure", QEMU_D, {"mode": 0o755}],
    ["strays:" + QEMU_D, "strays", "remove", QEMU_D, {"pattern": ".bluevm-*"}],
    ["file:" + HOOK, "file", "ensure", HOOK, {"sha256": SHA256, "mode": 0o755}],
    [
        "service-reload",
        "service",
        "reload",
        "%s %s" % (UNIT, OLD_UNIT),
        {"units": [UNIT, OLD_UNIT]},
    ],
]
_WHEN = {"when": "created-by-bluevm-and-empty"}
REMOVE_DIGEST = [
    ["file:" + HOOK, "file", "remove", HOOK, {}],
    ["strays:" + QEMU_D, "strays", "remove", QEMU_D, {"pattern": ".bluevm-*"}],
    ["dir:" + QEMU_D, "dir", "remove", QEMU_D, _WHEN],
    ["dir:" + HOOKS, "dir", "remove", HOOKS, _WHEN],
]


@pytest.mark.parametrize("command", ["install-hooks", "remove-hooks"])
def test_bluevm_hooks_strays(hosts, command):
    # Both commands remove the leftovers that libvirt would run, and only them
    kept = QEMU_D + "/.bluevm-notes"
    link = QEMU_D + "/.bluevm-link"

    def prepare(build):
        _files(STRAY, QEMU_D + "/other")(build)
        build.write(kept, "not executable\n")
        build.symlink(link, QEMU_D + "/other")

    env = hosts(prepare)
    plan = _plan(env, command)
    [strays] = [change for change in plan["changes"] if change["kind"] == "strays"]
    assert strays["details"] == [STRAY]
    assert plan["backup_bytes"] == len(FOREIGN) + (len(PACKAGED) if command == REMOVE[0] else 0)
    _result, txid = _applied(env, command, "--yes")
    left = [".bluevm-link", ".bluevm-notes", "other"]
    assert _names(env, QEMU_D) == sorted(left + (["bluevm"] if command == INSTALL[0] else []))
    assert _reloads(env) == []
    # The hook goes before them, so that VMs can start as soon as possible
    kinds = [step["kind"] for step in _record(env, txid)["steps"]]
    assert kinds == (["hook", "file"] if command == REMOVE[0] else ["file"])
    # The removal of a leftover is final
    _run(env, "rollback", txid, "--yes")
    assert _names(env, QEMU_D) == sorted(left + ["bluevm"])


#################
# The self-test #
#################


def test_bluevm_hooks_tripwire(hosts):
    # R2-tests-NF-C: the copy has classes of its own, and a copy that reaches
    # for the real host is a violation like the module that does
    env = hosts(_installed)
    copy = fakes.load_hook_copy(_local(env, HOOK))
    assert copy["HookTripwire"] is not qemuhook.HookTripwire
    with fakes.expect_violations("HookTripwire"):
        with pytest.raises(copy["HookTripwire"]):
            copy["PoolIO"]("/")


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize(
    "broken",
    ["raise RuntimeError('no')", "if:", "def self_test(_io, _out): return 1", "del self_test"],
)
def test_bluevm_hooks_broken_copy(hosts, update, broken):
    # The self-test is the installed copy itself. One that does not run never
    # stays: no VM of this computer would start with it
    def prepare(build):
        build.write(SOURCE, PACKAGED + b"\n%s\n" % broken.encode())
        if update:
            build.write(HOOK, OLD_HOOK, 0o755)

    env = hosts(prepare)
    start = fakes.host_tree(env.root)
    result = _json(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)["result"]
    assert result["state"] == "failed-restored"
    assert "The self-test of the installed hook failed: " in "\n".join(result["messages"])
    assert fakes.host_tree(env.root) == start
    assert (_calls(env, "bluevm"), _reloads(env)) == ([SELF_TEST], [])


def _answering(name, answer):
    """The runner= of make_env() whose tool ``name`` gives answer(argv, its simulator)"""

    def factory(env):
        usual = fakes.SIMULATORS[name](env)
        return fakes.FakeRunner(env, handlers={name: lambda argv, _input: answer(argv, usual)})

    return factory


REPORT = {"hook_format": 1, "page_sizes_kib": [2048], "inventory": {"errors": []}}


@pytest.mark.parametrize(
    "report",
    [
        "",
        "OK",
        "null",
        "[]",
        "{}",
        dict(REPORT, hook_format=2),
        dict(REPORT, page_sizes_kib=None),
        dict(REPORT, inventory=[]),
        dict(REPORT, inventory={}),
        dict(REPORT, inventory={"errors": "none"}),
    ],
)
def test_bluevm_hooks_self_test_output(hosts, report):
    # Exit status 0 is not enough: the output must be that of this hook
    output = report if isinstance(report, str) else json.dumps(report)
    env = hosts(runner=_answering("bluevm", lambda argv, _s: fakes.command_result(argv, 0, output)))
    start = fakes.host_tree(env.root)
    out = _run(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The self-test of the installed hook failed: " in out
    assert fakes.host_tree(env.root) == start


def test_bluevm_hooks_self_test_hangs(hosts):
    def hang(argv, _simulator):
        raise hostrun.CommandTimeout(fakes.command_result(argv, -9))

    env = hosts(runner=_answering("bluevm", hang))
    start = fakes.host_tree(env.root)
    out = _run(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The self-test of the installed hook failed: " in out
    assert "did not finish in time" in out
    assert fakes.host_tree(env.root) == start


def test_bluevm_hooks_self_test_other_file(hosts, monkeypatch):
    # What another program puts there after bluevm-host is never started
    apply = hooks.HookStep.apply

    def apply_then_change(step, env, txdir):
        apply(step, env, txdir)
        fakes.SysfsBuilder(env.root, env).write(HOOK, FOREIGN, 0o755)

    monkeypatch.setattr(hooks.HookStep, "apply", apply_then_change)
    env = hosts(_hook_file(OLD_HOOK))
    out = _run(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "%s does not have the expected content, mode and owner." % HOOK in out
    assert _calls(env, "bluevm") == []
    assert _read(env, HOOK) == OLD_HOOK


def test_bluevm_hooks_self_test_inventory(hosts):
    # A disk that the hook cannot find in sysfs is no reason to go without
    # a hook: it refuses some devices then, and the user is told
    def prepare(build):
        build.write("/proc/self/mountinfo", "36 1 8:77 / / rw - ext4 /dev/sdz1 rw\n")

    env = hosts(prepare)
    result, _txid = _applied(env, *INSTALL)
    [warning] = [message for message in result["messages"] if message.startswith("Warning: ")]
    assert "refuses some VM devices (see 'bluevm-host check'): " in warning
    assert "8:77" in warning


############
# Refusals #
############


def _fail_read(monkeypatch, env, hostpath):
    """The disk cannot read the file ``hostpath``"""
    read = env.hostfs.read_bytes

    def read_bytes(path, *args, **kwargs):
        if path == hostpath:
            raise OSError(errno.EIO, os.strerror(errno.EIO), path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(env.hostfs, "read_bytes", read_bytes)


def _refusals(env, command):
    """[(code, message, advice)] of a command that is refused, with --yes too, and writes nothing"""
    for argv in ((command, "--dry-run"), (command, "--yes")):
        code, out, err = fakes.assert_read_only(env, [*argv, "--json"])
        assert code == hostcli.EXIT_REFUSED, out + err
    return [
        (item["code"], item["message"], item["advice"] or "")
        for item in json.loads(out)["plan"]["refusals"]
    ]


def _refusal(env, command, code):
    """The message and the advice of the only refusal, which must be ``code``"""
    [(found, message, advice)] = _refusals(env, command)
    assert found == code, message
    return message, advice


def _link(path, target):
    """For Hosts: ``path`` is a link to the directory ``target``, which holds a hook of blueVM"""

    def prepare(build):
        build.mkdir(target)
        build.symlink(path, target)
        build.write(path + ("/bluevm" if path == QEMU_D else "/qemu.d/bluevm"), PACKAGED, 0o755)

    return prepare


def _unsafe_mode(path, mode):
    def prepare(build):
        _installed(build)
        build.mkdir(path, mode)

    return prepare


def _no_directory(build):
    build.write(QEMU_D, "a file\n")


def _container(build):
    _hook_file(OLD_HOOK)(build)
    build.write("/run/.containerenv", "")


SAFE_DIRS = "%s and %s must be directories, no links, that only root can change. " % (QEMU_D, HOOKS)
UNSAFE = {
    "link-hooks": _link(HOOKS, "/srv/hooks"),
    "link-qemu.d": _link(QEMU_D, "/srv/hooks"),
    "file": _no_directory,
    "mode-hooks": _unsafe_mode(HOOKS, 0o775),
    "mode-qemu.d": _unsafe_mode(QEMU_D, 0o777),
}


@pytest.mark.parametrize("command", ["install-hooks", "remove-hooks"])
@pytest.mark.parametrize("name", UNSAFE)
def test_bluevm_hooks_unsafe_path(hosts, command, name):
    env = hosts(UNSAFE[name])
    message, advice = _refusal(env, command, "unsafe-path")
    assert (HOOKS if name.endswith("-hooks") else QEMU_D) in message
    assert advice.startswith(SAFE_DIRS + "Repair that, then run the command again.")
    # The hook itself can still be removed by hand, which is said once
    assert advice.count("sudo rm -f %s" % HOOK) == (command == "remove-hooks")


@pytest.mark.parametrize("name", ["mode-hooks", "link-qemu.d"])
def test_bluevm_hooks_unsafe_leftovers(hosts, name):
    # bluevm-host does not go in there, but libvirt runs what a killed one
    # left: the command by hand and the check name it
    other, plain = QEMU_D + "/.bluevm-x.0.tmp", STRAY.replace("33", "44")

    def prepare(build):
        UNSAFE[name](build)
        for path, mode in ((STRAY, 0o755), (other, 0o755), (plain, 0o644)):
            build.write(path, OLD_HOOK, mode)

    env = hosts(prepare)
    command = RM_HOOK + " " + STRAY
    advice = _refusal(env, "remove-hooks", "unsafe-path")[1]
    assert advice.endswith(" To remove only the hook, run '%s'." % command)
    assert STRAY not in _refusal(env, "install-hooks", "unsafe-path")[1]
    results = hooks.check_hook(env, None)
    assert "must be directories, no links" in results[0].advice
    assert results[1].detail.splitlines()[1:] == [STRAY, other]
    # No button for install-hooks, which refuses until the directories are safe
    assert [(result.status, result.action) for result in results] == [(ERROR, None)] * 2
    _by_hand(env, [command])
    assert _names(env, QEMU_D) == [os.path.basename(path) for path in (plain, other)]


def _foreign_link(build):
    # Even a link to blueVM's own file: an update of the package would then
    # change what libvirt runs, without the self-test (O-16)
    build.write("/srv/hook.py", PACKAGED, 0o755)
    build.symlink(HOOK, "/srv/hook.py")


FOREIGN_FILES = {
    "script": (_hook_file(FOREIGN), "-f"),
    "empty": (_hook_file(b""), "-f"),
    "mentions": (_hook_file(b"#!/bin/sh\n# see # bluevm-hook-format: 1\n"), "-f"),
    "link": (_foreign_link, "-f"),
    "plain": (_hook_file(FOREIGN, 0o644), "-f"),
    "dangling": (lambda build: build.symlink(HOOK, "/nowhere"), "-f"),
    "directory": (lambda build: build.mkdir(HOOK), "-r"),
}
# Those that libvirt does not run
NOT_RUN = ("plain", "dangling", "directory")


@pytest.mark.parametrize("command", ["install-hooks", "remove-hooks"])
@pytest.mark.parametrize("name", FOREIGN_FILES)
def test_bluevm_hooks_foreign(hosts, command, name):
    # Somebody else's file is never written nor removed
    prepare, option = FOREIGN_FILES[name]
    message, advice = _refusal(hosts(prepare), command, "foreign-hook")
    assert message == "%s was not written by bluevm-host; it is left as it is." % HOOK
    assert "'sudo rm %s %s'" % (option, HOOK) in advice


@pytest.mark.parametrize("version", ["missing", "6.4.0", "5.10.0"])
def test_bluevm_hooks_no_libvirt(hosts, version):
    env = hosts()
    fakes.FakeVirtqemud(env).set_version(version)
    message, advice = _refusal(env, "install-hooks", "no-libvirt")
    if version == "missing":
        assert message == "libvirt is not installed, or it does not tell its version."
    else:
        text = "libvirt %s does not run hooks in %s; 6.5.0 does."
        assert message == text % (version, QEMU_D)
    assert "'bluevm-host check'" in advice


def test_bluevm_hooks_oldest_libvirt(hosts):
    env = hosts()
    fakes.FakeVirtqemud(env).set_version("6.5.0")
    _applied(env, *INSTALL)


BAD_PACKAGES = {
    "no-IB": PACKAGED.replace(b"python3 -IB\n", b"python3\n", 1),
    "format": PACKAGED.replace(hooks.MARKER.encode() + b" 1", hooks.MARKER.encode() + b" 2", 1),
    "constant": PACKAGED.replace(b"\nHOOK_FORMAT = 1\n", b"\nHOOK_FORMAT = 2\n", 1),
    "empty": b"",
}


@pytest.mark.parametrize("name", list(BAD_PACKAGES) + ["missing"])
def test_bluevm_hooks_bad_package(hosts, name):
    def prepare(build):
        if name == "missing":
            build.remove(SOURCE)
        else:
            assert BAD_PACKAGES[name] != PACKAGED
            build.write(SOURCE, BAD_PACKAGES[name])

    message, advice = _refusal(hosts(prepare), "install-hooks", "bad-package")
    assert message.startswith("The hook of this blueVM cannot be used: %s: " % SOURCE)
    assert advice == "Install blueVM again."


@pytest.mark.parametrize("command", ["install-hooks", "remove-hooks"])
def test_bluevm_hooks_container(hosts, command):
    # The files of a container are not those of the host, so there is nothing
    # to do by hand either
    _message, advice = _refusal(hosts(_container), command, "container")
    assert "rm " not in advice


def _trust_walks(monkeypatch):
    """The paths that hostrun.code_trusted() looks at from now on"""
    seen = []
    walk = hostrun.code_trusted
    real = os.lstat

    def lstat(path, **kwargs):
        seen.append(os.path.normpath(path))
        return real(path, **kwargs)

    def recorded(env, hostpath):
        with monkeypatch.context() as patch:
            patch.setattr(os, "lstat", lstat)
            return walk(env, hostpath)

    monkeypatch.setattr(hostrun, "code_trusted", recorded)
    return seen


def test_bluevm_hooks_from_source(hosts):
    # A checkout in a home directory: the code that libvirt then runs as
    # root belongs to somebody else
    def prepare(build):
        build.mkdir(fakes.CODE_DIR, 0o775)

    env = hosts(prepare)
    message, advice = _refusal(env, "install-hooks", "from-source-required")
    text = "Not only root can change %s, and libvirt runs the hook as root." % SOURCE
    assert message == text
    assert "add --from-source if you trust these files" in advice
    # The choice is in the warnings and in the record
    assert text in _json(env, "install-hooks", "--from-source", "--dry-run")["plan"]["warnings"]
    _result, txid = _applied(env, "install-hooks", "--from-source", "--yes")
    record = _record(env, txid)
    assert (record["from_source"], record["argv"][1]) == (True, "--from-source")
    # Files of another user than root; the plan of an ordinary user says so
    # too. Nobody runs such a virtqemud to ask for its version either, nor
    # such a restorecon.
    env = hosts(trusted_uid=os.getuid() + 1, euid=1000)
    refusals = _refusals(env, "install-hooks")
    codes = ["no-libvirt", "from-source-required", "no-restorecon"]
    assert [code for code, *_rest in refusals] == codes
    assert refusals[1][1] == text


def test_bluevm_hooks_from_source_not_needed(hosts, monkeypatch):
    env = hosts()
    seen = _trust_walks(monkeypatch)
    assert _plan(env, "install-hooks")["warnings"] == []
    # The hook and all directories above it, up to the fake root
    assert {_local(env, SOURCE), _local(env, "/usr"), env.root} <= set(seen)
    assert {path for path in seen if not (path + "/").startswith(env.root + "/")} == set()
    # An option that is not needed does no harm
    _result, txid = _applied(env, "install-hooks", "--from-source", "--yes")
    assert _record(env, txid)["from_source"] is True


def test_bluevm_hooks_all_refusals(hosts):
    # All at once, so that the user does not find them one after the other
    def prepare(build):
        _hook_file(FOREIGN)(build)
        build.write("/run/.containerenv", "")
        build.write(SOURCE, b"")
        build.mkdir(fakes.CODE_DIR, 0o777)

    env = hosts(prepare, **_policy(denied={CALLER: ["file:execute"]}))
    fakes.FakeVirtqemud(env).set_version("missing")
    assert [code for code, *_rest in _refusals(env, "install-hooks")] == [
        "container",
        "no-libvirt",
        "foreign-hook",
        "bad-package",
        "selinux-hook-denied",
        "from-source-required",
    ]


###########
# SELinux #
###########

CALLER = "system_u:system_r:virtqemud_t:s0"
# A domain of its own for hooks, which Fedora 45 does not have
HOOK_DOMAIN = "system_u:system_r:virt_hook_exec_t:s0"


def _policy(domain=CALLER, denied=None, permissive=()):
    """
    The seams of make_env() for a policy: the ``domain`` that a hook runs
    in, what is ``denied``, {source: ["class:permission"]}, and the
    ``permissive`` sources. No domain: the policy gives no answer.
    """

    def access(scon, _tcon, tclass, perms):
        names = (denied or {}).get(scon, ())
        missing = [perm for perm in perms if "%s:%s" % (tclass, perm) in names]
        return hostrun.AccessDecision(missing, permissive=scon in permissive)

    return {"selinux_access": access, "selinux_create": lambda *_args: domain}


EXECUTE = ["file:execute", "file:execute_no_trans", "file:map"]
# As Fedora 45 ships it: the policy has no rule for hooks, and the domain of
# libvirt is permissive
FEDORA = _policy(denied={CALLER: EXECUTE}, permissive=[CALLER])
DENIED = _policy(denied={CALLER: ["file:execute_no_trans"]})
SILENT = _policy(domain=None)

UNVERIFIED_TEXT = (
    "libvirt would run the hook in the SELinux domain virt_hook_exec_t, not virtqemud_t; "
    "bluevm-host cannot verify that the hook works there."
)
SILENT_TEXT = "The SELinux policy does not tell whether libvirt may run hooks."


def _enforce(value):
    """For Hosts: the content of the enforce file, None for one that nobody can read"""

    def prepare(build):
        build.remove("/sys/fs/selinux/enforce")
        if value is None:
            build.mkdir("/sys/fs/selinux/enforce")
        else:
            build.write("/sys/fs/selinux/enforce", value)

    return prepare


@pytest.mark.parametrize(
    ("policy", "code", "text"),
    [
        (DENIED, "denied", "denied: file:execute_no_trans in the domain virtqemud_t"),
        (_policy(denied={CALLER: ["file:open"]}), "denied", "denied: file:open"),
        (_policy(HOOK_DOMAIN), "unverified", UNVERIFIED_TEXT),
        (
            _policy(HOOK_DOMAIN, denied={CALLER: ["file:getattr"]}, permissive=[CALLER]),
            "unverified",
            UNVERIFIED_TEXT,
        ),
        (_policy(HOOK_DOMAIN, denied={CALLER: ["file:open"]}), "denied", "denied: file:open"),
        (
            _policy(HOOK_DOMAIN, denied={HOOK_DOMAIN: ["file:entrypoint"]}, permissive=[CALLER]),
            "denied",
            "denied: file:entrypoint in the domain virt_hook_exec_t",
        ),
        (SILENT, "unverified", SILENT_TEXT),
    ],
)
def test_bluevm_hooks_selinux_refusals(hosts, policy, code, text):
    message, advice = _refusal(hosts(**policy), "install-hooks", "selinux-hook-" + code)
    assert text in message
    assert "Look for an update" in advice
    # Leaving is always possible
    _applied(hosts(_installed, **policy), *REMOVE)


@pytest.mark.parametrize("value", ["1", "0\n", "?", None])
def test_bluevm_hooks_selinux_silent(hosts, value):
    # S-R3-01: a loaded policy without an answer is refused, whatever its
    # mode, and also when nobody can tell the mode
    env = hosts(_enforce(value), **SILENT)
    assert _refusal(env, "install-hooks", "selinux-hook-unverified")[0] == SILENT_TEXT


def test_bluevm_hooks_selinux_no_refusal(hosts):
    # Without SELinux there is no policy that could keep libvirt from it
    env = hosts(selinux="disabled", **SILENT)
    _applied(env, *INSTALL)
    # Fedora 45 as it is; "map" is not needed at all
    for policy in (FEDORA, _policy(denied={CALLER: ["file:map"]})):
        env = hosts(**policy)
        _applied(env, *INSTALL)


##############
# The reload #
##############


def _reloading(connect, answer=None):
    """
    Seams of make_env(): ``connect``, whose list ``asked`` also gets every
    reload, and a systemctl; answer(argv) may give another result than it
    """

    def systemctl(argv, usual):
        if argv[1] != "show":
            connect.asked.append("reload")
        return (answer and answer(argv)) or usual(argv, None)

    return {"connect": connect, "runner": _answering("systemctl", systemctl)}


QUESTION = ["connect", "list"]
NOT_RUNNING = "libvirt is not running now; it finds the hook when it starts."


@pytest.mark.parametrize(
    ("active", "old", "reloads"),
    [
        ("inactive", None, []),
        ("failed", None, []),
        ("deactivating", None, []),
        (None, None, []),
        (None, "active", [OLD_UNIT]),
        ("active", "inactive", [UNIT]),
        ("active", "active", [UNIT, OLD_UNIT]),
    ],
)
def test_bluevm_hooks_reload_units(hosts, active, old, reloads):
    # A libvirt that is not running is left alone: no question, which would
    # start it, no reload and no warning
    connect = Libvirt()
    env = hosts(**_reloading(connect))
    _systemctl(env, active, old)
    result, txid = _applied(env, *INSTALL)
    assert _reloads(env) == reloads
    assert connect.asked == [*QUESTION, "reload"] * len(reloads)
    assert (NOT_RUNNING in result["messages"]) == (not reloads)
    step = _record(env, txid)["steps"][-1]
    assert (step["reloaded"], step.get("untouched", False)) == (reloads, not reloads)
    out = _run(env, "history", txid)
    assert ("Reloaded: " + ", ".join(reloads) if reloads else "No unit was reloaded") in out


def _unclear():
    """An answer with a VM whose state libvirt cannot tell, which is no VM that is gone"""
    return [Domain("unclear", _error(libvirt.VIR_ERR_INTERNAL_ERROR))]


@pytest.mark.parametrize(
    ("answers", "timeouts"),
    [
        ([["win11"], ["win11", "other"]], 0),
        # libvirt says nothing while a prepare hook runs
        ([], 2),
        ([ConnectionRefusedError("no"), libvirt.libvirtError("no")], 0),
        ([_unclear(), ["win11"]], 0),
    ],
)
def test_bluevm_hooks_reload_waits(hosts, answers, timeouts):
    # A reload while a VM is starting would make that start fail
    connect = Libvirt(*answers)
    deadline = fakes.InlineDeadline(timeouts)
    env = hosts(call_with_deadline=deadline, **_reloading(connect))
    result, _txid = _applied(env, *INSTALL)
    assert connect.asked == QUESTION * (3 - timeouts) + ["reload"]
    assert deadline.calls == [hooks.QUESTION_SECONDS] * 3
    assert "Waited 4 s until no VM was starting." in result["messages"]
    assert _reloads(env) == [UNIT]


def test_bluevm_hooks_reload_at_once(hosts):
    result, _txid = _applied(hosts(), *INSTALL)
    assert not [message for message in result["messages"] if message.startswith("Waited")]


def test_bluevm_hooks_reload_while_libvirt_starts(hosts):
    # systemd drops the reload of a unit that is still starting, with exit
    # status 0: that would prove nothing
    connect = Libvirt((), (), lambda: _systemctl(env) and None)
    env = hosts(**_reloading(connect))
    _systemctl(env, "activating")
    _result, txid = _applied(env, *INSTALL)
    # The third answer comes from a libvirt that is up; the state is asked
    # before each question, so the fourth is the first that counts
    assert connect.asked == QUESTION * 4 + ["reload"]
    assert _record(env, txid)["steps"][-1]["reloaded"] == _reloads(env) == [UNIT]


def _undone(env, *asked):
    """
    install-hooks fails and leaves the host as it was; the message. ``asked``
    is what libvirt was asked and told, if given.
    """
    start = fakes.host_tree(env.root)
    result = _json(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)["result"]
    assert result["state"] == "failed-restored"
    assert fakes.host_tree(env.root) == start
    if asked:
        assert env.connect.asked == list(asked)
    message, restored, *_rest = result["messages"]
    assert restored == "The previous state was restored."
    return message


def test_bluevm_hooks_reload_limit(hosts):
    # Not for ever: then the hook goes away again, and libvirt was never told
    env = hosts(**_reloading(Libvirt(*[["win11", "a\nb"]] * 100)))
    begin = env.monotonic()
    message = _undone(env, *QUESTION * 61)
    assert env.monotonic() - begin == hooks.SETTLE_SECONDS
    assert "libvirt could not be reloaded within 120 s" in message
    assert "(these VMs are starting: a\\x0ab, win11)" in message
    assert message.endswith("Try again when no VM is starting.")
    [txid] = fakes.txid_dirs(env.root)
    assert _record(env, txid)["steps"][-1]["untouched"] is True


def test_bluevm_hooks_reload_limit_without_answer(hosts):
    # Each question may take 20 s itself
    def slow(_question, seconds):
        env.sleep(seconds)
        raise hostrun.LibvirtTimeout("libvirt did not answer.")

    env = hosts(call_with_deadline=slow, **_reloading(Libvirt()))
    begin = env.monotonic()
    message = _undone(env)
    assert "(libvirt gives no answer: libvirt did not answer)" in message
    assert hooks.SETTLE_SECONDS <= env.monotonic() - begin <= hooks.SETTLE_SECONDS + 22


def test_bluevm_hooks_reload_cancelled(hosts):
    # The user need not wait for the limit
    def cancel():
        env.cancel = "SIGTERM"
        return ["win11"]

    env = hosts(**_reloading(Libvirt(["win11"], cancel)))
    start = fakes.host_tree(env.root)
    out = _run(env, *INSTALL, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "Cancelled by SIGTERM; the previous state was restored." in out
    assert fakes.host_tree(env.root) == start
    assert env.connect.asked == QUESTION * 2


def test_bluevm_hooks_reload_fails_once(hosts):
    # A daemon that has just been started ignores the first reload
    env = hosts(**_reloading(Libvirt()))
    _systemctl(env, failing_reloads=1)
    _applied(env, *INSTALL)
    assert env.connect.asked == [*QUESTION, "reload"] * 2
    assert _reloads(env) == [UNIT]


@pytest.mark.parametrize("old", [None, "active"])
def test_bluevm_hooks_reload_fails_twice(hosts, old):
    env = hosts(**_reloading(Libvirt()))
    _systemctl(env, old=old, failing_reloads=2)
    # The undo asks and tells libvirt nothing: a hook that is gone is gone
    message = _undone(env, *[*QUESTION, "reload"] * 2)
    assert "systemctl try-reload-or-restart %s exited with status 1" % UNIT in message
    assert _reloads(env) == []


def test_bluevm_hooks_reload_second_unit_fails(hosts):
    env = hosts(**_reloading(Libvirt(), lambda argv: _broken_unit(argv, OLD_UNIT)))
    _systemctl(env, old="active")
    assert OLD_UNIT in _undone(env, *[*QUESTION, "reload"] * 3)
    [txid] = fakes.txid_dirs(env.root)
    assert _record(env, txid)["steps"][-1]["reloaded"] == [UNIT]


def _broken_unit(argv, unit):
    """systemctl for a unit whose reload always fails; None for anything else"""
    return fakes.command_result(argv, 1) if argv[1:] == ["try-reload-or-restart", unit] else None


def test_bluevm_hooks_reload_libvirt_ends(hosts):
    # The daemon ends while it is reloaded: it finds the hook at its start
    def answer(argv):
        result = _broken_unit(argv, UNIT)
        if result is not None:
            _systemctl(env, "inactive")
        return result

    env = hosts(**_reloading(Libvirt(), answer))
    result, _txid = _applied(env, *INSTALL)
    assert env.connect.asked == [*QUESTION, "reload"]
    assert NOT_RUNNING in result["messages"]


def test_bluevm_hooks_reload_unit_removed(hosts):
    # Exit status 5: the unit is gone since the question
    def answer(argv):
        return fakes.command_result(argv, 5) if argv[1] != "show" else None

    env = hosts(**_reloading(Libvirt(), answer))
    result, _txid = _applied(env, *INSTALL)
    assert env.connect.asked == [*QUESTION, "reload"]
    assert NOT_RUNNING in result["messages"]


def test_bluevm_hooks_reload_breaks_libvirt(hosts):
    # The reload worked, but libvirt did not survive it
    def answer(argv):
        if argv[1] == "show":
            return None
        _systemctl(env, "failed")
        return fakes.command_result(argv)

    env = hosts(**_reloading(Libvirt(), answer))
    assert "%s failed after the reload." % UNIT in _undone(env)


def test_bluevm_hooks_reload_keeps_the_connection(hosts):
    # virtqemud stops after two minutes without a client. An open connection
    # keeps it until the reload has ended.
    alive = []

    class Connection(Libvirt):
        def __call__(self):
            alive.append(self)
            return _Closing(alive)

    def answer(argv):
        if argv[1] != "show":
            assert alive, "the connection was closed before the reload"
        return None

    env = hosts(**_reloading(Connection(), answer))
    _applied(env, *INSTALL)
    assert alive == []


class _Closing:
    """A connection without VMs that takes itself off the list ``alive`` when it is closed"""

    def __init__(self, alive):
        self.alive = alive

    @staticmethod
    def listAllDomains():
        return []

    def __del__(self):
        self.alive.pop()


@pytest.mark.parametrize(
    ("output", "shown"),
    [
        ("", ""),
        ("ActiveState=\n", "ActiveState="),
        ("LoadState=loaded\n", "LoadState=loaded"),
        ("active\nSubState=\x1b[1mrunning\n", "active; SubState=\\x1b[1mrunning"),
    ],
)
def test_bluevm_hooks_reload_unclear_state(hosts, output, shown):
    def answer(argv):
        return fakes.command_result(argv, 0, output) if argv[1] == "show" else None

    env = hosts(**_reloading(Libvirt(), answer))
    # Before, the user is told as if libvirt ran
    assert "Do not start a VM" in _run(env, "install-hooks", "--dry-run")
    # The end of a line is no part of the answer (S13-O2)
    text = "systemctl does not say whether %s runs: %s" % (UNIT, shown)
    assert _undone(env).endswith(text)
    assert env.connect.asked == []


def test_bluevm_hooks_reload_without_systemctl(hosts):
    env = hosts(lambda build: build.remove("/usr/bin/systemctl"))
    assert "systemctl" in _undone(env)


def test_bluevm_hooks_reload_step_json():
    step = hooks.ServiceReloadStep()
    step.reloaded = [UNIT]
    data = json.loads(json.dumps(step.to_json()))
    assert (data["kind"], data["units"], data["reloaded"]) == (
        "service-reload",
        [UNIT, OLD_UNIT],
        [UNIT],
    )
    again = hooks.ServiceReloadStep.from_json(data)
    assert again.to_json() == step.to_json()
    # Names of a record end up on a command line of root
    for name in ("units", "reloaded"):
        for value in (None, "virtqemud.service", [UNIT, "sshd.service"], [None], [[]]):
            with pytest.raises(txn.RecordInvalid):
                hooks.ServiceReloadStep.from_json(dict(data, **{name: value}))


################
# remove-hooks #
################


def _made_by_bluevm(hosts, prepare=None, **kwargs):
    """The env of a small host on which install-hooks has made the directories, too"""
    env = hosts(prepare, **kwargs)
    _applied(env, *INSTALL)
    env.runner.calls.clear()
    return env


def _dir_details(plan):
    """{directory: the detail that says what remove-hooks does with it}"""
    changes = [change for change in plan["changes"] if change["kind"] == "dir"]
    return {change["target"]: change["details"][0] for change in changes}


OWN = "It is removed."
NOT_OWN = "It stays: no record says that bluevm-host made it."
IN_USE = "It stays: there is something else in it."
MISSING = "It is missing."


def test_bluevm_hooks_remove(hosts):
    env = hosts()
    start = fakes.host_tree(env.root)
    _applied(env, *INSTALL)
    installed = fakes.host_tree(env.root)
    env.runner.calls.clear()
    plan = _plan(env, "remove-hooks")
    assert _dir_details(plan) == {HOOKS: OWN, QEMU_D: OWN}
    assert plan["backup_bytes"] == len(PACKAGED)
    assert plan["warnings"] == []
    text = "libvirt stops using the hook at once, without a reload. Running VMs keep running."
    assert text in plan["notes"]
    _result, txid = _applied(env, *REMOVE)
    assert fakes.host_tree(env.root) == start
    record = _record(env, txid)
    # The hook goes first: from then on no VM start runs it
    assert [step["kind"] for step in record["steps"]] == ["hook", "dir", "dir"]
    # It is not started, and nothing talks to libvirt: a hook that hangs
    # keeps it from answering, and a reload would wait for it (H-12)
    assert {argv[0] for argv in env.runner.calls} == {"/usr/bin/restorecon"}
    assert env.connect.asked == [*QUESTION]
    # Once more: nothing to do
    code, out, _err = fakes.assert_read_only(env, REMOVE)
    assert (code, out) == (0, "Nothing to do.\n")
    # The rollback brings it back, and says when libvirt does not know it
    preview = _json(env, "rollback", txid, "--dry-run")["plan"]
    assert [(change["kind"], change["target"]) for change in preview["changes"]] == [
        ("dir", HOOKS),
        ("dir", QEMU_D),
        ("file", HOOK),
    ]
    [note] = [note for note in preview["notes"] if "try-reload-or-restart" in note]
    assert "'sudo systemctl try-reload-or-restart %s'" % UNIT in note
    assert "only while no VM is starting" in note
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == installed
    assert _calls(env, "systemctl") == []


def test_bluevm_hooks_remove_nothing(hosts):
    # On a host that never had it; an ordinary user cannot see that
    env = hosts()
    assert _run(env, *REMOVE) == "Nothing to do.\n"
    env = hosts(euid=1000)
    out = _run(env, "remove-hooks", "--dry-run")
    assert "Needs root to check: %s." % HOOKS in out
    assert "It is" not in out
    _run(env, *REMOVE, wanted=hostcli.EXIT_NEEDS_ROOT)


def test_bluevm_hooks_remove_keeps_directories(hosts):
    # Somebody else's: no record tells that bluevm-host made them
    env = hosts(_installed)
    assert _dir_details(_plan(env, "remove-hooks")) == {HOOKS: NOT_OWN, QEMU_D: NOT_OWN}
    _applied(env, *REMOVE)
    assert (_names(env, HOOKS), _names(env, QEMU_D)) == (["qemu.d"], [])
    # Only the inner one is blueVM's
    env = _made_by_bluevm(hosts, lambda build: build.mkdir(HOOKS))
    assert _dir_details(_plan(env, "remove-hooks")) == {HOOKS: NOT_OWN, QEMU_D: OWN}
    _applied(env, *REMOVE)
    assert _names(env, HOOKS) == []
    # Both are, but something else is in use
    for name, left in ((QEMU_D + "/other", IN_USE), (HOOKS + "/network", OWN)):
        env = _made_by_bluevm(hosts)
        fakes.SysfsBuilder(env.root, env).write(name, FOREIGN, 0o755)
        plan = _plan(env, "remove-hooks")
        assert _dir_details(plan) == {HOOKS: IN_USE, QEMU_D: left}
        _applied(env, *REMOVE)
        assert _read(env, name) == FOREIGN
        assert _names(env, QEMU_D) == (["other"] if left == IN_USE else None)
        # Once it is empty, a second run takes the rest
        os.unlink(_local(env, name))
        assert _dir_details(_plan(env, "remove-hooks"))[HOOKS] == OWN
        _applied(env, *REMOVE)
        assert _names(env, HOOKS) is None
        assert _dir_details(_plan(env, "remove-hooks")) == {HOOKS: MISSING, QEMU_D: MISSING}


def test_bluevm_hooks_remove_edited(hosts):
    # What a user changed in it does not make it somebody else's
    env = _made_by_bluevm(hosts)
    fakes.SysfsBuilder(env.root, env).write(HOOK, PACKAGED + b"import sys\n", 0o700)
    _applied(env, *REMOVE)
    assert _names(env, HOOKS) is None


def _dir_step(path, status="applied", **fields):
    return dict({"kind": "dir", "status": status, "path": path}, **fields)


def test_bluevm_hooks_own_directories():
    made = {"state": "applied", "steps": [_dir_step(HOOKS, created=True)]}
    inner = {"state": "applied", "steps": [_dir_step(QEMU_D, created=True)]}
    gone = {"exists": False}
    removed = _dir_step(HOOKS, remove=True, created=None, after=gone)
    for records, own in [
        ([], set()),
        ([made, inner], {HOOKS, QEMU_D}),
        # After a repair by hand the directory may still be there
        ([dict(made, state="abandoned")], {HOOKS}),
        ([dict(made, state="rolled-back")], set()),
        ([dict(made, state="failed-restored")], set()),
        ([dict(made, state="applying")], set()),
        ([{"state": "invalid", "txid": "x"}], set()),
        # It was there already, or the step never ran
        ([{"state": "applied", "steps": [_dir_step(HOOKS, created=False)]}], set()),
        ([{"state": "abandoned", "steps": [_dir_step(HOOKS, "pending", created=True)]}], set()),
        ([{"state": "applied", "steps": [{"kind": "file", "status": "applied"}]}], set()),
        # Removed since, so one that is there now belongs to somebody else
        ([made, {"state": "applied", "steps": [removed]}], set()),
        ([made, {"state": "rolled-back", "steps": [removed]}], {HOOKS}),
        ([made, {"state": "applied", "steps": [removed]}, made], {HOOKS}),
        # The removal found it in use and left it
        ([made, {"state": "applied", "steps": [dict(removed, after={"exists": True})]}], {HOOKS}),
    ]:
        assert hooks.own_directories(records) == own, records


def test_bluevm_hooks_remove_directories_of_others(hosts):
    # The same, on a host: blueVM's directories are gone, and new ones came
    env = _made_by_bluevm(hosts)
    _applied(env, *REMOVE)
    _installed(fakes.SysfsBuilder(env.root, env))
    assert _dir_details(_plan(env, "remove-hooks")) == {HOOKS: NOT_OWN, QEMU_D: NOT_OWN}


@pytest.mark.parametrize("missing", ["virtqemud", "systemctl", "package", "good package", "trust"])
def test_bluevm_hooks_remove_needs_nothing(hosts, missing):
    # The way out works also when nothing else does
    def prepare(build):
        _installed(build)
        if missing == "package":
            build.remove(SOURCE)
        elif missing == "good package":
            build.write(SOURCE, b"")
        elif missing == "trust":
            build.mkdir(fakes.CODE_DIR, 0o777)
        else:
            build.remove("/usr/bin/" + missing)

    env = hosts(prepare)
    _applied(env, *REMOVE)
    assert _names(env, QEMU_D) == []


# Records of other commands


def _put_record(env, txid, change_id, state="applying", text=None):
    """A record that another bluevm-host left, or ``text`` in its place"""
    created = txn.txid_created(txid)
    data = {
        "format": 1,
        "txid": txid,
        "operation": txn.txid_operation(txid),
        "argv": [txn.txid_operation(txid), "--yes"],
        "created": created,
        "updated": created,
        "state": state,
        "applied_at": None,
        "rolled_back_at": None,
        "abandoned_at": None,
        "reboot_required": False,
        "change_ids": [change_id],
        "steps": [],
    }
    txn.TxStore(env).ensure_layout()
    directory = _local(env, txn.TxStore.txdir(txid))
    os.mkdir(directory, 0o700)
    path = os.path.join(directory, "record.json")
    with open(path, "w", encoding="ascii") as f:
        f.write(json.dumps(data) if text is None else text)
    os.chmod(path, 0o600)


@pytest.mark.parametrize(
    ("operation", "change_id"),
    [("setup-iommu", "kernel-args"), ("setup-vfio", "initramfs:7.1.3-300.fc45.x86_64")],
)
@pytest.mark.parametrize("text", [None, "{"])
def test_bluevm_hooks_remove_beside_others(hosts, operation, change_id, text):
    # R1-SEC-NF-02: an unfinished or unreadable change of something else does
    # not keep the user from the way out; install-hooks waits for it
    env = hosts(_installed)
    _put_record(env, "20261220T101500Z-%s-0001" % operation, change_id, text=text)
    code = "open-transaction" if text is None else "record-invalid"
    _refusal(env, "install-hooks", code)
    _applied(env, *REMOVE)
    assert _names(env, QEMU_D) == []


@pytest.mark.parametrize("operation", ["install-hooks", "remove-hooks"])
@pytest.mark.parametrize("text", [None, "{"])
def test_bluevm_hooks_remove_beside_its_own(hosts, monkeypatch, operation, text):
    # An unfinished change of the same files: its rollback is the way out, or
    # the command that --abandon names
    env = hosts(_installed)
    txid = "20261220T101500Z-%s-0001" % operation
    _put_record(env, txid, "file:" + HOOK, text=text)
    code = "open-transaction" if text is None else "record-invalid"
    _message, advice = _refusal(env, "remove-hooks", code)
    assert advice.endswith(" " + BY_HAND_LINE)
    assert RM_HOOK not in _refusal(env, "install-hooks", code)[1]
    # The same when the record appears after the preview
    with monkeypatch.context() as patch:
        patch.setattr(txn, "plan_refusals", lambda *_args: [])
        plan = _json(env, *REMOVE, wanted=hostcli.EXIT_REFUSED)["plan"]
    assert [item["advice"] for item in plan["refusals"]] == [advice]
    if text is None:
        assert "'sudo bluevm-host rollback %s'" % txid in advice
        return
    assert "'sudo bluevm-host rollback %s --abandon'" % txid in advice
    out = _run(env, "rollback", txid, "--abandon", "--yes")
    assert "sudo rm -f %s" % HOOK in out
    assert "systemctl" not in out
    _applied(env, *REMOVE)


@pytest.mark.parametrize("prepare", [_installed, _container])
def test_bluevm_hooks_remove_beside_two_records(hosts, prepare):
    # The way out by hand is said once, as the last one of what helps with
    # the records, and it does not lead around any other refusal
    env = hosts(prepare)
    others = ["container"] if prepare is _container else []
    txids = ["20261220T101500Z-install-hooks-0001", "20261220T101600Z-remove-hooks-0002"]
    for txid in txids:
        _put_record(env, txid, "file:" + HOOK)
    refusals = _refusals(env, "remove-hooks")
    assert [code for code, _message, _advice in refusals] == others + ["open-transaction"] * 2
    assert [message.split()[0] for _code, message, _advice in refusals[-2:]] == txids
    *before, last = [advice for _code, _message, advice in refusals]
    assert last.endswith(" " + BY_HAND_LINE)
    assert not [advice for advice in before if RM_HOOK in advice]


def test_bluevm_hooks_remove_beside_unsafe_records(hosts):
    # Others than root can write to the records, so nothing goes by them:
    # only the way out by hand is left
    env = hosts(_installed)
    txn.TxStore(env).ensure_layout()
    os.chmod(_local(env, "/var/lib/bluevm"), 0o775)
    code, _out, err = fakes.assert_read_only(env, REMOVE)
    assert code == hostcli.EXIT_ERROR
    assert "/var/lib/bluevm is not safe to use: its group can write to it." in err
    assert BY_HAND_LINE in err


# When remove-hooks fails, the hook stays, and so does whatever is wrong with
# it. The user must not be left without the command that removes it.

BY_HAND = "To remove the hook by hand, run this command:"
RM_HOOK = "sudo rm -f " + HOOK
BY_HAND_LINE = BY_HAND + " " + RM_HOOK
# The same after commands that restore what was there
LAST_BY_HAND = "To remove blueVM's hook files anyway, run the last command below too."
STEPS = "Finish with these commands:"
# For a second run, after one that did not finish has removed the hook
GONE = "The hook is gone already. To leave it so, run this command:"


def _by_hand(env, commands):
    """Do what the printed commands say, on the fake host"""
    for part in " && ".join(commands).split(" && "):
        sudo, tool, *args = shlex.split(part)
        assert sudo == "sudo"
        if tool == "bluevm-host":
            _run(env, *args, "--yes")
        elif tool == "rm":
            assert args.pop(0) == "-f"
            for path in args:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(_local(env, path))
        elif tool == "install":
            *options, backup, path = args
            owner = ["-o", str(os.getuid()), "-g", str(os.getgid())]
            assert options == ["-T", "-m", "0755", *owner]
            shutil.copyfile(_local(env, backup), _local(env, path))
            os.chmod(_local(env, path), 0o755)
        else:
            assert (tool, args) == ("restorecon", [HOOK])


@pytest.mark.parametrize("broken", ["link", "mode", "restorecon"])
def test_bluevm_hooks_remove_error(hosts, broken):
    # Before anything is changed: no place for the record that only root can
    # change, or a tool is missing
    def host(prepare):
        def broken_host(build):
            prepare(build)
            if broken == "link":
                build.mkdir("/srv/bluevm")
                build.symlink(STATE, "/srv/bluevm")
            elif broken == "mode":
                build.mkdir(STATE, 0o777)
            else:
                build.remove("/usr/bin/restorecon")

        return hosts(broken_host)

    env = host(_installed)
    if broken == "restorecon":
        # Only the new directories of the store need it, but there are none yet
        _message, advice = _refusal(env, "remove-hooks", "no-restorecon")
        assert advice.endswith(" " + BY_HAND_LINE)
    else:
        code, _out, err = fakes.run_cli(env, REMOVE)
        assert code == hostcli.EXIT_ERROR
        assert err.startswith("Unexpected error: ")
        assert err.endswith(" %s\n" % BY_HAND_LINE)
        message = _json(env, *REMOVE, wanted=hostcli.EXIT_ERROR)["error"]["message"]
        assert message.endswith(" " + BY_HAND_LINE)
    assert _names(env, QEMU_D) == ["bluevm"]
    # Also when nobody can trust the directories, but not for a file of
    # somebody else, nor when the hook is gone
    _code, out, err = fakes.run_cli(host(UNSAFE["link-qemu.d"]), REMOVE)
    assert RM_HOOK in out + err
    for prepare in (FOREIGN_FILES["script"][0], lambda build: build.mkdir(QEMU_D)):
        _code, out, err = fakes.run_cli(host(prepare), REMOVE)
        assert BY_HAND not in out + err


def test_bluevm_hooks_remove_unreadable(hosts, monkeypatch):
    # A hook that the disk cannot read any more: rm does not need to
    env = hosts(_installed)
    _fail_read(monkeypatch, env, HOOK)
    code, _out, err = fakes.run_cli(env, REMOVE)
    assert code == hostcli.EXIT_ERROR
    assert err.endswith(" %s\n" % BY_HAND_LINE)


def _busy_result(env, wanted=hostcli.EXIT_BUSY):
    """The result of remove-hooks while another bluevm-host has the setup lock"""
    with open(_local(env, txn.SETUP_LOCK), "rb") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        return _json(env, *REMOVE, wanted=wanted)["result"]


def test_bluevm_hooks_remove_busy(hosts, monkeypatch):
    env = _made_by_bluevm(hosts)
    result = _busy_result(env)
    assert "still working" in result["messages"][0]
    assert (result["messages"][1:], result["manual_steps"]) == ([BY_HAND], [RM_HOOK])
    # The other one was a remove-hooks too, and has done it
    sleep = env.sleep

    def removed(seconds):
        sleep(seconds)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_local(env, HOOK))

    monkeypatch.setattr(env, "sleep", removed)
    result = _busy_result(env)
    assert (len(result["messages"]), result["manual_steps"]) == (1, [])


def test_bluevm_hooks_remove_leftovers_by_hand(hosts, monkeypatch):
    # libvirt runs what a killed bluevm-host left too, with or without a hook.
    # The command names only files that bluevm-host itself makes.
    env = _made_by_bluevm(hosts)
    build = fakes.SysfsBuilder(env.root, env)
    for name in ("x.0", "other.00112233", "bluevm.0011223g", "bluevm.001122334"):
        build.write("%s/.bluevm-%s.tmp" % (QEMU_D, name), FOREIGN, 0o755)
    build.write(STRAY + "~", FOREIGN, 0o755)
    build.write(QEMU_D + "/.bluevm-bluevm.00112244.tmp", OLD_HOOK, 0o644)
    assert _busy_result(env)["manual_steps"] == [RM_HOOK]
    build.write(STRAY, OLD_HOOK, 0o755)
    command = RM_HOOK + " " + STRAY
    assert _busy_result(env)["manual_steps"] == [command]
    found = hooks.hook_state(env)
    # The names are those of HostWriter, by one pattern (S7N-05)
    temps = env.writer.temp_files(HOOK)
    assert found.leftovers == [path for path in temps if path in found.strays] == [STRAY]
    with monkeypatch.context() as patch:
        patch.setattr(hostwrite, "_TEMP_NAME_RE", re.compile("(another name)"))
        assert (found.leftovers, env.writer.temp_files(HOOK)) == ([], [])
    os.unlink(_local(env, HOOK))
    result = _busy_result(env)
    assert (result["messages"][1:], result["manual_steps"]) == ([BY_HAND], [command])
    _by_hand(env, [command])
    result = _busy_result(env)
    assert (result["messages"][1:], result["manual_steps"]) == ([], [])


@pytest.mark.parametrize("moment", ["waiting", "removed"])
def test_bluevm_hooks_remove_cancelled(hosts, monkeypatch, moment):
    # Who stops the command still has the hook that keeps the VMs from starting
    env = _made_by_bluevm(hosts)
    failed = hostcli.EXIT_FAILED_RESTORED

    def cancel(*_args):
        env.cancel = "SIGINT"

    if moment == "waiting":
        monkeypatch.setattr(env, "sleep", cancel)
        result = _busy_result(env, failed)
        message = "Cancelled by SIGINT; nothing was changed."
    else:
        apply = hooks.HookStep.apply
        monkeypatch.setattr(hooks.HookStep, "apply", lambda *args: cancel(apply(*args)))
        result = _json(env, *REMOVE, wanted=failed)["result"]
        message = "Cancelled by SIGINT; the previous state was restored."
    assert (result["messages"], result["manual_steps"]) == ([message, BY_HAND], [RM_HOOK])
    assert _names(env, QEMU_D) == ["bluevm"]


@pytest.mark.parametrize("end", ["back", "gone", "foreign"])
def test_bluevm_hooks_remove_full_disk(hosts, monkeypatch, end):
    # From the removal of the hook on, the record cannot be written, so it
    # stays open. The steps that close it bring the hook back.
    env = _made_by_bluevm(hosts)
    if end != "back":
        env.faults = fakes.FaultPlan().at("write", path=HOOK)
    write = getattr(txn.TxStore, "_write_record")
    full = []

    def write_record(store, record):
        if not full and not os.path.exists(_local(env, HOOK)):
            full.append(True)
            if end == "foreign":
                fakes.SysfsBuilder(env.root, env).write(HOOK, FOREIGN, 0o755)
        if full:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        write(store, record)

    with monkeypatch.context() as patch:
        patch.setattr(txn.TxStore, "_write_record", write_record)
        result = _json(env, *REMOVE, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)["result"]
    assert _names(env, QEMU_D) == ([] if end == "gone" else ["bluevm"])
    *repair, rollback = [step for step in result["manual_steps"] if step != RM_HOOK]
    assert rollback == "sudo bluevm-host rollback " + result["txid"]
    assert [step.split()[1] for step in repair] == ([] if end == "back" else ["install"])
    if end == "foreign":
        # Nobody is told to delete the file of another program
        assert RM_HOOK not in result["manual_steps"]
        assert LAST_BY_HAND not in result["messages"]
        return
    assert result["manual_steps"][-1] == RM_HOOK
    assert result["messages"][-2:] == [LAST_BY_HAND, STEPS]
    advice = _refusal(env, "remove-hooks", "open-transaction")[1]
    if end == "gone":
        assert advice.endswith(" %s %s --abandon" % (GONE, rollback))
    else:
        assert advice.endswith(" " + BY_HAND_LINE)
    # The user has the choice, and no record is left that blocks a command
    _by_hand(env, result["manual_steps"][:-1])
    assert _read(env, HOOK) == PACKAGED
    _by_hand(env, [RM_HOOK])
    _applied(env, *REMOVE)
    assert _names(env, HOOKS) is None


def test_bluevm_hooks_remove_again(hosts):
    # Killed after the removal: the rollback of that run, which the refusal
    # names first, brings the hook back. Who runs remove-hooks wants it gone.
    env = _made_by_bluevm(hosts)
    env.faults = fakes.FaultPlan().at("fsync-dir", path=HOOK, crash=True)
    fakes.run_cli(env, REMOVE, expect_crash=True)
    env = fakes.recover(env.faults.frozen, connect=Libvirt())
    [txid] = [name for name in fakes.txid_dirs(env.root) if "-remove-hooks-" in name]
    abandon = "sudo bluevm-host rollback %s --abandon" % txid
    advice = _refusal(env, "remove-hooks", "open-transaction")[1]
    assert "'sudo bluevm-host rollback %s'" % txid in advice
    assert advice.endswith(" %s %s" % (GONE, abandon))
    assert GONE not in _refusal(env, "install-hooks", "open-transaction")[1]
    # S7N-04: what the user reads before the y names no way back to the hook
    preview = [*shlex.split(abandon)[2:], "--dry-run"]
    [change] = _json(env, *preview)["plan"]["changes"]
    assert change["details"][-1] == "The hook is gone already, so nothing is left to do by hand."
    assert "sudo " not in "\n".join(change["details"])
    # As long as libvirt runs what is left of one, the job is not done
    build = fakes.SysfsBuilder(env.root, env)
    build.write(STRAY, OLD_HOOK, 0o755)
    [change] = _json(env, *preview)["plan"]["changes"]
    assert "These commands would finish the job by hand:" in change["details"]
    build.remove(STRAY)
    _by_hand(env, [abandon])
    assert _names(env, QEMU_D) == []
    _applied(env, *REMOVE)
    assert _names(env, HOOKS) is None
    # Neither a run that is closed nor install-hooks brings a hook back that is gone
    _put_record(env, "20261220T101500Z-install-hooks-0001", "file:" + HOOK)
    advice = _refusal(env, "remove-hooks", "open-transaction")[1]
    assert GONE not in advice
    assert RM_HOOK not in advice


class _FullDisk(fakes.FaultPlan):
    """The write number ``first`` and all after it find no space on the disk"""

    def __init__(self, first):
        super().__init__()
        self.first = first
        self.writes = 0

    def hit(self, point, path, env):
        super().hit(point, path, env)
        self.writes += point == "write"
        if point == "write" and self.writes >= self.first:
            raise fakes.FaultInjected("%s: No space left on device" % path)


@pytest.mark.parametrize("before", [HOOK, STRAY, None])
def test_bluevm_hooks_remove_full_disk_anywhere(hosts, before):
    # Whenever the disk becomes full: remove-hooks does its job, or the last
    # command that it prints does, also when only what a killed bluevm-host
    # left was there. No rollback brings that back, so there is no command
    # once it is gone, nor when only the directories are left.
    start = _made_by_bluevm(hosts)
    if before != HOOK:
        os.unlink(_local(start, HOOK))
    if before == STRAY:
        fakes.SysfsBuilder(start.root, start).write(STRAY, OLD_HOOK, 0o755)
    command = RM_HOOK + (" " + STRAY if before == STRAY else "")
    make = _copies(start)
    failed, incomplete = hostcli.EXIT_FAILED_RESTORED, hostcli.EXIT_RESTORE_INCOMPLETE
    ends = []
    for first in range(1, 100):
        env = make()
        env.faults = _FullDisk(first)
        code, out, err = fakes.run_cli(env, REMOVE)
        there = before is not None and os.path.exists(_local(env, before))
        ends.append((code, there))
        by_hand = [line for line in out.splitlines() if RM_HOOK in line]
        needed = code != hostcli.EXIT_OK and (there or before == HOOK)
        assert by_hand == ["  " + command] * needed, out + err
        assert not by_hand or out.splitlines()[-1] == by_hand[0]
        assert out.count(LAST_BY_HAND) == (needed and code == incomplete), out
        assert GONE not in out
        if env.faults.writes < first:
            break
    assert ends[-1] == (hostcli.EXIT_OK, False)
    found = before is not None
    assert {(failed, found), (incomplete, found), (incomplete, False)} <= set(ends), ends


def test_bluevm_hooks_remove_fails_anywhere(hosts):
    # Whatever fails, once: the hook is gone, or the output says how to
    # remove it, on a line of its own that can be copied
    make = _copies(_made_by_bluevm(hosts))
    codes = set()
    for point in fakes.crash_points(make, REMOVE):
        env = make()
        env.faults = fakes.FaultPlan().at(*point.arguments())
        code, out, err = fakes.run_cli(env, REMOVE)
        if _names(env, QEMU_D) == ["bluevm"]:
            codes.add(code)
            by_hand = [BY_HAND, "  " + RM_HOOK]
            assert (out.splitlines()[-2:] == by_hand) == (code != hostcli.EXIT_ERROR), point
            assert RM_HOOK in out + err, point
    assert codes == {hostcli.EXIT_ERROR, hostcli.EXIT_FAILED_RESTORED}


# Ledgers


def _entry(uuid, state="running", added=8192, **fields):
    """The ledger entry of a VM for which the hook has added huge pages"""
    entry = {
        "format": 1,
        "kind": "vm",
        "uuid": uuid,
        "page_kib": 2048,
        "needed": 8192,
        "added": added,
        "persistent_before": 0,
        "target": 8192,
        "pool_at_release": None,
        "state": state,
        "created": 900.0,
        "updated": 900.0,
    }
    return dict(entry, **fields)


def _add_ledgers(build, *entries):
    """The ledger files ``entries``: an entry of a VM, or (name, content)"""
    build.mkdir(qemuhook.RUN_DIR)
    build.mkdir(qemuhook.LEDGER_DIR, 0o700)
    for entry in entries:
        name, data = entry if isinstance(entry, tuple) else (entry["uuid"], entry)
        build.write("%s/%s.json" % (qemuhook.LEDGER_DIR, name), json.dumps(data), 0o600)


def _ledgers(*entries):
    """For Hosts: the current hook, and _add_ledgers()"""

    def prepare(build):
        _installed(build)
        _add_ledgers(build, *entries)

    return prepare


STALE = "After the VM has stopped, run 'sudo bluevm-host hugepages free --stale'."


def _pages(name, pages=8192):
    text = "%d huge pages are still reserved for the VM %s, and only the hook gives them back when "
    return (text + "it stops. ") % (pages, name) + STALE


def test_bluevm_hooks_remove_ledgers(hosts):
    # Not refused: the pages stay reserved, and the user is told how to give
    # them back. A "running" ledger does not prove that the VM runs.
    connect = Libvirt(names={UUIDS[0]: "win11\n", UUIDS[2]: "other"})
    entries = [_entry(UUIDS[0]), _entry(UUIDS[1], added=1), _entry(UUIDS[2], "allocating", 0)]
    env = hosts(_ledgers(*entries), connect=connect)
    warnings = [
        _pages("win11\\x0a"),
        _pages(UUIDS[1], 1),
        "Huge pages may still be reserved for the VM other. " + STALE,
    ]
    assert _plan(env, "remove-hooks")["warnings"] == warnings
    # The names come after the ledgers were read, without the ledger lock
    # (SEC-06, the double tests it), and in one short question
    assert connect.asked == ["connect", *UUIDS]
    assert env.call_with_deadline.calls == [hooks.NAMES_SECONDS]
    assert env.ledger.writes == []
    _applied(env, *REMOVE)
    # The second look at the host, under the setup lock, asks nothing
    assert connect.asked == ["connect", *UUIDS] * 2
    # The ledgers stay, for "hugepages free". Until then the user is told
    # each time, also when the hook is already gone.
    names = ["%s.json" % uuid for uuid in UUIDS]
    assert _names(env, qemuhook.LEDGER_DIR) == names
    assert _run(env, *REMOVE).splitlines() == ["Nothing to do.", *warnings]
    plan = _plan(env, "remove-hooks")
    assert (plan["notes"], plan["warnings"]) == (warnings, [])


def test_bluevm_hooks_remove_ledgers_without_pages(hosts):
    # Nothing of these is left behind when the hook goes, and a file that
    # cannot be read keeps nobody from the way out
    manual = _entry(None, "allocated", kind="manual")
    del manual["uuid"]
    entries = [_entry(UUIDS[0], added=0), _entry(UUIDS[1], "starting", 0)]
    env = hosts(_ledgers(*entries, ("manual-2048", manual), (UUIDS[2], "no entry")))
    assert [item.status for item in env.ledger.files()] == ["valid"] * 2 + ["corrupt", "valid"]
    assert _plan(env, "remove-hooks")["warnings"] == []
    assert env.connect.asked == []
    _applied(env, *REMOVE)


@pytest.mark.parametrize("how", ["timeout", "refused"])
def test_bluevm_hooks_remove_without_names(hosts, how):
    # SEC-18: a libvirt that hangs in a hook costs 5 s, once, and the UUID
    # stands for the name
    seams = {"call_with_deadline": fakes.InlineDeadline(timeouts=5)}
    if how == "refused":
        seams = {"connect": fakes.no_connection}
    env = hosts(_ledgers(_entry(UUIDS[0])), **seams)
    assert _plan(env, "remove-hooks")["warnings"] == [_pages(UUIDS[0])]
    calls = env.call_with_deadline.calls
    del calls[:]
    _applied(env, *REMOVE)
    assert calls == [hooks.NAMES_SECONDS]
    assert _names(env, QEMU_D) == []


def test_bluevm_hooks_remove_ledgers_unprivileged(hosts):
    # Only root may read them, so an ordinary user is told nothing about them
    env = hosts(_ledgers(_entry(UUIDS[0])), euid=1000)
    plan = _plan(env, "remove-hooks")
    assert plan["warnings"] == []
    assert UUIDS[0] not in json.dumps(plan)
    assert env.connect.asked == []


def test_bluevm_hooks_rollback_ledgers(hosts):
    # The rollback of an install takes the hook away, too
    env = hosts()
    _result, txid = _applied(env, *INSTALL)
    _add_ledgers(fakes.SysfsBuilder(env.root, env), _entry(UUIDS[0]))
    preview = _json(env, "rollback", txid, "--dry-run")["plan"]
    assert _pages(UUIDS[0]) in preview["notes"]
    # The one of an update leaves a hook that gives them back
    env = hosts(_hook_file(OLD_HOOK))
    _result, txid = _applied(env, *INSTALL)
    _add_ledgers(fakes.SysfsBuilder(env.root, env), _entry(UUIDS[0]))
    preview = _json(env, "rollback", txid, "--dry-run")["plan"]
    assert not [note for note in preview["notes"] if "huge pages" in note]


###########
# Crashes #
###########


def _copies(env):
    """A function that gives an env over a copy of this host as it is now"""
    frozen = fakes.freeze(env)

    def make():
        path = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
        shutil.copytree(frozen, path, symlinks=True)
        return fakes.recover(path, connect=Libvirt())

    return make


MODPROBE_FILE = "/etc/modprobe.d/bluevm-vfio.conf"


def operation_other():
    """A subcommand that changes something else, after any end of the two commands"""
    step = txn.FileStep(MODPROBE_FILE, b"# another change\n", 0o644)
    return hostcli.Operation(
        "test-other",
        "Another change",
        inspect=lambda _env, _args: None,
        plan=lambda _facts, _args: txn.Plan("test-other", [step.change(None)], [step]),
    )


@pytest.fixture(name="other")
def _other(monkeypatch):
    monkeypatch.setitem(hostcli.SUBCOMMANDS, "test-other", (__name__, "operation_other"))
    monkeypatch.setitem(txn.OPERATION_CHANGE_IDS, "test-other", ("file:" + MODPROBE_FILE,))
    return ["test-other", "--yes"]


WINDOWS = {
    "apply": {"pre-txid", "none", "open", "closed"},
    "restore": {"open", "closed"},
    "rollback": {"open", "closed"},
}


@pytest.mark.parametrize("run", fakes.CrashMatrix.RUNS)
@pytest.mark.parametrize("command", ["install-hooks", "remove-hooks"])
def test_bluevm_hooks_crash_matrix(hosts, other, command, run):
    # T-05: a crash at any point of the command, of its restore and of its
    # rollback. What is left always leads back to the start.
    def prepare(build):
        build.mkdir(os.path.dirname(MODPROBE_FILE))

    def make():
        return hosts(prepare)

    if command == "remove-hooks":
        make = _copies(_made_by_bluevm(hosts, prepare))
    matrix = fakes.CrashMatrix(make, [command, "--yes"], other, connect=Libvirt())
    points = matrix.points(run)
    assert {point.window for point in points} == WINDOWS[run]
    # libvirt is only told about a first hook, never while a change is undone
    reload = " ".join(RELOAD)
    reloads = [point.point for point in points if (point.path or "").startswith(reload)]
    first = command == "install-hooks" and run == "apply"
    assert reloads == (["runner:before", "runner:after"] if first else [])
    for point in points:
        matrix.check(run, point)


def test_bluevm_hooks_crash_update(hosts):
    # A crash while the hook is replaced: always a whole one, old or new
    matrix = fakes.CrashMatrix(
        lambda: hosts(_hook_file(OLD_HOOK)), INSTALL, REMOVE, connect=Libvirt()
    )
    points = [point for point in matrix.points("apply") if point.path == HOOK]
    assert {point.point for point in points} >= {"create-temp", "rename", "label", "verify"}
    for point in points:
        env = matrix.make()
        env.faults = point.faults()
        fakes.run_cli(env, INSTALL, expect_crash=True)
        found = fakes.recover(env.faults.frozen, connect=Libvirt())
        assert _names(found, QEMU_D) == ["bluevm"]
        assert _read(found, HOOK) in (OLD_HOOK, PACKAGED)
        _run(found, "rollback", matrix.txid, "--yes")
        assert fakes.host_tree(found.root) == matrix.start
        shutil.rmtree(os.path.dirname(env.root))


@pytest.mark.parametrize("path", [HOOKS, QEMU_D])
def test_bluevm_hooks_crash_new_directory(hosts, path):
    # T-NF-05: between the mkdir and the "applied" save no record says that
    # the directory was made, only that it was missing before
    env = hosts()
    start = fakes.host_tree(env.root)
    env.faults = fakes.FaultPlan().at("label", path=path, crash=True)
    fakes.run_cli(env, INSTALL, expect_crash=True)
    env = fakes.recover(env.faults.frozen, connect=Libvirt())
    assert os.path.isdir(_local(env, path))
    [txid] = fakes.txid_dirs(env.root)
    step = _record(env, txid)["steps"][[HOOKS, QEMU_D].index(path)]
    assert (step["status"], step["created"], step["before"]) == (
        "applying",
        None,
        {"exists": False},
    )
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start


################
# host-devices #
################


def _one(results, check_id):
    """The only result of a check, which must have this id"""
    [result] = results
    assert result.check_id == check_id
    return result


def test_bluevm_hooks_check_host_devices(hosts):
    # The disks and the keyboards of the host, with what makes them so
    env = hosts.reference(euid=1000)
    result = _one(hooks.check_host_devices(env, None), "host-devices")
    assert (result.status, result.note, result.advice) == (INFO, True, None)
    assert result.detail.splitlines() == [
        "%s NVMe: /, /home, /boot, /boot/efi, btrfs" % NVME,
        "%s USB: keyboard on USB device fffe:1001" % USB,
    ]


def test_bluevm_hooks_check_host_devices_usb(hosts):
    # A USB disk is named itself, beside its controller
    def prepare(build):
        stick = build.usb_device(USB, "7", 0xFFFE, 0x2001, [(8, 6, 0x50, "")])
        build.mkdir(stick + "/block/sdb/sdb1")
        for name, number, devpath in (("sdb", 16, "/block/sdb"), ("sdb1", 17, "/block/sdb/sdb1")):
            build.write(stick + devpath + "/dev", "8:%d\n" % number)
            build.symlink("/sys/class/block/" + name, stick + devpath)
            build.symlink("/sys/dev/block/8:%d" % number, stick + devpath)
            build.write("/dev/" + name, "")
        build.write(stick + "/block/sdb/sdb1/partition", "1\n")
        build.mountinfo([(60, 1, "8:17", "/", "/media", "ext4", "/dev/sdb1", "rw")])

    env = hosts.reference(prepare)
    result = _one(hooks.check_host_devices(env, None), "host-devices")
    controller, disk = result.detail.splitlines()[1:]
    assert controller == "%s USB: /media, keyboard on USB device fffe:1001" % USB
    assert disk == "USB fffe:2001: /media"


def test_bluevm_hooks_check_host_devices_unclear(hosts):
    # What the hook cannot classify it refuses, so the user should know why
    def prepare(build):
        build.write("/proc/self/mountinfo", "36 1 8:77 / /data rw - ext4 /dev/sdz1 rw\n")

    result = _one(hooks.check_host_devices(hosts(prepare), None), "host-devices")
    assert (result.status, result.note) == (WARNING, False)
    [line] = result.detail.splitlines()
    assert line.startswith("The hook refuses VM devices it cannot classify: ")
    assert "8:77" in line


def test_bluevm_hooks_check_host_devices_none(hosts):
    result = _one(hooks.check_host_devices(hosts(), None), "host-devices")
    assert (result.status, result.note) == (INFO, True)
    assert result.detail == "No disk or keyboard of this host was found."


########
# hook #
########


def _hook_results(env):
    """[(status, first line of the detail, advice, action, note)] of the check "hook" """
    results = hooks.check_hook(env, None)
    assert {result.check_id for result in results} == {"hook"}
    return [
        (item.status, item.detail.splitlines()[0], item.advice or "", item.action, item.note)
        for item in results
    ]


INSTALL_ADVICE = "Run 'sudo bluevm-host install-hooks'."


def test_bluevm_hooks_check_hook_ok(hosts):
    env = hosts(_installed)
    text = "%s is installed and current (format 1)." % HOOK
    assert _hook_results(env) == [(OK, text, "", None, False)]
    # What the command leaves is what the check wants to see
    env = hosts.reference()
    _applied(env, *INSTALL)
    assert _hook_results(env) == [(OK, text, "", None, False)]


@pytest.mark.parametrize(
    ("prepare", "status", "text"),
    [
        (None, WARNING, "The hook of blueVM is not installed."),
        (
            _hook_file(OLD_HOOK),
            WARNING,
            "The installed hook is not that of this version of blueVM.",
        ),
        (_hook_file(PACKAGED, 0o644), ERROR, "libvirt does not run the hook of blueVM, because"),
        (_hook_file(PACKAGED, 0o775), ERROR, "Not only root can change %s, and" % HOOK),
        (_hook_file(OLD_HOOK, 0o757), ERROR, "Not only root can change %s, and" % HOOK),
        (_hook_file(PACKAGED, 0o700), WARNING, "The owner or the mode of %s is not that" % HOOK),
    ],
)
def test_bluevm_hooks_check_hook_outdated(hosts, prepare, status, text):
    # SEC-20, T-NF-10: which hook there is, and the command that repairs it
    env = hosts(prepare)
    result = _one(hooks.check_hook(env, None), "hook")
    assert (result.status, result.advice, result.action) == (
        status,
        INSTALL_ADVICE,
        "install-hooks",
    )
    first, installed, packaged = result.detail.splitlines()
    assert first.startswith(text)
    assert packaged == "Packaged: format 1, sha256 " + SHA256
    found = "none"
    if prepare is not None:
        found = "format 1, sha256 " + hashlib.sha256(_read(env, HOOK)).hexdigest()
    assert installed == "Installed: " + found
    _applied(env, *INSTALL)
    assert [status for status, *_rest in _hook_results(env)] == [OK]


def test_bluevm_hooks_check_hook_format(hosts):
    # A hook of another format, or one whose number nobody can read
    for number, text in ((b" 7", "7"), (b"", "unknown"), (b" x", "unknown")):
        data = PACKAGED.replace(hooks.MARKER.encode() + b" 1", hooks.MARKER.encode() + number, 1)
        result = _one(hooks.check_hook(hosts(_hook_file(data)), None), "hook")
        assert "Installed: format %s, sha256 " % text in result.detail


def test_bluevm_hooks_check_hook_owner(hosts, monkeypatch):
    # Another user than root owns it: tests cannot give files away
    env = hosts(_installed)
    found = hooks.hook_state(env)
    found.state.uid = env.trusted_uid + 1
    monkeypatch.setattr(hooks, "hook_state", lambda _env: found)
    [(status, text, advice, action, _note)] = _hook_results(env)
    assert (status, advice, action) == (ERROR, INSTALL_ADVICE, "install-hooks")
    assert text.startswith("Not only root can change %s, and libvirt runs it as root" % HOOK)
    # The group of root is no danger, only not that of the package
    found.state.uid, found.state.gid = env.trusted_uid, env.trusted_gid + 1
    assert _hook_results(env)[0][0] == WARNING


def test_bluevm_hooks_check_hook_label(hosts):
    env = hosts(_installed)
    fakes.FakeRestorecon.mislabel(env, HOOK)
    text = "%s does not have the SELinux label of the policy." % HOOK
    assert _hook_results(env) == [(WARNING, text, INSTALL_ADVICE, "install-hooks", False)]
    # restorecon that fails says nothing: neither OK nor wrong
    env = hosts(_installed)
    fakes.FakeRestorecon.fail(env, HOOK)
    text = "The SELinux label of %s is not known." % HOOK
    assert _hook_results(env) == [(INFO, text, "", None, False)]
    env = hosts(lambda build: _installed(build) or build.remove("/usr/bin/restorecon"))
    assert _hook_results(env) == [(INFO, text, "", None, False)]
    # Without SELinux there is no label
    env = hosts(_installed, selinux="disabled")
    fakes.FakeRestorecon.mislabel(env, HOOK)
    assert _hook_results(env)[0][0] == OK


@pytest.mark.parametrize("name", FOREIGN_FILES)
def test_bluevm_hooks_check_hook_foreign(hosts, name):
    # install-hooks would refuse it, so no button may offer that
    prepare, option = FOREIGN_FILES[name]
    [(status, text, advice, action, _note)] = _hook_results(hosts(prepare))
    assert (status, action) == (ERROR, None)
    if name in NOT_RUN:
        assert text == "%s is not the hook of blueVM, so the hook is not installed." % HOOK
    else:
        assert text == (
            "%s is not the hook of blueVM; libvirt runs it when any VM starts or stops." % HOOK
        )
    assert "'sudo rm %s %s'" % (option, HOOK) in advice


@pytest.mark.parametrize("name", UNSAFE)
def test_bluevm_hooks_check_hook_unsafe(hosts, name):
    [(status, text, advice, action, _note)] = _hook_results(hosts(UNSAFE[name]))
    assert (status, action) == (ERROR, None)
    assert (HOOKS if name.endswith("-hooks") else QEMU_D) in text
    # Nobody ran a command that could be run again
    assert advice == SAFE_DIRS + "Repair that. " + INSTALL_ADVICE


@pytest.mark.parametrize(
    ("mode", "label", "wrong"),
    [
        (0o755, "fail", None),
        (0o755, "mislabel", (WARNING, "%s does not have the SELinux label" % HOOK)),
        (0o777, "fail", (ERROR, "Not only root can change %s, and" % HOOK)),
        (0o644, "fail", (ERROR, "libvirt does not run the hook of blueVM, because")),
    ],
)
def test_bluevm_hooks_check_hook_package(hosts, mode, label, wrong):
    # Nothing can be compared with a package that is broken itself, but what
    # is wrong with the installed hook alone is no smaller problem then
    def prepare(build):
        build.write(HOOK, OLD_HOOK, mode)
        build.write(SOURCE, b"")

    env = hosts(prepare)
    getattr(fakes.FakeRestorecon, label)(env, HOOK)
    *installed, (status, text, advice, action, _note) = _hook_results(env)
    assert (status, advice, action) == (WARNING, "Install blueVM again.", None)
    assert text.startswith("The hook of this blueVM cannot be used: ")
    assert len(installed) == (wrong is not None)
    for status, text, advice, action, _note in installed:
        # No button for install-hooks, which refuses until then
        assert (status, action) == (wrong[0], None)
        assert advice == "Install blueVM again. " + INSTALL_ADVICE
        assert text.startswith(wrong[1])
        lines = hooks.check_hook(env, None)[0].detail.splitlines()[1:]
        assert lines == ["Installed: format 1, sha256 " + hashlib.sha256(OLD_HOOK).hexdigest()]


def test_bluevm_hooks_check_hook_foreign_and_package(hosts):
    # install-hooks refuses for both reasons, so both are said at once
    def prepare(build):
        build.write(HOOK, FOREIGN, 0o755)
        build.write(SOURCE, b"")

    foreign, package = _hook_results(hosts(prepare))
    assert foreign[0] == ERROR
    assert foreign[1].startswith("%s is not the hook of blueVM; " % HOOK)
    assert package[0] == WARNING
    assert package[1].startswith("The hook of this blueVM cannot be used: ")
    assert package[2:] == ("Install blueVM again.", None, False)


@pytest.mark.parametrize("state", ["applied", "applying", "invalid"])
def test_bluevm_hooks_check_hook_unfinished(hosts, state):
    # install-hooks is refused beside an open or invalid record, so every
    # advice that names it begins with the command that closes that one
    def broken_package(build):
        build.write(HOOK, FOREIGN, 0o755)
        build.remove(SOURCE)

    txid = "20261220T101500Z-setup-vfio-0001"
    first = {
        "applied": "",
        "applying": "First finish %s with 'sudo bluevm-host rollback %s'. " % (txid, txid),
        "invalid": "First finish %s with 'sudo bluevm-host rollback %s --abandon'. " % (txid, txid),
    }[state]
    for prepare, advice in (
        (None, INSTALL_ADVICE),
        (_files(STRAY), "Run 'sudo bluevm-host remove-hooks', then "),
        (_hook_file(FOREIGN), "If nobody needs it, remove it with "),
        (broken_package, "If nobody needs it, remove it with "),
        (UNSAFE["mode-hooks"], SAFE_DIRS + "Repair that. "),
    ):
        env = hosts(prepare)
        text = "{" if state == "invalid" else None
        _put_record(env, txid, "initramfs:6.1", state, text)
        found = [item[2] for item in _hook_results(env) if "install-hooks" in item[2]]
        assert [text.startswith(first + advice) for text in found] == [True]


def test_bluevm_hooks_check_hook_unprivileged(hosts):
    env = hosts(_installed, euid=1000)
    assert _hook_results(env) == [(INFO, "Needs root to check: %s." % HOOKS, "", None, False)]


def test_bluevm_hooks_check_hook_strays(hosts):
    # SEC-13: what a killed bluevm-host left would run at every VM start
    other = QEMU_D + "/.bluevm-x.0.tmp"
    env = hosts(_files(STRAY, other))
    result = _one(hooks.check_hook(env, None), "hook")
    assert (result.status, result.action) == (ERROR, "install-hooks")
    assert result.detail.splitlines()[1:] == [STRAY, other]
    assert result.advice == (
        "Run 'sudo bluevm-host remove-hooks', then 'sudo bluevm-host install-hooks'."
    )
    # Any x bit will do for libvirt; a file without one is only litter
    for mode in (0o610, 0o601):
        assert _hook_results(hosts(_files(STRAY, mode=mode)))[0][0] == ERROR
    assert _hook_results(hosts(_files(STRAY, mode=0o644)))[0][0] == OK


# Names that a package manager, an editor or a user leaves; libvirt runs
# hidden ones too, but no directory and nothing without the x bit
LEFTOVERS = [QEMU_D + "/" + name for name in ("10-own", ".hidden", "bluevm.rpmsave", "bluevm~")]


def test_bluevm_hooks_check_hook_others(hosts):
    def prepare(build):
        _files(*LEFTOVERS)(build)
        build.write(QEMU_D + "/README", "text\n")
        build.mkdir(QEMU_D + "/directory")
        build.symlink(QEMU_D + "/dangling", "/nowhere")
        build.symlink(QEMU_D + "/link", "/srv/a\nb")
        build.write("/srv/a\nb", FOREIGN, 0o755)
        # libvirt runs it before those in qemu.d
        build.write(HOOKS + "/qemu", FOREIGN, 0o755)
        build.write(HOOKS + "/network", FOREIGN, 0o755)

    env = hosts(prepare)
    results = hooks.check_hook(env, None)
    assert [result.status for result in results] == [OK, INFO]
    others = results[1]
    assert (others.note, others.advice, others.action) == (True, None, None)
    header, *paths = others.detail.splitlines()
    assert "only the message of the last one that failed is shown" in header
    assert paths == [HOOKS + "/qemu"] + sorted([*LEFTOVERS, QEMU_D + "/link"])
    # They are the user's: no command touches them
    before = {path: _read(env, path) for path in paths}
    _applied(env, *REMOVE)
    _applied(env, *INSTALL)
    assert {path: _read(env, path) for path in paths} == before


def test_bluevm_hooks_check_hook_unreadable(hosts, monkeypatch):
    # Nobody may be told to delete a file as a copy that nobody could read
    env = hosts(_files(LEFTOVERS[0]))
    _fail_read(monkeypatch, env, LEFTOVERS[0])
    assert hooks.hook_state(env).copies == []
    assert [status for status, *_rest in _hook_results(env)] == [OK, INFO]


def test_bluevm_hooks_check_hook_copies(hosts):
    # Two copies would reserve the pages twice, or an old one fails
    copy, odd = QEMU_D + "/bluevm.rpmsave", QEMU_D + "/bluevm copy"

    def prepare(build):
        _installed(build)
        build.write(copy, OLD_HOOK, 0o755)
        build.write(odd, PACKAGED, 0o755)

    env = hosts(prepare)
    result = _one(hooks.check_hook(env, None), "hook")
    assert (result.status, result.action, result.note) == (WARNING, None, False)
    assert result.detail.splitlines()[1:] == [odd, copy]
    command = "sudo rm -f '%s' %s" % (odd, copy)
    assert result.advice == "Remove them: '%s'" % command
    # Both commands name them too, and leave them
    for command_name in ("install-hooks", "remove-hooks"):
        notes = _plan(env, command_name)["notes"]
        assert [note for note in notes if "'%s'" % command in note]
    _applied(env, *REMOVE)
    assert _names(env, QEMU_D) == ["bluevm copy", "bluevm.rpmsave"]


@pytest.mark.parametrize(
    ("path", "mode"),
    [
        (qemuhook.RUN_DIR, 0o700),
        (qemuhook.RUN_DIR, None),
        (qemuhook.LEDGER_DIR, 0o755),
        (qemuhook.LEDGER_DIR, None),
    ],
)
def test_bluevm_hooks_check_hook_run_dirs(hosts, path, mode):
    # The hook corrects a mode, but it stops every start at another type or
    # owner; both show that the tmpfiles entry did not do its work
    def prepare(build):
        _installed(build)
        build.mkdir(qemuhook.RUN_DIR)
        build.mkdir(qemuhook.LEDGER_DIR, 0o700)
        if mode is None:
            build.remove(path)
            build.write(path, "")
        else:
            build.mkdir(path, mode)

    [(status, text, advice, action, _note)] = _hook_results(hosts(prepare))
    assert (status, action) == (WARNING, None)
    wanted = "0755" if path == qemuhook.RUN_DIR else "0700"
    assert text.startswith("%s is not a directory of root with the mode %s;" % (path, wanted))
    assert advice.startswith("Restart the computer")


def test_bluevm_hooks_check_hook_run_dirs_ok(hosts):
    # As the tmpfiles entry makes them, and as an ordinary user sees them
    for euid, status in ((0, OK), (1000, INFO)):
        env = hosts(_ledgers(), euid=euid)
        assert [item[0] for item in _hook_results(env)] == [status]


def test_bluevm_hooks_check_hook_and_the_wizard(hosts):
    # The engine of the wizard trusts the hook only with an OK (W1)
    hook_ok = getattr(provisioning, "_hook_ok")
    assert hook_ok(hooks.check_hook(hosts(_files(QEMU_D + "/10-own")), None))
    for env in (
        hosts(),
        hosts(_hook_file(OLD_HOOK)),
        hosts(_files(STRAY)),
        hosts(_installed, euid=1000),
    ):
        assert not hook_ok(hooks.check_hook(env, None))


#################
# selinux-hooks #
#################

ALLOWED_TEXT = "The SELinux policy lets libvirt run hooks in the domain virtqemud_t."
FEDORA_TEXT = (
    "The SELinux policy has no rule that lets libvirt run hooks (file:execute, "
    "file:execute_no_trans). They run because the policy makes the domain virtqemud_t permissive. "
    "Fedora may change that; then no VM starts while the hook is installed, and 'sudo bluevm-host "
    "remove-hooks' is the way out."
)
BLOCKED_TEXT = "libvirt cannot run hooks; every VM start fails while %s exists" % HOOK
REFUSES_TEXT = (
    "The loaded SELinux policy does not let libvirt run hooks, so 'bluevm-host install-hooks' "
    "refuses (selinux-hook-denied)."
)
UNSEEN_TEXT = (
    "If %s exists, every VM start fails; run 'sudo bluevm-host check' to see whether it does."
    % HOOK
)
DENIED_TEXT = "Denied in the domain virtqemud_t: file:execute_no_trans"
WAY_OUT_TEXT = "If VM starts fail with a blueVM hook error, run 'sudo bluevm-host remove-hooks'."
REMOVE_ADVICE = "Run 'sudo bluevm-host remove-hooks'."


@pytest.mark.parametrize(
    ("policy", "installed", "missing", "unseen"),
    [
        # Each: status, note, lines, advice. ``unseen`` is what an ordinary
        # user gets, who cannot see whether the hook is there (R6-T-10).
        (_policy(), *[(OK, False, [ALLOWED_TEXT], None)] * 3),
        # Fedora 45 as it is: for ever, so it must not look like a problem
        (FEDORA, *[(INFO, True, [FEDORA_TEXT], None)] * 3),
        (
            DENIED,
            (ERROR, False, [BLOCKED_TEXT, DENIED_TEXT], REMOVE_ADVICE),
            (WARNING, False, [REFUSES_TEXT, DENIED_TEXT], None),
            (WARNING, False, [REFUSES_TEXT, UNSEEN_TEXT, DENIED_TEXT], None),
        ),
        (
            _policy(HOOK_DOMAIN),
            (INFO, False, [UNVERIFIED_TEXT, WAY_OUT_TEXT], None),
            (INFO, False, [UNVERIFIED_TEXT], None),
            (INFO, False, [UNVERIFIED_TEXT, WAY_OUT_TEXT], None),
        ),
        # Only a permissive domain denies something, but the hook would run in
        # one that nobody knows
        (
            _policy(HOOK_DOMAIN, denied={CALLER: ["file:getattr"]}, permissive=[CALLER]),
            (INFO, False, [UNVERIFIED_TEXT, WAY_OUT_TEXT], None),
            (INFO, False, [UNVERIFIED_TEXT], None),
            (INFO, False, [UNVERIFIED_TEXT, WAY_OUT_TEXT], None),
        ),
        (
            SILENT,
            (INFO, False, [SILENT_TEXT, WAY_OUT_TEXT], None),
            (INFO, False, [SILENT_TEXT], None),
            (INFO, False, [SILENT_TEXT, WAY_OUT_TEXT], None),
        ),
    ],
    ids=["allowed", "fedora", "denied", "transition", "transition-permissive", "silent"],
)
def test_bluevm_hooks_check_selinux(hosts, policy, installed, missing, unseen):
    for prepare, euid, expected in (
        (_installed, 0, installed),
        (None, 0, missing),
        (_installed, 1000, unseen),
        (None, 1000, unseen),
    ):
        env = hosts(prepare, euid=euid, **policy)
        result = _one(hooks.check_selinux_hooks(env, None), "selinux-hooks")
        found = (result.status, result.note, result.detail.splitlines(), result.advice)
        assert found == expected
        assert result.action is None


def test_bluevm_hooks_check_selinux_disabled(hosts):
    text = "SELinux is disabled, so it does not keep libvirt from running hooks."
    for prepare in (_installed, None):
        env = hosts(prepare, selinux="disabled", **SILENT)
        result = _one(hooks.check_selinux_hooks(env, None), "selinux-hooks")
        assert (result.status, result.note, result.detail) == (INFO, True, text)


def test_bluevm_hooks_check_selinux_permissive(hosts):
    # The whole computer is permissive: nothing fails now, but all at once
    # when that ends
    env = hosts(_installed, selinux="permissive", **DENIED)
    result = _one(hooks.check_selinux_hooks(env, None), "selinux-hooks")
    assert (result.status, result.advice) == (WARNING, REMOVE_ADVICE)
    assert result.detail.splitlines() == [
        "libvirt runs hooks only because SELinux is permissive now. When it is enforcing again, "
        "every VM start fails while %s exists" % HOOK,
        DENIED_TEXT,
    ]
    for euid in (0, 1000):
        env = hosts(selinux="permissive", euid=euid, **DENIED)
        result = _one(hooks.check_selinux_hooks(env, None), "selinux-hooks")
        assert (result.status, result.advice) == (WARNING, None)
        assert result.detail.splitlines() == [REFUSES_TEXT, DENIED_TEXT]


def _selinux_result(env):
    result = _one(hooks.check_selinux_hooks(env, None), "selinux-hooks")
    return result.status, result.detail.splitlines(), result.advice


@pytest.mark.parametrize("name", UNSAFE)
def test_bluevm_hooks_check_selinux_unsafe(hosts, name):
    # libvirt runs what it finds, also in directories that bluevm-host does
    # not trust, and root can always see that
    missing = name == "file"
    found = _selinux_result(hosts(UNSAFE[name], **DENIED))
    if missing:
        assert found == (WARNING, [REFUSES_TEXT, DENIED_TEXT], None)
    else:
        assert found == (ERROR, [BLOCKED_TEXT, DENIED_TEXT], REMOVE_ADVICE)
    found = _selinux_result(hosts(UNSAFE[name], **SILENT))
    assert found == (INFO, [SILENT_TEXT] + ([] if missing else [WAY_OUT_TEXT]), None)


@pytest.mark.parametrize("name", FOREIGN_FILES)
def test_bluevm_hooks_check_selinux_not_run(hosts, name):
    # A file that libvirt does not run makes no VM start fail
    found = _selinux_result(hosts(FOREIGN_FILES[name][0], **DENIED))
    assert (found[0] == WARNING) == (name in NOT_RUN)
    assert found[1] == [REFUSES_TEXT if name in NOT_RUN else BLOCKED_TEXT, DENIED_TEXT]


################
# domain-guard #
################

MARKER = "<metadata><bluevm:vm xmlns:bluevm='%s' version='1'/></metadata>" % BLUEVM_XMLNS
KEYBOARD_KEYS = "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe"
# A second NVMe drive and network card, which the host does not use
SPARE_NVME = "0000:06:00.0"
OTHER_NIC = "0000:08:00.0"

PASSES = "Passes the hook's guard"
TAKE_OUT = "Take the device out of the VM: 'sudo virsh edit win11'"


def _connect(name="testdriver/empty.xml"):
    """A test-driver connection of its own, unlike test:///default"""
    return libvirt.open("test://" + os.path.join(utils.DATADIR, name))


def _domain_xml(*devices, name="win11", metadata=MARKER, extra=""):
    return (
        "<domain type='test'><name>%s</name>%s<memory unit='GiB'>8</memory>%s<os><type>hvm</type>"
        "</os><devices>%s</devices></domain>" % (name, metadata, extra, "".join(devices))
    )


def _define(conn, *devices, name="win11", **kwargs):
    """Define the VM ``name``, in place of an earlier one of this name"""
    for dom in conn.listAllDomains():
        if dom.name() == name:
            dom.undefine()
    conn.defineXML(_domain_xml(*devices, name=name, **kwargs))


def _pci_address(bdf):
    names = ("domain", "bus", "slot", "function")
    values = zip(names, re.split("[:.]", bdf))
    return "<address %s/>" % " ".join("%s='0x%s'" % item for item in values)


def _pci(bdf, managed="no"):
    text = "<hostdev mode='subsystem' type='pci' managed='%s'><source>%s</source></hostdev>"
    return text % (managed, _pci_address(bdf))


def _interface(bdf, managed="no"):
    text = "<interface type='hostdev' managed='%s'><source>%s</source></interface>"
    return text % (managed, _pci_address(bdf).replace("<address", "<address type='pci'"))


def _usb(vendor, product):
    return (
        "<hostdev mode='subsystem' type='usb'><source><vendor id='0x%04x'/><product id='0x%04x'/>"
        "</source></hostdev>" % (vendor, product)
    )


def _disk(kind, source, target="vda"):
    text = "<disk type='%s' device='disk'><source %s</source><target dev='%s' bus='virtio'/></disk>"
    return text % (kind, source, target)


def _nvme(bdf, managed="no"):
    source = "type='pci' managed='%s' namespace='1'>%s" % (managed, _pci_address(bdf))
    return _disk("nvme", source, "vdn")


def _volume(pool, volume, target="vda"):
    return _disk("volume", "pool='%s' volume='%s'>" % (pool, volume), target)


def _on_vfio(build):
    """The graphics card as setup-vfio leaves it after a restart"""
    for bdf in (RTX, RTX_AUDIO):
        build.bind(bdf, "vfio-pci", "vfio_pci")


def _on_host(build):
    """The graphics card with the drivers of the host"""
    build.bind(RTX, "nouveau", "nouveau")
    build.mkdir(build.devpaths[RTX] + "/drm/card1")
    build.bind(RTX_AUDIO, "snd_hda_intel", "snd_hda_intel")


def _spare_nvme(driver="nvme"):
    def prepare(build):
        build.pci(SPARE_NVME, 0xFFFE, 0x0006, 0x010802, driver=driver, group=21)

    return prepare


def _guard_result(env, conn, name="win11"):
    """(status, lines, advice lines) of the only result, which must be about the VM ``name``"""
    result = _one(hooks.check_domain_guard(env, conn), "domain-guard:" + name)
    assert (result.action, result.note) == (None, False)
    assert result.title == "Devices of the VM " + name
    # That is what the user runs already (gui-16)
    assert "bluevm-host check" not in result.detail + (result.advice or "")
    return result.status, result.detail.splitlines(), (result.advice or "").splitlines()


def _check_guard(hosts, prepare, *devices, **kwargs):
    """_guard_result() for a VM with ``devices`` on a reference host"""
    conn = _connect()
    _define(conn, *devices, **kwargs)
    return _guard_result(hosts.reference(prepare, fresh=False), conn)


def test_bluevm_hooks_check_guard_ok(hosts):
    # The profile of blueVM on a host that is set up: both functions of the
    # card, an image, a mouse, a second network card
    status, lines, advice = _check_guard(
        hosts,
        _on_vfio,
        _pci(RTX),
        _pci(RTX_AUDIO),
        _disk("file", "file='/var/lib/libvirt/images/win11.qcow2'>"),
        _usb(0xFFFE, 0x1002),
        _interface(NIC, "yes"),
    )
    assert (status, lines, advice) == (OK, [PASSES], [])


def test_bluevm_hooks_check_guard_tpm(hosts):
    # A TPM of the host is no reason to refuse; nothing else is said of it
    device = "<backend type='passthrough'><device path='/dev/tpm0'/></backend>"
    found = _check_guard(hosts, None, "<tpm model='tpm-crb'>%s</tpm>" % device)
    assert found == (OK, [PASSES], [])


def _bluetooth_keyboard(build):
    """A USB Bluetooth adapter with a keyboard, on a controller of its own"""
    build.pci("0000:07:00.0", 0xFFFE, 0x0007, 0x0C0330, driver="xhci_hcd", group=22)
    device = build.usb_device("0000:07:00.0", "5", 0xFFFE, 0x3001, [(0xE0, 1, 1, "")])
    adapter = build.bluetooth_adapter("hci0", device + "/1-5:1.0")
    build.input_device(adapter + "/hci0:256/0005:05AC:0255.0005", KEYBOARD_KEYS, bustype=0x0005)


@pytest.mark.parametrize(
    ("prepare", "device", "words"),
    [
        (None, _pci(NVME, "yes"), ["PCI device " + NVME, "/boot/efi"]),
        (None, _nvme(NVME), ["PCI device " + NVME, "/boot/efi"]),
        (None, _disk("block", "dev='/dev/nvme0n1p4'>"), ["/dev/nvme0n1p4", "/boot/efi"]),
        (None, _disk("vhostuser", "type='unix' path='/run/vhost.sock'>"), ["vhostuser"]),
        (None, _usb(0xFFFE, 0x1001), ["USB device fffe:1001", "keyboard"]),
        (None, _pci(USB, "yes"), ["PCI device " + USB, "keyboard"]),
        (_bluetooth_keyboard, _usb(0xFFFE, 0x3001), ["USB device fffe:3001", "Bluetooth"]),
    ],
    ids=["controller", "nvme", "windows", "vhostuser", "keyboard", "usb", "bluetooth"],
)
def test_bluevm_hooks_check_guard_refused(hosts, prepare, device, words):
    # What the hook would refuse is an error here, long before a start; only
    # that is said of the device
    status, lines, advice = _check_guard(hosts, prepare, device)
    assert (status, len(lines), advice) == (ERROR, 1, [TAKE_OUT])
    for word in words:
        assert word in lines[0]


REFUSES = "libvirt refuses to start win11 until %s is on vfio-pci (driver: %s)"
SLOT_ADVICE = (
    "Follow the advice of 'Passthrough GPU binding' above and restart. Do not detach the card by "
    "hand ('virsh nodedev-detach') while the host runs; that is the runtime detach blueVM avoids."
)
TAKE_CARD_OUT = (
    "Take this card out of the VM: 'sudo virsh edit win11'. Do not detach it by hand ('virsh "
    "nodedev-detach') while the host runs; that is the runtime detach blueVM avoids."
)
MAKER_ADVICE = "blueVM binds only NVIDIA cards to vfio-pci at boot. " + TAKE_CARD_OUT
PORT_ADVICE = (
    "This card has a USB controller of its own, which some cards use for a USB-C port. The host "
    "takes the controller at every boot, so a restart does not help, and blueVM cannot give such a "
    "card to a VM yet. " + TAKE_CARD_OUT
)
OTHER_ADVICE = (
    "Set managed='yes' on this device, so that libvirt binds it to vfio-pci when the VM starts, or "
    "take it out of the VM: 'sudo virsh edit win11'"
)


def test_bluevm_hooks_check_guard_unbound(hosts):
    # R4-S-06: the hook lets these pass, but libvirt does not start a VM with
    # managed='no' for them
    def audio_on_host(build):
        build.bind(RTX, "vfio-pci")
        build.bind(RTX_AUDIO, "snd_hda_intel")

    def no_driver(build):
        for bdf in (RTX, RTX_AUDIO):
            build.rebind(bdf, None)

    found = _check_guard(hosts, audio_on_host, _pci(RTX), _pci(RTX_AUDIO))
    assert found == (ERROR, [REFUSES % (RTX_AUDIO, "snd_hda_intel")], [SLOT_ADVICE])
    # No driver at all, as fallback of an early binding that failed. The
    # advice is there once.
    found = _check_guard(hosts, no_driver, _pci(RTX), _pci(RTX_AUDIO))
    assert found == (
        ERROR,
        [REFUSES % (RTX, "none"), REFUSES % (RTX_AUDIO, "none")],
        [SLOT_ADVICE],
    )


@pytest.mark.parametrize("driver", ["r8169", "pci-stub", None])
def test_bluevm_hooks_check_guard_unbound_others(hosts, driver):
    # Anything else than a graphics card. With managed='yes' libvirt takes it
    # from any driver, but the wizard starts no VM that takes a device from a
    # host driver, so the advice is that only where the wizard agrees.
    def prepare(build):
        build.pci(OTHER_NIC, 0xFFFE, 0x0008, 0x020000, driver=driver, group=21)

    advice = TAKE_OUT if driver == "r8169" else OTHER_ADVICE
    for device in (_pci(OTHER_NIC), _interface(OTHER_NIC)):
        found = _check_guard(hosts, prepare, device)
        assert found == (ERROR, [REFUSES % (OTHER_NIC, driver or "none")], [advice])
        assert _check_guard(hosts, prepare, device.replace("'no'", "'yes'")) == (OK, [PASSES], [])
    address = PCIAddress.from_string(OTHER_NIC)
    classify = getattr(provisioning, "_classify_function")
    item = classify(address, True, 0x020000, driver or "", set(), ())
    assert (item.status == OK) == (advice == OTHER_ADVICE)


def test_bluevm_hooks_check_guard_cpu_slot(hosts):
    # The USB controllers of a CPU with graphics can be functions in the slot
    # of the host's display. They are no part of a graphics card of the VM:
    # nothing binds them to vfio-pci at boot [F: 9.11], only libvirt can.
    controller = IGPU.replace(".0", ".3")

    def prepare(build):
        _on_vfio(build)
        build.pci(controller, 0x1022, 0x15B6, 0x0C0330, driver="xhci_hcd", group=28)

    card = (_pci(RTX), _pci(RTX_AUDIO))
    assert _check_guard(hosts, prepare, *card, _pci(controller, "yes")) == (OK, [PASSES], [])
    found = _check_guard(hosts, prepare, *card, _pci(controller))
    assert found == (ERROR, [REFUSES % (controller, "xhci_hcd")], [TAKE_OUT])
    # Nor is the sound of a card whose display function the VM does not take
    found = _check_guard(hosts, _on_host, _pci(RTX_AUDIO))
    assert found == (ERROR, [REFUSES % (RTX_AUDIO, "snd_hda_intel")], [TAKE_OUT])


# The functions of a second graphics card: display, audio, and the USB
# controller of a USB-C port
CARD = tuple("0000:0c:00.%d" % number for number in range(3))
# A real card with that port has a serial bus controller too
SERIAL_BUS = "0000:0c:00.3"


def _card(vendor, *drivers):
    """
    For Hosts: the first functions of CARD and SERIAL_BUS, with ``drivers``.
    ``vendor`` is None when sysfs does not tell it.
    """

    def prepare(build):
        classes = (0x030000, 0x040300, 0x0C0330, 0x0C8000)
        for number, driver in enumerate(drivers):
            ids = (vendor or 0, 0x0010 + number, classes[number])
            path = build.pci([*CARD, SERIAL_BUS][number], *ids, driver=driver, group=21)
            if vendor is None:
                build.remove(path + "/vendor")

    return prepare


@pytest.mark.parametrize(
    "drivers",
    [
        ("vfio-pci", "vfio-pci"),
        ("vfio-pci", "snd_hda_intel"),
        ("pci-stub", "pci-stub"),
        (None, None),
    ],
    ids=["ready", "audio", "stub", "none"],
)
def test_bluevm_hooks_check_guard_other_maker(hosts, drivers):
    # Only NVIDIA cards have a gpu-binding result, and setup-vfio binds no
    # other. With managed='yes' libvirt could take such a card from the
    # desktop as well, so that is no way out either.
    prepare = _card(0x1002, *drivers)
    # The whole card, then a VM that takes the display function only
    for card in (CARD[:2], CARD[:1]):
        lines = [
            REFUSES % (bdf, driver or "none")
            for bdf, driver in zip(card, drivers)
            if driver != "vfio-pci"
        ]
        left = []
        if card == CARD[:1] and drivers[1] == "snd_hda_intel":
            left = [AUDIO_LEFT % (CARD[1], drivers[1])]
        found = _check_guard(hosts, prepare, *[_pci(bdf) for bdf in card])
        status = ERROR if lines else WARNING if left else OK
        advice = [MAKER_ADVICE] if lines or left else []
        assert found == (status, lines + left or [PASSES], advice)
        # S7R-01: nobody is told to set managed='no' when that ends in the
        # error above, or in the same warning
        found = _check_guard(hosts, prepare, *[_pci(bdf, "yes") for bdf in card])
        assert found == (WARNING, left + [_managed_text(*card)], advice or [MANAGED_ADVICE])


def test_bluevm_hooks_check_guard_vfio_variant(hosts):
    # A driver of the VFIO family for one kind of device counts like vfio-pci
    def prepare(build):
        build.bind(NIC, "mlx5_vfio_pci")
        build.mkdir(build.devpaths[NIC] + "/vfio-dev/vfio0")

    assert _check_guard(hosts, prepare, _pci(NIC)) == (OK, [PASSES], [])


def test_bluevm_hooks_check_guard_missing(hosts):
    # The addresses can change when a card is added, also those of the disks
    text = "libvirt cannot start win11: the PCI device 0000:09:00.0 is not there"
    for device in (_pci("0000:09:00.0", "yes"), _nvme("0000:09:00.0")):
        assert _check_guard(hosts, None, device) == (ERROR, [text], [])


CARD_IN_USE = (
    "The graphics card is in use by the host: PCI device %s is driven by the host driver %s (%s)."
)
LEFT = (
    "win11 leaves the %s %s of its graphics card with the host (driver: %s), but a VM can use the "
    "IOMMU group of the card only when the host uses nothing in it"
)
LEFT_OUT = LEFT.replace("%s", "USB controller", 1)
AUDIO_LEFT = LEFT.replace("%s", "audio function", 1)


def test_bluevm_hooks_check_guard_in_use(hosts):
    # The card is still with nouveau: the hook refuses it, and the audio
    # function is the matter of libvirt. Both need the same.
    found = _check_guard(hosts, _on_host, _pci(RTX), _pci(RTX_AUDIO))
    lines = [CARD_IN_USE % (RTX, "nouveau", "card1"), REFUSES % (RTX_AUDIO, "snd_hda_intel")]
    assert found == (ERROR, lines, [SLOT_ADVICE])


@pytest.mark.parametrize(
    ("vendor", "driver", "advice"),
    [
        (0x10DE, "nouveau", PORT_ADVICE),
        (0x1002, "amdgpu", MAKER_ADVICE),
        (None, "nouveau", MAKER_ADVICE),
    ],
    ids=["nvidia", "other", "unknown"],
)
def test_bluevm_hooks_check_guard_in_use_for_good(hosts, vendor, driver, advice):
    # setup-vfio refuses the card because of its USB-C port or its maker, so
    # nobody is told to wait for a restart
    prepare = _card(vendor, driver, "snd_hda_intel", "xhci_hcd")
    lines = [
        CARD_IN_USE % (CARD[0], driver, "no DRM nodes"),
        AUDIO_LEFT % (CARD[1], "snd_hda_intel"),
        LEFT_OUT % (CARD[2], "xhci_hcd"),
    ]
    found = _check_guard(hosts, prepare, _pci(CARD[0]))
    assert found == (ERROR, lines, [advice])
    found = _check_guard(hosts, prepare, _pci(CARD[0], "yes"))
    assert found == (ERROR, lines + [_managed_text(CARD[0])], [advice])


BOOT_DISPLAY = "PCI device %s is the boot display of the host and must stay with the host."
FIRMWARE_ADVICE = "Make the integrated graphics the primary display in the firmware settings."


def _boot_display(bdf, prepare):
    """For Hosts: ``prepare``, and the firmware shows its picture on the card ``bdf``"""

    def prepared(build):
        prepare(build)
        for card in (IGPU, bdf):
            build.write(build.devpaths[card] + "/boot_vga", "1\n" if card == bdf else "0\n")

    return prepared


def test_bluevm_hooks_check_guard_boot_display(hosts):
    # The firmware can take the card of the VM, for example after a CMOS
    # reset. Its settings are the way out then, as check 5 says.
    card = (_pci(RTX), _pci(RTX_AUDIO))
    prepare = _boot_display(RTX, _on_vfio)
    found = _check_guard(hosts, prepare, *card)
    assert found == (ERROR, [BOOT_DISPLAY % RTX], [FIRMWARE_ADVICE])
    results = vfio.check_gpu_binding(hosts.reference(prepare, fresh=False), None)
    [advice] = [result.advice for result in results if "primary display" in result.title]
    assert advice.startswith(FIRMWARE_ADVICE)
    # What else is wrong with the card gets its own advice
    found = _check_guard(hosts, _boot_display(RTX, _on_host), *card)
    lines = [BOOT_DISPLAY % RTX, REFUSES % (RTX_AUDIO, "snd_hda_intel")]
    assert found == (ERROR, lines, [FIRMWARE_ADVICE, SLOT_ADVICE])
    # No setting helps a card that blueVM cannot give to a VM: one with a
    # USB-C port (S7R-02), the graphics of the host, one of an unknown maker
    left = [AUDIO_LEFT % (CARD[1], "snd_hda_intel"), LEFT_OUT % (CARD[2], "xhci_hcd")]
    for bdf, prepare, more, advice in (
        (CARD[0], _card(0x10DE, "nouveau", "snd_hda_intel", "xhci_hcd"), left, PORT_ADVICE),
        (IGPU, _on_vfio, [], TAKE_OUT),
        (CARD[0], _card(None, "nouveau"), [], TAKE_OUT),
    ):
        found = _check_guard(hosts, _boot_display(bdf, prepare), _pci(bdf))
        assert found == (ERROR, [BOOT_DISPLAY % bdf] + more, [advice])


def test_bluevm_hooks_check_guard_share(hosts):
    # A share needs another way out than a disk
    share = "<filesystem type='mount'><source dir='/boot'/><target dir='boot'/>%s</filesystem>"
    found = _check_guard(hosts, None, share % "")
    assert found == (
        ERROR,
        ["The writable share /boot lets the VM change what the host boots from."],
        ["Share it read-only, or take the share out of the VM: 'sudo virsh edit win11'"],
    )
    assert _check_guard(hosts, None, share % "<readonly/>") == (OK, [PASSES], [])


@pytest.mark.parametrize("managed", ["yes", "no"])
@pytest.mark.parametrize("driver", ["nvme", "vfio-pci", None])
def test_bluevm_hooks_check_guard_nvme(hosts, managed, driver):
    # S6-R2-2: libvirt 12.6.0 takes the controller of such a disk whatever
    # "managed" says, so nothing is refused; the user should know
    found = _check_guard(hosts, _spare_nvme(driver), _nvme(SPARE_NVME, managed))
    text = (
        "win11 uses the NVMe controller %s as a disk: libvirt takes this controller from the host "
        "at every start, also with managed='no'"
    )
    assert found == (WARNING, [text % SPARE_NVME], [])
    # The advice for a graphics card fits no disk, not even one at its address
    assert _check_guard(hosts, _on_vfio, _nvme(RTX, managed)) == (WARNING, [text % RTX], [])


MANAGED_ADVICE = (
    "Set managed='no' on the VM's GPU hostdevs, as current blueVM profiles do ('sudo virsh edit "
    "win11')."
)


def _managed_text(*functions):
    return (
        "win11 passes %s with managed='yes', so when the VM starts while early binding is not "
        "active, for example after an escape or fallback boot or after remove-vfio and a restart, "
        "libvirt can take it from its host driver." % ", ".join(functions)
    )


def test_bluevm_hooks_check_guard_managed(hosts):
    # R4-S-03: a VM from before slice W0, or one edited by hand
    found = _check_guard(hosts, _on_vfio, _pci(RTX, "yes"), _pci(RTX_AUDIO, "yes"))
    assert found == (WARNING, [_managed_text(RTX, RTX_AUDIO)], [MANAGED_ADVICE])
    # Each function counts, also as an interface; other devices do not
    found = _check_guard(hosts, _on_vfio, _pci(RTX), _interface(RTX_AUDIO, "yes"), _pci(NIC, "yes"))
    assert found == (WARNING, [_managed_text(RTX_AUDIO)], [MANAGED_ADVICE])
    # The worst status counts, and nothing is left out
    status, lines, advice = _check_guard(hosts, _on_host, _pci(RTX, "yes"), _pci(RTX_AUDIO, "yes"))
    assert (status, len(lines), advice) == (ERROR, 2, [SLOT_ADVICE, MANAGED_ADVICE])
    assert lines[1] == _managed_text(RTX, RTX_AUDIO)


@pytest.mark.parametrize(
    ("vendor", "advice"), [(0x10DE, PORT_ADVICE), (0x1002, MAKER_ADVICE)], ids=["nvidia", "other"]
)
def test_bluevm_hooks_check_guard_usb_c(hosts, vendor, advice):
    # The driver of its USB controller is built into Fedora's kernel, so only
    # libvirt can bind it to vfio-pci, never a restart [F: 9.11]
    display, audio, port = CARD
    bound = _card(vendor, "vfio-pci", "vfio-pci", "xhci_hcd")
    refused = REFUSES % (port, "xhci_hcd")
    # The VM starts, so nobody is told to set managed='no' for the port
    found = _check_guard(hosts, bound, _pci(display), _pci(audio), _pci(port, "yes"))
    assert found == (OK, [PASSES], [])
    # S7R-02: the profile of blueVM, with which the VM never starts
    found = _check_guard(hosts, bound, _pci(display), _pci(audio), _pci(port))
    assert found == (ERROR, [refused], [advice])
    # Nor does the advice for managed='yes' lead there
    found = _check_guard(hosts, bound, *[_pci(bdf, "yes") for bdf in CARD])
    assert found == (WARNING, [_managed_text(display, audio)], [advice])
    found = _check_guard(hosts, bound, _pci(display, "yes"), _pci(audio, "yes"), _pci(port))
    assert found == (ERROR, [refused, _managed_text(display, audio)], [advice])
    # When somebody else binds the port as well, the card is like any other
    ready = _card(vendor, "vfio-pci", "vfio-pci", "vfio-pci")
    assert _check_guard(hosts, ready, *[_pci(bdf) for bdf in CARD]) == (OK, [PASSES], [])
    found = _check_guard(hosts, ready, *[_pci(bdf, "yes") for bdf in CARD])
    assert found == (WARNING, [_managed_text(display, audio)], [MANAGED_ADVICE])


@pytest.mark.parametrize("driver", ["xhci_hcd", "pci-stub", None])
def test_bluevm_hooks_check_guard_usb_c_whole_card(hosts, driver):
    # setup-vfio refuses the whole card, also when the VM leaves the port
    # out: no function gets the advice to run it and to restart
    display, audio, port = CARD
    prepare = _card(0x10DE, None, "snd_hda_intel", driver)
    lines = [REFUSES % (display, "none"), REFUSES % (audio, "snd_hda_intel")]
    left_out = [LEFT_OUT % (port, driver)] if driver == "xhci_hcd" else []
    found = _check_guard(hosts, prepare, _pci(display), _pci(audio))
    assert found == (ERROR, lines + left_out, [PORT_ADVICE])
    lines.append(REFUSES % (port, driver or "none"))
    found = _check_guard(hosts, prepare, *[_pci(bdf) for bdf in CARD])
    assert found == (ERROR, lines, [PORT_ADVICE])


@pytest.mark.parametrize(("number", "pci_class"), [(2, 0x0C0320), (7, 0x0C0310)])
def test_bluevm_hooks_check_guard_usb_c_any_controller(hosts, number, pci_class):
    # Every kind of USB controller counts, wherever it is in the slot
    display, audio, _port = CARD
    port = display.replace(".0", ".%d" % number)

    def prepare(build):
        _card(0x10DE, None, "vfio-pci")(build)
        build.pci(port, 0x10DE, 0x0012, pci_class, driver="ehci-pci", group=21)

    found = _check_guard(hosts, prepare, _pci(display), _pci(audio))
    lines = [REFUSES % (display, "none"), LEFT_OUT % (port, "ehci-pci")]
    assert found == (ERROR, lines, [PORT_ADVICE])


def test_bluevm_hooks_check_guard_usb_c_serial_bus(hosts):
    # The driver of the fourth function is a module, so setup-vfio takes it
    # like the display: a restart helps
    prepare = _card(0x10DE, "vfio-pci", "vfio-pci", "vfio-pci", "nvidia-gpu")
    found = _check_guard(hosts, prepare, *[_pci(bdf) for bdf in (*CARD, SERIAL_BUS)])
    assert found == (ERROR, [REFUSES % (SERIAL_BUS, "nvidia-gpu")], [SLOT_ADVICE])


@pytest.mark.parametrize("vendor", [0x10DE, 0x1002], ids=["nvidia", "other"])
def test_bluevm_hooks_check_guard_usb_c_left_out(hosts, vendor):
    # libvirt has nothing against a VM with the rest of a card that somebody
    # has bound, but the kernel does not give it the IOMMU group
    display, audio, port = CARD
    bound = _card(vendor, "vfio-pci", "vfio-pci", "xhci_hcd")
    left_out = LEFT_OUT % (port, "xhci_hcd")
    found = _check_guard(hosts, bound, _pci(display), _pci(audio))
    assert found == (WARNING, [left_out], [PORT_ADVICE])
    # Nobody is told to set managed='no', which ends in the same warning
    found = _check_guard(hosts, bound, _pci(display, "yes"), _pci(audio, "yes"))
    assert found == (WARNING, [left_out, _managed_text(display, audio)], [PORT_ADVICE])
    # U-2: the controller is the reason also when it is not all that is left
    prepare = _card(vendor, "vfio-pci", "snd_hda_intel", "xhci_hcd")
    lines = [AUDIO_LEFT % (audio, "snd_hda_intel"), left_out]
    assert _check_guard(hosts, prepare, _pci(display)) == (WARNING, lines, [PORT_ADVICE])
    # When the host does not use the controller, the VM can have the rest
    for driver in (None, "pci-stub", "vfio-pci"):
        prepare = _card(vendor, "vfio-pci", "vfio-pci", driver)
        assert _check_guard(hosts, prepare, _pci(display), _pci(audio)) == (OK, [PASSES], [])

    # Nor is one in an IOMMU group of its own in the way
    def apart(build):
        _card(vendor, "vfio-pci", "vfio-pci")(build)
        build.pci(port, vendor, 0x0012, 0x0C0330, driver="xhci_hcd", group=22)

    assert _check_guard(hosts, apart, _pci(display), _pci(audio)) == (OK, [PASSES], [])
    # setup-vfio refuses an NVIDIA card with it all the same
    found = _check_guard(hosts, apart, _pci(display, "yes"), _pci(audio, "yes"))
    advice = PORT_ADVICE if vendor == 0x10DE else MANAGED_ADVICE
    assert found == (WARNING, [_managed_text(display, audio)], [advice])


@pytest.mark.parametrize(
    ("pci_class", "kind"),
    [
        (0x040300, "audio function"),
        (0x030200, "display function"),
        (0x0C8000, "serial bus controller"),
        (0x0C0330, "USB controller"),
        (0x118000, "function"),
        (None, "function"),
    ],
)
def test_bluevm_hooks_check_guard_left_out(hosts, pci_class, kind):
    # S7N-09: the rule of the kernel is the same for every function of the
    # card that the VM leaves with the host. This card has two of them.
    display = CARD[0]
    others = [display.replace(".0", ".1"), display.replace(".0", ".5")]

    def check(vendor, driver, group=21, managed="no", vfio_dev=False):
        def prepare(build):
            _card(vendor, "vfio-pci")(build)
            for bdf in others:
                path = build.pci(bdf, vendor, 0x0011, pci_class or 0, driver=driver, group=group)
                if pci_class is None:
                    build.remove(path + "/class")
                if vfio_dev:
                    build.mkdir(path + "/vfio-dev")

        return _check_guard(hosts, prepare, _pci(display, managed))

    lines = [LEFT % (kind, bdf, "some_driver") for bdf in others]
    usb = kind == "USB controller"
    # setup-vfio binds the whole card, unless it has a USB controller
    assert check(0x10DE, "some_driver") == (WARNING, lines, [PORT_ADVICE if usb else SLOT_ADVICE])
    maker = PORT_ADVICE if usb else MAKER_ADVICE
    assert check(0x1002, "some_driver") == (WARNING, lines, [maker])
    # Nobody is told to set managed='no', which ends in the same warning
    found = check(0x1002, "some_driver", managed="yes")
    assert found == (WARNING, lines + [_managed_text(display)], [maker])
    # The host does not use them, or they are in another group. The last one
    # is for another driver of the VFIO family.
    passes = (OK, [PASSES], [])
    for vendor in (0x10DE, 0x1002):
        for driver in (None, "pci-stub", "vfio-pci"):
            assert check(vendor, driver) == passes
        assert check(vendor, "some_driver", group=22) == passes
        assert check(vendor, "some_driver", vfio_dev=True) == passes


def test_bluevm_hooks_check_guard_reference_card(hosts):
    # The card of the reference computer has a display and an audio function,
    # no USB-C port: nothing that is said about it changes with such cards
    slot = RTX.partition(".")[0]
    env = hosts.reference(fresh=False)
    names = _names(env, "/sys/bus/pci/devices")
    assert [name for name in names if name.startswith(slot)] == [RTX, RTX_AUDIO]
    for drivers in itertools.product((None, "vfio-pci"), (None, "snd_hda_intel", "vfio-pci")):

        def prepare(build, drivers=drivers):
            for bdf, driver in zip((RTX, RTX_AUDIO), drivers):
                build.rebind(bdf, driver)

        lines = [
            REFUSES % (bdf, driver or "none")
            for bdf, driver in zip((RTX, RTX_AUDIO), drivers)
            if driver != "vfio-pci"
        ]
        found = _check_guard(hosts, prepare, _pci(RTX), _pci(RTX_AUDIO))
        assert found == ((ERROR, lines, [SLOT_ADVICE]) if lines else (OK, [PASSES], []))
        found = _check_guard(hosts, prepare, _pci(RTX, "yes"), _pci(RTX_AUDIO, "yes"))
        assert found == (WARNING, [_managed_text(RTX, RTX_AUDIO)], [MANAGED_ADVICE])
        # S7N-09: a VM that leaves the audio function out
        found = _check_guard(hosts, prepare, _pci(RTX))
        lines = [REFUSES % (RTX, "none")] if drivers[0] is None else []
        status = ERROR if lines else OK
        if drivers[1] == "snd_hda_intel":
            lines.append(AUDIO_LEFT % (RTX_AUDIO, "snd_hda_intel"))
            status = max(status, WARNING, key=[OK, WARNING, ERROR].index)
        assert found == (status, lines or [PASSES], [SLOT_ADVICE] if lines else [])


def test_bluevm_hooks_check_guard_slot_advice(hosts):
    # The advice names the other check by the title that the user sees
    title = vfio.check_gpu_binding(hosts.reference(fresh=False), None)[0].title
    assert title == "%s at %s" % (SLOT_ADVICE.split("'")[1], RTX)


def test_bluevm_hooks_check_guard_two_cards(hosts):
    # One line for each card
    def prepare(build):
        _on_vfio(build)
        build.pci(SPARE_NVME, 0x10DE, 0x2504, 0x030000, driver="vfio-pci", group=21)

    status, lines, _advice = _check_guard(
        hosts, prepare, _pci(SPARE_NVME, "yes"), _pci(RTX, "yes"), _pci(RTX_AUDIO, "yes")
    )
    assert (status, lines) == (WARNING, [_managed_text(SPARE_NVME), _managed_text(RTX, RTX_AUDIO)])


def test_bluevm_hooks_check_guard_unreadable(hosts):
    # A VM that the hook would refuse because of its own XML
    extra = (
        "<maxMemory slots='16' unit='GiB'>32</maxMemory><memoryBacking><hugepages/></memoryBacking>"
        "<cpu><numa><cell id='0' cpus='0' memory='8' unit='GiB'/></numa></cpu>"
    )
    status, lines, advice = _check_guard(hosts, None, extra=extra)
    assert (status, len(lines), advice) == (ERROR, 1, [])
    assert "which blueVM does not support" in lines[0]


def test_bluevm_hooks_check_guard_names(hosts):
    # Every VM of blueVM, by name, and no other; the name is shown safely
    conn = _connect()
    _define(conn, name="zz")
    _define(conn, name="a b\u202e")
    _define(conn, _pci(NVME), name="not-ours", metadata="")
    env = hosts.reference(fresh=False)
    results = hooks.check_domain_guard(env, conn)
    assert [result.check_id for result in results] == [
        "domain-guard:a b\u202e",
        "domain-guard:zz",
    ]
    # Without libvirt there is nothing to say; "check" tells that itself
    assert hooks.check_domain_guard(env, None) == []


def test_bluevm_hooks_check_guard_next_start(hosts):
    # What counts is the next start: the saved XML of a VM that runs now, and
    # no VM that is gone once it stops
    conn = _connect()
    _define(conn)
    [dom] = conn.listAllDomains()
    dom.create()
    conn.defineXML(dom.XMLDesc().replace("</devices>", _pci(NVME, "yes") + "</devices>"))
    assert "<hostdev" not in dom.XMLDesc()
    conn.createXML(_domain_xml(name="gone"))
    status, _lines, advice = _guard_result(hosts.reference(fresh=False), conn)
    assert (status, advice) == (ERROR, [TAKE_OUT])


@pytest.mark.parametrize("disk", [("file", "file='%s'>"), ("block", "dev='%s'>")])
def test_bluevm_hooks_check_guard_root_only(hosts, disk):
    # An image below a directory of root may be a link to a disk of the host,
    # so an ordinary user gets no OK for it, but no error either
    path = "/etc/libvirt/images/win11.img"

    def prepare(build):
        build.symlink(path, "/dev/nvme0n1p4")

    conn = _connect()
    _define(conn, _disk(disk[0], disk[1] % path))
    env = hosts.reference(prepare, fresh=False)
    status, lines, advice = _guard_result(env, conn)
    assert (status, len(lines), advice) == (ERROR, 1, [TAKE_OUT])
    assert "/boot/efi" in lines[0]
    env = hosts.reference(prepare, fresh=False, euid=1000)
    assert _guard_result(env, conn) == (INFO, ["Needs root to check: %s." % path], [])
    # The rest of the VM is still checked
    _define(conn, _disk(disk[0], disk[1] % path), _pci(NVME, "yes"))
    status, lines, advice = _guard_result(env, conn)
    assert (status, len(lines), advice) == (ERROR, 2, [TAKE_OUT])


def test_bluevm_hooks_check_guard_not_even_root(hosts, monkeypatch):
    # A network share can keep root out as well. Then the hook, which is root
    # too, does not find the image either.
    conn = _connect()
    _define(conn, _disk("file", "file='/mnt/share/win11.img'>"))
    env = hosts.reference(fresh=False)
    resolve = env.hostfs.resolve

    def denied(path, *args, **kwargs):
        if path.startswith("/mnt/"):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(env.hostfs, "resolve", denied)
    assert _guard_result(env, conn) == (OK, [PASSES], [])


def test_bluevm_hooks_check_guard_vm_gone(hosts):
    # Undefined between the list and the question; any other error is told
    class Gone(Libvirt):
        code = libvirt.VIR_ERR_NO_DOMAIN

        def listAllDomains(self, _flags=0):
            return [self]

        def XMLDesc(self, _flags):
            raise _error(self.code)

    env = hosts.reference(fresh=False)
    assert hooks.check_domain_guard(env, Gone()) == []
    Gone.code = libvirt.VIR_ERR_INTERNAL_ERROR
    with pytest.raises(libvirt.libvirtError):
        hooks.check_domain_guard(env, Gone())


# Volumes: only libvirt knows where they are

LOOK_UP = (
    "win11 uses the volume %s of pool %s, which check could not look up; the hook does not check "
    "volumes"
)


@pytest.fixture(name="volumes")
def _volumes_fixture():
    """A connection with a disk pool on the system disk and a directory pool"""
    return _connect("bluevm/hooks/volumes.xml")


def test_bluevm_hooks_check_guard_volumes(hosts, volumes):
    # R6-H-03: the Windows partition of the host as a volume, which the hook
    # itself never sees
    env = hosts.reference(fresh=False)
    _define(volumes, _volume("disk", "nvme0n1p4"))
    status, lines, advice = _guard_result(env, volumes)
    assert (status, len(lines), advice) == (ERROR, 1, [TAKE_OUT])
    assert "/dev/nvme0n1p4" in lines[0]
    assert "/boot/efi" in lines[0]
    _define(volumes, _volume("images", "win11.qcow2"))
    assert _guard_result(env, volumes) == (OK, [PASSES], [])


def test_bluevm_hooks_check_guard_volume_link(hosts, volumes):
    # A link in a directory pool that leads to the disk of the host, through
    # a directory of root: only root can tell
    link, target = "/var/lib/libvirt/images/link.raw", "/etc/libvirt/images/win11.img"

    def prepare(build):
        build.symlink(link, target)
        build.symlink(target, "/dev/nvme0n1p4")

    _define(volumes, _volume("images", "link.raw"))
    status, lines, _advice = _guard_result(hosts.reference(prepare, fresh=False), volumes)
    assert status == ERROR
    assert "link.raw" in lines[0]
    env = hosts.reference(prepare, fresh=False, euid=1000)
    assert _guard_result(env, volumes) == (INFO, ["Needs root to check: %s." % link], [])


def test_bluevm_hooks_check_guard_volume_unknown(hosts, volumes):
    env = hosts.reference(fresh=False)
    _define(volumes, _volume("images", "gone.raw"), _volume("nowhere", "x\u202e", "vdb"))
    assert _guard_result(env, volumes) == (
        WARNING,
        [LOOK_UP % ("gone.raw", "images"), LOOK_UP % ("x\\u202e", "nowhere")],
        [],
    )
    # One that is found is still checked
    _define(volumes, _volume("images", "gone.raw"), _volume("disk", "nvme0n1p4", "vdb"))
    status, lines, advice = _guard_result(env, volumes)
    assert (status, len(lines), advice) == (ERROR, 2, [TAKE_OUT])


class _Late(fakes.InlineDeadline):
    """env.call_with_deadline() whose question number ``late`` has no answer in time"""

    def __init__(self, late):
        super().__init__()
        self.late = late

    def __call__(self, fn, seconds=hostrun.LIBVIRT_DEADLINE_SECONDS):
        self.timeouts = int(len(self.calls) + 1 == self.late)
        return super().__call__(fn, seconds)


NOT_LOOKED_UP = "The volumes of %s were not looked up; the hook does not check volumes"
LIBVIRT_LATE = (
    "libvirt",
    ERROR,
    "libvirt did not answer within 60 s.",
    "libvirt is busy; a VM may be starting. Try again later.",
)


def test_bluevm_hooks_check_guard_late_volume(hosts, volumes):
    # R7-T-11: a volume that libvirt does not know is a warning, a libvirt
    # that gives no answer an error, told once. Nobody asks it again, and no
    # VM passes that was not checked completely.
    for name in ("a", "b"):
        _define(volumes, _volume("images", "win11.qcow2"), name=name)
    env = hosts.reference(fresh=False, call_with_deadline=_Late(2))
    *results, late = hooks.check_domain_guard(env, volumes)
    assert [(item.check_id, item.status, item.detail, item.note) for item in results] == [
        ("domain-guard:" + name, INFO, NOT_LOOKED_UP % name, False) for name in ("a", "b")
    ]
    assert (late.check_id, late.status, late.detail, late.advice) == LIBVIRT_LATE
    assert env.call_with_deadline.calls == [60, 60]
    # The guard itself needs no libvirt
    _define(volumes, _volume("images", "win11.qcow2"), _pci(NVME, "yes"), name="b")
    _define(volumes, name="c")
    env = hosts.reference(fresh=False, call_with_deadline=_Late(2))
    results = hooks.check_domain_guard(env, volumes)
    assert [item.status for item in results] == [INFO, ERROR, OK, ERROR]


def test_bluevm_hooks_check_guard_late_list(hosts):
    env = hosts.reference(fresh=False, call_with_deadline=_Late(1))
    conn = _connect()
    _define(conn)
    late = _one(hooks.check_domain_guard(env, conn), "libvirt")
    assert (late.check_id, late.status, late.detail, late.advice) == LIBVIRT_LATE


def check_connection(_env, conn):
    """A provider that comes after domain-guard and says whether it could ask libvirt"""
    return [CheckResult("connection", INFO, "Connection", "none" if conn is None else "open")]


def test_bluevm_hooks_check_guard_late_run(hosts, monkeypatch, volumes):
    # After a timeout no other check of this run asks libvirt (section 2):
    # it would wait another minute for the same error. The second question
    # is that for the volumes, after which the VM has a result too.
    providers = [("virtinst.bluevm.hooks", "check_domain_guard"), (__name__, "check_connection")]
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", providers)
    _define(volumes, _volume("images", "win11.qcow2"))
    late = [("libvirt", LIBVIRT_LATE[2]), ("connection", "none")]
    for number, wanted in enumerate(
        (
            [("domain-guard:win11", PASSES), ("connection", "open")],
            late,
            [("domain-guard:win11", NOT_LOOKED_UP % "win11"), *late],
        )
    ):
        env = hosts.reference(fresh=False, call_with_deadline=_Late(number))
        results = hostcli.run_providers(env, volumes)
        assert [(result.check_id, result.detail) for result in results] == wanted


def test_bluevm_hooks_check_command(hosts):
    # All four checks in the command itself, in the order of the design
    conn = _connect()
    _define(conn, _pci(RTX), _pci(RTX_AUDIO))
    ids = ["host-devices", "domain-guard:win11", "hook", "selinux-hooks"]
    for prepare, status, wanted in ((_on_host, ERROR, 5), (_on_vfio, OK, None)):
        env = hosts.reference(prepare, fresh=False, connect=lambda: conn)
        code, out, err = fakes.assert_read_only(env, ["check", "--json"])
        assert wanted in (None, code), out + err
        assert "bluevm-host check" not in out
        results = {result["id"]: result["status"] for result in json.loads(out)["results"]}
        assert [name for name in results if name in ids] == ids
        assert [results[name] for name in ids] == [INFO, status, OK, OK]
    assert "Devices of the VM" not in _run(env, "check", "--setup-only")


def test_bluevm_hooks_production_connection(hosts):
    # env.connect() gives a VirtinstConnection, which is no virConnect
    conn = VirtinstConnection("test://" + os.path.join(utils.DATADIR, "testdriver/empty.xml"))
    conn.open(None, None)
    _define(conn)
    [vm] = conn.listAllDomains()
    env = hosts.reference(connect=lambda: conn)
    _applied(env, *INSTALL)
    assert _reloads(env) == [UNIT]
    assert _guard_result(env, conn) == (OK, [PASSES], [])
    _add_ledgers(fakes.SysfsBuilder(env.root, env), _entry(vm.UUIDString()))
    assert _plan(env, "remove-hooks")["warnings"] == [_pages("win11")]
    conn.close()


def test_bluevm_hooks_check_fedora(hosts):
    # After setup-vfio and install-hooks on Fedora 45 as it is, nothing is
    # left to be done: a computer that is set up must not show warnings for
    # ever
    env = hosts.reference(lambda build: build.remove(HOOKS), fresh=False, **FEDORA)
    _applied(env, *INSTALL)
    code, out, _err = fakes.run_cli(env, ["check", "--setup-only"])
    assert (code, out.splitlines()[-1]) == (hostcli.EXIT_OK, "No problems found.")


#########
# Texts #
#########


def test_bluevm_hooks_texts():
    # What the user reads never offers a weaker host as the way out, and
    # detaching a card by hand comes up only as what not to do
    with open(hooks.__file__, encoding="utf-8") as f:
        calls = [node for node in ast.walk(ast.parse(f.read())) if isinstance(node, ast.Call)]
    texts = [call.args[0].value for call in calls if getattr(call.func, "id", None) == "_"]
    assert len(texts) > 80
    for word in ("setsebool", "setenforce", "semanage", "audit2allow", "amd_iommu", "Secure Boot"):
        assert not [text for text in texts if word in text]
    take_out = TAKE_CARD_OUT.replace("sudo virsh edit win11", "%(edit)s")
    assert sorted(text for text in texts if "detach" in text) == [SLOT_ADVICE, take_out]
    permissive = [text for text in texts if "permissive" in text]
    assert sorted(text.partition("because ")[2].partition(".")[0] for text in permissive) == [
        "SELinux is permissive now",
        "the policy makes the domain %(domain)s permissive",
    ]
