# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Fakes, helpers and the isolation fixture of the bluevm-host tests
(section 12 of docs/rancangan/FASE4-BLUEVM-HOST.md).

Slice S1 created this file. Afterwards it is coordinator-owned and
append-only: each later slice adds its own section at the end, and the
registries SIMULATORS, ENV_SEAMS, HOST_DEFAULTS and VIOLATION_CLASSES are
read at call time, so a section only appends entries.

The bluevm-host test modules import the isolation fixture with
``from tests.bluevm_fakes import bluevm_isolation  # noqa: F401``, so
tests/conftest.py stays unchanged. As of 21 Dec 2026 these are fakes,
hostcheck, hostcli, hostrun, registration and util; detect, gtkguard,
plan, profile, provisioning and ui do not import it yet.
"""

import builtins
import contextlib
import datetime
import errno
import fnmatch
import functools
import glob
import hashlib
import inspect
import io
import itertools
import json
import os
import re
import runpy
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import types
import xml.etree.ElementTree as ET

import pytest

import tests
from tests import utils
from tests.bluevm_propcheck import KNOWN_UNMAINTAINED
from virtinst.bluevm import hostcli, hostfs, hostrun, hostwrite, txn
from virtinst.bluevm import qemuhook
from virtinst.bluevm import hostclient
from virtinst.bluevm import lgshm
from virtinst.bluevm import lookingglass
from virtinst.bluevm.hostfs import HostFS

FIXED_NOW = datetime.datetime(2026, 12, 21, 10, 15, tzinfo=datetime.timezone.utc)
# run_cli()'s exit status for a run that a crash fault ended
CRASHED = "crashed"
# The machine id of the reference host (a placeholder)
MACHINE_ID = "b1e0b1e0b1e0b1e0b1e0b1e0b1e0b1e0"


######################
# Violations (12.1)  #
######################


class Violation:
    """A harness violation: its kind, a detail and the stack that made it"""

    __slots__ = ("kind", "detail", "stack")

    def __init__(self, kind, detail, stack):
        self.kind = kind
        self.detail = detail
        self.stack = stack

    def __repr__(self):
        return "<Violation %s: %s>" % (self.kind, self.detail)


# The violations of the running test; the isolation fixture empties it
_VIOLATIONS = []

# Classes whose every instance is a violation (S6 appends qemuhook.HookTripwire)
VIOLATION_CLASSES = [hostfs.RootOnlyRead, hostfs.HostAccessForbidden]

# The MonkeyPatch and the tmp_path of the running test's isolation fixture
_ACTIVE = {"patch": None, "tmp_path": None}


def _stack_text(depth=14):
    """
    The frames that called record_violation(), innermost last. Only the
    frame objects are read, no source file: the tripwire matrix records
    every file access while a violation is recorded.
    """
    frame = inspect.currentframe().f_back.f_back
    lines = []
    while frame is not None and len(lines) < depth:
        code = frame.f_code
        lines.append(
            '  File "%s", line %d, in %s' % (code.co_filename, frame.f_lineno, code.co_name)
        )
        frame = frame.f_back
    return "\n".join(reversed(lines))


def record_violation(kind, detail):
    """Append a violation to the running test's list, before anything raises"""
    _VIOLATIONS.append(Violation(kind, detail, _stack_text()))


def violations():
    """The violations recorded so far in the running test"""
    return list(_VIOLATIONS)


def check_violations(start=0):
    """
    Fail when the running test recorded a violation, from entry ``start``
    on (the fixture's teardown check)
    """
    found = _VIOLATIONS[start:]
    if found:
        text = "\n".join("%s: %s\n%s" % (item.kind, item.detail, item.stack) for item in found)
        raise AssertionError("bluevm_isolation: harness violations:\n" + text)


@contextlib.contextmanager
def expect_violations(kind):
    """
    A block that provokes violations of ``kind`` on purpose: at least one
    must be recorded inside it, and those are removed from the list. Other
    kinds stay.
    """
    start = len(_VIOLATIONS)
    try:
        yield
    finally:
        new = _VIOLATIONS[start:]
        _VIOLATIONS[start:] = [item for item in new if item.kind != kind]
    if not any(item.kind == kind for item in new):
        raise AssertionError("expected a %s violation, but none was recorded" % kind)


def _watch_class(patch, cls):
    """Record every new instance of ``cls`` as a violation of its class name"""
    original = cls.__init__

    def __init__(self, *args, **kwargs):
        record_violation(cls.__name__, " ".join(str(arg) for arg in args))
        original(self, *args, **kwargs)

    patch.setattr(cls, "__init__", __init__)


def watch_hook_namespace(namespace):
    """Watch the HookTripwire class of a hook copy loaded with runpy.run_path()"""
    patch = _ACTIVE["patch"]
    assert patch is not None, "watch_hook_namespace() needs the bluevm_isolation fixture"
    _watch_class(patch, namespace["HookTripwire"])
    return namespace


#########################
# The isolation fixture #
#########################

WATCHED_SIGNALS = (
    signal.SIGINT,
    signal.SIGTERM,
    signal.SIGHUP,
    signal.SIGQUIT,
    signal.SIGTSTP,
    signal.SIGTTIN,
    signal.SIGTTOU,
)
_REFUSED_OS_FUNCTIONS = (
    "system",
    "popen",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "posix_spawn",
    "posix_spawnp",
)


def _current_umask():
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def _starts_sys_executable(path):
    """True when the "#!" line of the file ``path`` runs sys.executable"""
    try:
        with open(path, "rb") as f:
            first = f.readline(4096).rstrip(b"\n")
    except OSError:
        return False
    shebang = b"#!" + os.fsencode(sys.executable)
    return first == shebang or first.startswith(shebang + b" ")


def _allowed_program(program, tmp_path):
    """
    sys.executable, or a rendered wrapper below the test's tmp_path: a
    regular file whose "#!" line runs sys.executable (section 12.1). A
    "#!/bin/sh" file, a missing path or a sibling of tmp_path is none.
    """
    if program == sys.executable:
        return True
    top = os.path.realpath(tmp_path)
    path = os.path.realpath(program)
    return path.startswith(top + os.sep) and os.path.isfile(path) and _starts_sys_executable(path)


def _refusing(name):
    def refused(*args, **_kwargs):
        record_violation("spawn", "os.%s%r" % (name, args))
        raise AssertionError("bluevm_isolation: os.%s is not allowed in tests" % name)

    # Lets a test check that it calls the refusing stand-in, never os.<name>
    refused.bluevm_refused = name
    return refused


def cache_home(tmp_path):
    """
    The XDG_CACHE_HOME that isolated(tmp_path) sets: a sibling of
    ``tmp_path`` (for a test's tmp_path, in pytest's base directory). So it
    is per test, outside every fake root, snapshot and spawn-guard tree
    below tmp_path, and exists only once code writes there. pytest's
    per-test directory names have no "-", so it is never another test's
    tmp_path.
    """
    return os.path.abspath(tmp_path) + "-xdg-cache"


@contextlib.contextmanager
def isolated(tmp_path):
    """
    The body of the isolation fixture, as a context manager that its
    self-tests can nest: only sys.executable children (and files below
    ``tmp_path``) may start, the cwd, the umask and the signal handlers must
    be unchanged at the end, and a harness violation recorded inside fails
    even when the code under test caught its exception.

    Inside, VIRTINST_TEST_SUITE is "1" (tests/__init__.py sets it, but
    tests/test_urls.py removes it for the rest of the session) and
    XDG_CACHE_HOME is cache_home(tmp_path), so a test that removes
    VIRTINST_TEST_SUITE on purpose still never writes the real ~/.cache.
    Both are restored at the end.
    """
    patch = pytest.MonkeyPatch()
    outer = dict(_ACTIVE)
    start = len(_VIOLATIONS)
    _ACTIVE.update(patch=patch, tmp_path=os.path.realpath(tmp_path))
    cwd = os.getcwd()
    umask = _current_umask()
    handlers = {signum: signal.getsignal(signum) for signum in WATCHED_SIGNALS}
    # Wrapped in place, so every reference to subprocess.Popen, also one
    # taken at import time, goes through the guard
    original = getattr(subprocess.Popen, "_execute_child")
    # The real signature, also through the guard of an outer isolated()
    signature = inspect.signature(original)

    @functools.wraps(original)
    def guarded(popen, args, executable, *rest, **kwargs):
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        programs = [os.fsdecode(argv[0])] if argv else [""]
        if executable is not None:
            programs.append(os.fsdecode(executable))
        # shell=True runs /bin/sh -c, whatever argv[0] is
        call = signature.bind(popen, args, executable, *rest, **kwargs)
        shell = call.arguments.get("shell", True)
        if shell or not all(_allowed_program(program, tmp_path) for program in programs):
            what = "%r%s" % (argv, " with shell=True" if shell else "")
            record_violation("spawn", what)
            raise AssertionError("bluevm_isolation: refusing to start %s" % what)
        return original(popen, args, executable, *rest, **kwargs)

    try:
        # Test-suite mode keeps cli.setupLogging() off disk; without it, the
        # per-user log goes below the test's own cache directory
        patch.setenv("VIRTINST_TEST_SUITE", "1")
        patch.setenv("XDG_CACHE_HOME", cache_home(tmp_path))
        patch.setattr(subprocess.Popen, "_execute_child", guarded)
        patch.setattr(subprocess, "_USE_POSIX_SPAWN", False)
        for name in _REFUSED_OS_FUNCTIONS:
            if hasattr(os, name):
                patch.setattr(os, name, _refusing(name))
        for cls in VIOLATION_CLASSES:
            _watch_class(patch, cls)
        yield
    finally:
        patch.undo()
        _ACTIVE.update(outer)
    problems = []
    if os.getcwd() != cwd:
        problems.append("the cwd changed to %s" % os.getcwd())
    if _current_umask() != umask:
        problems.append("the umask changed to %04o" % _current_umask())
    for signum, handler in handlers.items():
        if signal.getsignal(signum) != handler:
            problems.append("the handler of %s changed" % signal.Signals(signum).name)
    assert not problems, "bluevm_isolation: " + "; ".join(problems)
    check_violations(start)


@pytest.fixture(autouse=True)
def bluevm_isolation(tmp_path):
    """
    Every test of a module that imports this fixture runs inside
    isolated(), with VIRTINST_TEST_SUITE and a per-test XDG_CACHE_HOME set:
    a harness violation, a process that is not allowed, or a changed cwd,
    umask or signal handler fails the test
    """
    _VIOLATIONS.clear()
    with isolated(tmp_path):
        yield


##############
# Registries #
##############

# Tool basename -> factory f(env) -> handler(argv, input_bytes) -> CommandResult
SIMULATORS = {}
# Lazy HostEnv field -> factory f(env) -> object
ENV_SEAMS = {}
# (name, prepare): prepare(tmp_path) returns the call that uses one
# production default; the tripwire matrix requires HostAccessForbidden
HOST_DEFAULTS = []


#########
# Clock #
#########


class FakeClock:
    """
    env.clock(): starts at FIXED_NOW and adds 1 s per call; advance(s)
    adds s, hold(t) returns t until release(). After a release, the next
    value comes after the held time and after every earlier value.
    """

    def __init__(self, start=FIXED_NOW, held=None):
        self.next = start
        self.held = held

    def __call__(self):
        if self.held is not None:
            return self.held
        value = self.next
        self.next += datetime.timedelta(seconds=1)
        return value

    def advance(self, seconds):
        self.next += datetime.timedelta(seconds=seconds)

    def hold(self, when):
        self.held = when

    def release(self):
        """End a hold; the clock goes on after the held time and never goes back"""
        if self.held is not None:
            self.next = max(self.next, self.held + datetime.timedelta(seconds=1))
        self.held = None


class FakeBoottime:
    """env.boottime(): starts at 1000.0, settable"""

    START = 1000.0

    def __init__(self, value=START):
        self.value = value

    def __call__(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeMonotonic:
    """env.monotonic() and env.sleep(): sleep() advances the clock"""

    def __init__(self, value=500.0):
        self.value = value
        self.slept = []

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.value += seconds


class CounterHex:
    """env.rand_hex(n): "0001", "0002", ... with 2n hex digits"""

    def __init__(self, start=0):
        self.count = start

    def __call__(self, nbytes=2):
        self.count += 1
        return "%0*x" % (2 * nbytes, self.count)


##############
# Simulators #
##############


def command_result(argv, returncode=0, stdout="", stderr=""):
    return hostrun.CommandResult(argv, returncode, stdout, stderr, 0.0)


class FakeRunner(hostrun.Runner):
    """
    Runs simulators instead of processes. Only _execute() is overridden, so
    every rule of the Runner template applies. ``handlers`` replaces single
    SIMULATORS entries by tool basename.
    """

    def __init__(self, env, handlers=None):
        super().__init__(env)
        self.handlers = dict(handlers or {})
        self.calls = []

    def _execute(self, argv, input_bytes, timeout):
        name = os.path.basename(argv[0])
        if name not in self.handlers:
            if name not in SIMULATORS:
                record_violation("simulator", name)
                raise AssertionError("FakeRunner: no simulator for %s" % name)
            self.handlers[name] = SIMULATORS[name](self.env)
        self.calls.append(list(argv))
        return self.handlers[name](argv, input_bytes)


class _FakeState:
    """A simulator's state, kept as JSON below /.fake in the fake root"""

    def __init__(self, env, name, default):
        self.path = os.path.join(env.root, ".fake", name + ".json")
        self.default = default

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return json.loads(json.dumps(self.default))

    def save(self, data):
        directory = os.path.dirname(self.path)
        os.makedirs(directory, exist_ok=True)
        os.chmod(directory, 0o755)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True)
        os.chmod(self.path, 0o644)


class FakeSystemctl:
    """
    systemctl is-enabled, is-active, show -p and try-reload-or-restart.

    script() sets what the state file /.fake/systemctl.json holds:
    units: {name: {"enabled": <UnitFileState>, "active": <ActiveState>}} of
    all units that exist; an empty UnitFileState is that of a unit file with
    a mistake that systemd cannot read past. The default has a running
    virtqemud.service; on Fedora it is "inactive" as soon as it had no work
    for two minutes.
    failing_reloads: how many coming reloads of a running unit fail with
    exit 1; the unit stays active.
    reloads: the units that were reloaded, in this order.

    Every unit is taken for one that systemd can reload, like
    virtqemud.service: a reload of one that is not active, or that is only
    starting, is dropped, and the call exits 0. Any other unit would be
    restarted instead, and the call would wait for one that is starting.
    """

    DEFAULT_UNITS = {
        "virtqemud.socket": {"enabled": "enabled", "active": "active"},
        "virtqemud.service": {"enabled": "enabled", "active": "active"},
    }
    DEFAULT = {"units": DEFAULT_UNITS, "failing_reloads": 0, "reloads": []}
    # The states for which is-enabled and is-active exit 0
    GOOD = {
        "is-enabled": ("enabled", "static", "alias", "indirect"),
        "is-active": ("active", "reloading"),
    }

    def __init__(self, env):
        self.state = _FakeState(env, "systemctl", self.DEFAULT)

    def script(self, **modes):
        unknown = sorted(set(modes) - set(self.DEFAULT))
        assert not unknown, "FakeSystemctl.script(): unknown modes %s" % unknown
        self.state.save(dict(self.state.load(), **modes))

    @staticmethod
    def _properties(unit):
        """What show knows of a unit, or of one that does not exist (None), in systemd's order"""
        state = unit or {"enabled": "", "active": "inactive"}
        load = {"masked": "masked", "": "error"}.get(state["enabled"], "loaded")
        return [
            ("LoadState", load if unit else "not-found"),
            ("ActiveState", state["active"]),
            ("UnitFileState", state["enabled"]),
        ]

    def _reload(self, argv, name, data):
        unit = data["units"].get(name)
        if unit is None:
            message = "Failed to reload-or-try-restart %s: Unit %s not found.\n" % (name, name)
            return command_result(argv, 5, "", message)
        if not unit["enabled"]:
            message = (
                "Failed to reload-or-try-restart %s: Unit %s failed to load properly, please "
                "adjust/correct and reload service manager: Bad message\n"
                "See system logs and 'systemctl status %s' for details.\n" % (name, name, name)
            )
            return command_result(argv, 1, "", message)
        if unit["active"] not in self.GOOD["is-active"]:
            return command_result(argv)
        failing = data.get("failing_reloads", 0)
        if failing:
            data["failing_reloads"] = failing - 1
        else:
            data["reloads"].append(name)
        self.state.save(data)
        if not failing:
            return command_result(argv)
        message = (
            'Job for %s failed.\nSee "systemctl status %s" and "journalctl -xeu %s" for details.\n'
            % (name, name, name)
        )
        return command_result(argv, 1, "", message)

    def __call__(self, argv, input_bytes):
        data = self.state.load()
        args = argv[1:]
        if len(args) == 2 and args[0] in self.GOOD:
            unit = data["units"].get(args[1])
            if unit is None:
                value = "not-found" if args[0] == "is-enabled" else "inactive"
                return command_result(argv, 4, value + "\n")
            value = unit["enabled" if args[0] == "is-enabled" else "active"]
            if not value:
                message = "Failed to get unit file state for %s: Bad message\n" % args[1]
                return command_result(argv, 1, "", message)
            bad = 1 if args[0] == "is-enabled" else 3
            return command_result(argv, 0 if value in self.GOOD[args[0]] else bad, value + "\n")
        if len(args) >= 4 and args[:2] == ["show", "-p"]:
            wanted = args[2].split(",")
            blocks = [
                "".join(
                    "%s=%s\n" % item
                    for item in self._properties(data["units"].get(name))
                    if item[0] in wanted
                )
                for name in args[3:]
            ]
            return command_result(argv, 0, "\n".join(blocks))
        if len(args) == 2 and args[0] == "try-reload-or-restart":
            return self._reload(argv, args[1], data)
        return command_result(argv, 1, "", "Unknown fake systemctl call: %s\n" % args)


class FakeRpm:
    """
    rpm -q, rpm -qf and rpm --eval %{_rpmlock_path}. The state "packages"
    maps a name to its NEVRA, and "files" a path to the name of its owner,
    or to a list of names.
    """

    LOCK_PATH = "/usr/lib/sysimage/rpm/.rpm.lock"
    DEFAULT = {
        "packages": {
            "libvirt-daemon-kvm": "libvirt-daemon-kvm-12.0.0-1.fc45.x86_64",
            "edk2-ovmf": "edk2-ovmf-20251119-1.fc45.noarch",
            "swtpm-tools": "swtpm-tools-0.10.1-1.fc45.x86_64",
            "grubby": "grubby-8.40-80.fc45.x86_64",
            "dracut": "dracut-108-1.fc45.x86_64",
        },
        "files": {},
    }

    def __init__(self, env):
        self.env = env
        self.state = _FakeState(env, "rpm", self.DEFAULT)

    def _owned(self, argv, hostpath, line):
        """
        The answer to a query for the owners of ``hostpath``, with
        ``line(name)`` for each one. rpm looks in its database first, then
        for the file.
        """
        owners = self.state.load()["files"].get(hostpath) or []
        if owners:
            names = [owners] if isinstance(owners, str) else owners
            return command_result(argv, 0, "".join(line(name) for name in names))
        if os.path.lexists(os.path.join(self.env.root, hostpath.lstrip("/"))):
            return command_result(argv, 1, "file %s is not owned by any package\n" % hostpath)
        message = "error: file %s: No such file or directory\n" % hostpath
        return command_result(argv, 1, "", message)

    def __call__(self, argv, input_bytes):
        packages = self.state.load()["packages"]
        args = argv[1:]
        if args == ["--eval", "%{_rpmlock_path}"]:
            return command_result(argv, 0, self.LOCK_PATH + "\n")
        names = args[1:]
        if args[:1] == ["-q"] and names and not any(name.startswith("-") for name in names):
            lines = [packages.get(name, "package %s is not installed" % name) for name in names]
            missing = any(name not in packages for name in names)
            return command_result(argv, int(missing), "".join(line + "\n" for line in lines))
        if len(args) == 2 and args[0] == "-qf":
            return self._owned(argv, args[1], lambda name: packages.get(name, name) + "\n")
        return command_result(argv, 1, "", "Unknown fake rpm call: %s\n" % args)


SIMULATORS["systemctl"] = FakeSystemctl
SIMULATORS["rpm"] = FakeRpm


class FakeNSS:
    """
    env.nss: users {uid: (name, gid)}, groups {name: (gid, members)} and
    names {user name: (uid, gid)}. The user qemu and the group wheel have the
    ids of the test: so a file can belong to them without root.
    """

    def __init__(self, users=None, groups=None, names=None):
        self.users = dict(users or {1000: ("user", 1000)})
        wheel = (os.getgid(), [])
        self.groups = dict(groups or {"libvirt": (980, []), "kvm": (36, ["qemu"]), "wheel": wheel})
        self.names = dict({"qemu": (os.getuid(), os.getgid())} if names is None else names)

    def user_by_uid(self, uid):
        return self.users.get(uid)

    def user_by_name(self, name):
        return self.names.get(name)

    def group(self, name):
        entry = self.groups.get(name)
        return None if entry is None else (entry[0], sorted(entry[1]))


class FakeSignals:
    """
    env.signal_guard(): a context manager that records its use. A signal
    planned with raise_at(point, signum) sets env.cancel when the FaultPlan
    passes that point while the guard is active.
    """

    def __init__(self):
        self.planned = {}
        self.active = 0
        self.entered = 0
        self.env = None

    def __call__(self):
        return self

    def raise_at(self, point, signum):
        self.planned[point] = signum

    def fire(self, point, env):
        if self.active and point in self.planned:
            env.cancel = self.planned.pop(point)

    def __enter__(self):
        self.active += 1
        self.entered += 1
        return self

    def __exit__(self, *exc_info):
        self.active -= 1
        return False


class FakeInhibit:
    """env.inhibit(what, why): records each use"""

    def __init__(self):
        self.calls = []
        self.active = 0

    @contextlib.contextmanager
    def __call__(self, what, why):
        self.calls.append((what, why))
        self.active += 1
        try:
            yield self
        finally:
            self.active -= 1


class FakeRpmLock:
    """env.rpm_lock(): raises PackageManagerBusy when ``busy``"""

    def __init__(self, busy=False):
        self.busy = busy
        self.taken = 0
        self.held = False

    @contextlib.contextmanager
    def __call__(self):
        if self.busy:
            raise hostrun.PackageManagerBusy(FakeRpm.LOCK_PATH)
        self.taken += 1
        self.held = True
        try:
            yield self
        finally:
            self.held = False


class FakeDiskFree:
    """env.disk_free(hostpath): (free, total) bytes from a table, longest prefix wins"""

    GIB = 1 << 30
    DEFAULT = {"/": (200 * GIB, 400 * GIB), "/boot": (GIB // 2, GIB), "/boot/efi": (GIB // 2, GIB)}

    def __init__(self, table=None):
        self.table = dict(self.DEFAULT if table is None else table)

    def __call__(self, hostpath):
        best = max(
            (
                path
                for path in self.table
                if hostpath == path or hostpath.startswith(path.rstrip("/") + "/")
            ),
            key=len,
        )
        return self.table[best]


class FakeFilesystems:
    """
    env.filesystems: which file system a directory of the fake root is on
    comes from ``table``, {mount point: (device number, magic number)}. By
    default /boot is an ext4 of its own, as on the reference PC. ``calls``
    lists the calls that change something with their directories, ``frozen``
    the devices that are frozen now. ``errors``, {name: [errno or None]},
    is how the next calls end; the last one of a list stays.

    GRUB reads /boot without the journal, so after a power cut it looks for
    each file where it was at the last freeze: late() has those that were
    replaced or removed since.
    """

    BTRFS, EXT4, VFAT, XFS = 0x9123683E, 0xEF53, 0x4D44, 0x58465342
    DEFAULT = {"/": (1, BTRFS), "/boot": (2, EXT4), "/boot/efi": (3, VFAT)}

    def __init__(self, root, table=None):
        self.root = os.fspath(root)
        self.table = dict(self.DEFAULT if table is None else table)
        self.calls = []
        self.frozen = set()
        self.errors = {}
        self._final = {}

    def _read_by_grub(self):
        """{host path: (inode, change time)} of the images and the boot entries"""
        found = {}
        for directory, end in (("/boot", ".img"), ("/boot/loader/entries", ".conf")):
            local = self.root + directory
            for name in os.listdir(local) if os.path.isdir(local) else ():
                if name.endswith(end) and not name.startswith("."):
                    st = os.lstat(local + "/" + name)
                    found[directory + "/" + name] = (st.st_ino, st.st_ctime_ns)
        return found

    def all_final(self, late=()):
        """
        Everything is where GRUB looks for it, as after a start or after the
        freeze of another program, but not the files ``late``
        """
        self._final = {**self._read_by_grub(), **dict.fromkeys(late, ())}

    def late(self):
        now = self._read_by_grub()
        return sorted(path for path, found in self._final.items() if now.get(path) != found)

    def _hostpath(self, directory):
        path = os.path.relpath(os.readlink("/proc/self/fd/%d" % directory), self.root)
        assert not path.startswith(".."), path
        return os.path.normpath("/" + path)

    def _record(self, name, directory):
        """Note a call and return its device, or raise what the test wants"""
        self.calls.append((name, self._hostpath(directory)))
        errors = self.errors.get(name)
        number = errors[0] if errors else None
        if errors and len(errors) > 1:
            del errors[0]
        if number:
            raise OSError(number, os.strerror(number))
        return self.identify(directory)[0]

    @staticmethod
    def _need_signals_blocked(name):
        """Every signal that can be blocked must be: one in between can leave /boot frozen"""
        free = signal.valid_signals() - signal.pthread_sigmask(signal.SIG_BLOCK, ())
        free -= {signal.SIGKILL, signal.SIGSTOP}
        if free:
            record_violation("signals", "%s while %s can arrive" % (name, sorted(free)))

    def identify(self, directory):
        path = self._hostpath(directory)
        tops = [top for top in self.table if (path + "/").startswith(top.rstrip("/") + "/")]
        return self.table[max(tops, key=len)]

    def freeze(self, directory):
        self._need_signals_blocked("freeze")
        device = self._record("freeze", directory)
        if device in self.frozen:
            raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))
        self.frozen.add(device)
        self.all_final()

    def thaw(self, directory):
        self._need_signals_blocked("thaw")
        device = self._record("thaw", directory)
        if device not in self.frozen:
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
        self.frozen.remove(device)

    def sync(self, directory):
        self._record("sync", directory)


class FakeProcessSetup:
    """env.process_setup(): counts its calls"""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1


class InlineDeadline:
    """env.call_with_deadline(): calls fn inline; ``timeouts`` scripted LibvirtTimeouts first"""

    def __init__(self, timeouts=0):
        self.timeouts = timeouts
        self.calls = []

    def __call__(self, fn, seconds=hostrun.LIBVIRT_DEADLINE_SECONDS):
        self.calls.append(seconds)
        if self.timeouts:
            self.timeouts -= 1
            raise hostrun.LibvirtTimeout("libvirt did not answer within %s s." % seconds)
        return fn()


def allow_all_access(_scon, _tcon, _tclass, _perms):
    """The default env.selinux_access of make_env(): every permission allowed"""
    return hostrun.AccessDecision([], permissive=False)


def no_transition(scon, _tcon, _tclass):
    """The default env.selinux_create of make_env(): no domain transition"""
    return scon


def no_connection():
    """The default env.connect of make_env(): libvirt is not there"""
    raise ConnectionRefusedError("make_env(): this test injected no libvirt connection")


class MissingSeam:
    """A lazy HostEnv field without an ENV_SEAMS factory: any use is a violation"""

    def __init__(self, name):
        self._name = name

    def _fail(self):
        record_violation("seam", self._name)
        raise AssertionError("make_env(): no ENV_SEAMS factory for %s" % self._name)

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        self._fail()

    def __call__(self, *args, **kwargs):
        self._fail()


#########
# Faults #
#########


class SimulatedCrash(BaseException):
    """A crash fault: nothing may catch it"""


class FaultInjected(Exception):
    """An exception fault, handled like any step failure"""


class FaultPlan:
    """
    Faults at chosen points (section 12.2): at(point, nth, path, crash)
    fires at the nth occurrence of ``point`` whose target matches the
    fnmatch pattern ``path``. A crash copies the fake root to frozen/ and
    raises SimulatedCrash; any other fault raises FaultInjected. With
    ``record``, every point passed is recorded.
    """

    def __init__(self, record=False):
        self.record = record
        self.passed = []
        self.faults = []
        self.frozen = None
        self.signals = None
        self._counts = {}

    def at(self, point, nth=1, path=None, crash=False):
        if any(fault["crash"] == crash for fault in self.faults):
            raise ValueError("A FaultPlan holds one exception fault and one crash fault")
        self.faults.append({"point": point, "nth": nth, "path": path, "crash": crash, "seen": 0})
        return self

    def hit(self, point, path, env):
        key = (point, path)
        self._counts[key] = self._counts.get(key, 0) + 1
        if self.record:
            self.passed.append(
                {
                    "point": point,
                    "path": path,
                    "nth": self._counts[key],
                    "active_step": env.active_step,
                    "phase": env.phase,
                }
            )
        if isinstance(self.signals, FakeSignals):
            self.signals.fire(point, env)
        for fault in self.faults:
            if fault["point"] != point:
                continue
            if fault["path"] is not None and not fnmatch.fnmatchcase(path or "", fault["path"]):
                continue
            fault["seen"] += 1
            if fault["seen"] != fault["nth"]:
                continue
            if fault["crash"]:
                self.frozen = freeze(env)
                raise SimulatedCrash("%s %s" % (point, path))
            raise FaultInjected("%s %s" % (point, path))


class GrubPlan(FaultPlan):
    """
    A FaultPlan that looks after GRUB, from a start of the computer on:
    ``wrong`` lists the points at which a new file would come to /boot while
    one that GRUB reads is late (FakeFilesystems.late()). The new one can
    get its blocks, and after a power cut the computer would not start.
    ``late`` are the files that are late already.
    """

    PROGRAMS = ("/usr/bin/dracut --force ", "/usr/bin/grubby --update-kernel=")

    def __init__(self, env, late=()):
        super().__init__(record=True)
        self.wrong = []
        env.filesystems.all_final(late)

    def hit(self, point, path, env):
        ours = point == "create-temp" and path.startswith("/boot/")
        if ours or point == "runner:before" and path.startswith(self.PROGRAMS):
            self.wrong += [(point, path, late) for late in env.filesystems.late()]
        super().hit(point, path, env)


def freeze(env):
    """Copy env's fake root to frozen/ next to it, with the fake time it would hand out next"""
    frozen = os.path.join(os.path.dirname(env.root), "frozen")
    shutil.copytree(env.root, frozen, symlinks=True)
    clock = env.clock
    state = {
        "next": clock.next.isoformat(),
        "held": clock.held.isoformat() if clock.held is not None else None,
        "boottime": env.boottime(),
        "monotonic": env.monotonic(),
        "rand": env.rand_hex.count,
    }
    os.makedirs(os.path.join(frozen, ".fake"), exist_ok=True)
    os.chmod(os.path.join(frozen, ".fake"), 0o755)
    with open(os.path.join(frozen, ".fake", "time.json"), "w", encoding="utf-8") as f:
        json.dump(state, f)
    return frozen


def recover(frozen, **kwargs):
    """A fresh HostEnv over the frozen copy, its fake time continuing from the crash"""
    with open(os.path.join(frozen, ".fake", "time.json"), encoding="utf-8") as f:
        state = json.load(f)
    held = state["held"]
    kwargs.setdefault(
        "clock",
        FakeClock(
            datetime.datetime.fromisoformat(state["next"]),
            datetime.datetime.fromisoformat(held) if held else None,
        ),
    )
    kwargs.setdefault("boottime", FakeBoottime(state["boottime"]))
    monotonic = FakeMonotonic(state["monotonic"])
    kwargs.setdefault("monotonic", monotonic)
    kwargs.setdefault("sleep", monotonic.sleep)
    kwargs.setdefault("rand_hex", CounterHex(state["rand"]))
    return make_env(os.path.dirname(frozen), root=frozen, **kwargs)


############
# make_env #
############

CODE_DIR = "/usr/share/virt-manager"
# relative path -> bytes of every virtinst *.py file, read once per session
_CODE_FILES = {}


def code_files():
    """{"virtinst/...py": bytes} of the checkout, without KNOWN_UNMAINTAINED"""
    if not _CODE_FILES:
        source = os.path.join(utils.TOPDIR, "virtinst")
        for dirpath, dirnames, filenames in os.walk(source):
            dirnames[:] = sorted(name for name in dirnames if name != "__pycache__")
            rel = os.path.relpath(dirpath, utils.TOPDIR).replace(os.sep, "/")
            for name in sorted(filenames):
                relpath = rel + "/" + name
                if name.endswith(".py") and relpath not in KNOWN_UNMAINTAINED:
                    with open(os.path.join(dirpath, name), "rb") as f:
                        _CODE_FILES[relpath] = f.read()
    return dict(_CODE_FILES)


def _copy_code(root):
    """
    A fresh copy of the virtinst package at CODE_DIR in the fake root,
    written byte by byte with explicit modes (0755 directories, 0644
    files), never with copy2() or copytree(), so the 0777 modes of a DrvFs
    checkout never reach it (T-NF-12)
    """
    top = os.path.join(root, CODE_DIR.lstrip("/"))
    if os.path.isdir(top):
        return
    for relpath, data in sorted(code_files().items()):
        parts = [part for part in (CODE_DIR + "/" + os.path.dirname(relpath)).split("/") if part]
        local = root
        for part in parts:
            local = os.path.join(local, part)
            if not os.path.isdir(local):
                os.mkdir(local)
                os.chmod(local, 0o755)
        path = os.path.join(top, relpath)
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, 0o644)


def fake_root(root):
    """
    The text of the fake root ``root``, checked before anything creates or
    changes a file there. It must not lead to the real "/", which
    make_env() would chmod and fill with a copy of the code, and it must
    be absolute and canonical: os.path.realpath() gives it back, so no
    symlink, "..", "//" or cwd can take os.makedirs() and os.chmod()
    somewhere else. A directory above the tmp_path of the running test is
    refused too: it holds other tests' files and this test's cache_home().
    Raises HostAccessForbidden, which the isolation fixture records.
    """
    root = os.fspath(root)
    if not os.path.isabs(root) or HostFS.leads_to_host_root(root) or os.path.realpath(root) != root:
        raise hostrun.HostAccessForbidden(
            "fake root %r: not a canonical absolute directory of the test" % root
        )
    top = _ACTIVE["tmp_path"]
    if top is not None and top.startswith(root + os.sep):
        raise hostrun.HostAccessForbidden(
            "fake root %r: above the directory %r of the test" % (root, top)
        )
    return root


def fake_env_fields(root, euid=0):
    """Fake values for every HOST_TOUCHING_FIELDS field, over the fake ``root``"""
    deny = hostrun.ROOT_ONLY_PATHS if euid != 0 else None
    signals = FakeSignals()
    return {
        "root": root,
        "hostfs": HostFS(root, deny=deny, getxattr=FakeXattrs(types.SimpleNamespace(root=root))),
        "runner": None,
        "nss": FakeNSS(),
        "selinux_access": allow_all_access,
        "selinux_create": no_transition,
        "rpm_lock": FakeRpmLock(),
        "inhibit": FakeInhibit(),
        "signal_guard": signals,
        "process_setup": FakeProcessSetup(),
        "connect": no_connection,
        "disk_free": FakeDiskFree(),
        "filesystems": FakeFilesystems(root),
        "log_path": None,
        "environ": {},
        "code_dir": CODE_DIR,
        "packaged_hook_path": CODE_DIR + "/virtinst/bluevm/qemuhook.py",
    }


# The HostEnv fields created on first use (section 2.1)
LAZY_FIELDS = ("writer", "labeler", "pool_io", "ledger")


def make_env(tmp_path, runner=None, euid=0, tty_answers=None, environ=None, **seams):
    """
    A HostEnv over the fake root tmp_path/root (section 12.2). ``euid``
    other than 0 installs the denying HostFS. ``tty_answers`` makes stdin
    a terminal that gives these lines. ``seams`` replace single fields;
    ``runner`` is a Runner, a factory f(env), or None for a FakeRunner.
    """
    root = fake_root(seams.pop("root", os.path.join(tmp_path, "root")))
    os.makedirs(root, exist_ok=True)
    os.chmod(root, 0o755)
    _copy_code(root)
    fields = fake_env_fields(root, euid)
    monotonic = FakeMonotonic()
    fields.update(
        euid=euid,
        trusted_uid=os.getuid(),
        trusted_gid=os.getgid(),
        environ={} if environ is None else environ,
        clock=FakeClock(),
        boottime=FakeBoottime(),
        monotonic=monotonic,
        sleep=monotonic.sleep,
        rand_hex=CounterHex(),
        stdin=io.StringIO("".join(answer + "\n" for answer in tty_answers or ())),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        isatty=lambda: tty_answers is not None,
        call_with_deadline=InlineDeadline(),
        faults=FaultPlan(),
    )
    lazy = {name: seams.pop(name) for name in LAZY_FIELDS if name in seams}
    fields.update(seams)
    if fields["faults"] is not None:
        fields["faults"].signals = fields["signal_guard"]
    env = hostrun.HostEnv(**fields)
    for name in LAZY_FIELDS:
        if name in lazy:
            setattr(env, name, lazy[name])
        elif name in ENV_SEAMS:
            setattr(env, name, ENV_SEAMS[name](env))
        else:
            setattr(env, name, MissingSeam(name))
    if runner is None:
        env.runner = FakeRunner(env)
    elif isinstance(runner, hostrun.Runner):
        env.runner = runner
    else:
        env.runner = runner(env)
    return env


###########
# Helpers #
###########


def tree_snapshot(root, exclude=()):
    """Host path -> (type, mode, uid, gid, sha256 or link target) of every name below ``root``"""
    root = os.fspath(root)
    snapshot = {}

    def excluded(hostpath):
        return any(hostpath == item or hostpath.startswith(item + "/") for item in exclude)

    def entry(path):
        st = os.lstat(path)
        mode = stat.S_IMODE(st.st_mode)
        if stat.S_ISLNK(st.st_mode):
            return ("link", mode, st.st_uid, st.st_gid, os.readlink(path))
        if stat.S_ISDIR(st.st_mode):
            return ("dir", mode, st.st_uid, st.st_gid, None)
        if stat.S_ISREG(st.st_mode):
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            return ("file", mode, st.st_uid, st.st_gid, digest)
        return ("other", mode, st.st_uid, st.st_gid, stat.S_IFMT(st.st_mode))

    snapshot["/"] = entry(root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        base = "/" if rel == "." else "/" + rel.replace(os.sep, "/") + "/"
        keep = []
        for name in sorted(dirnames + filenames):
            hostpath = base + name
            if excluded(hostpath):
                continue
            snapshot[hostpath] = entry(os.path.join(dirpath, name))
            if name in dirnames:
                keep.append(name)
        dirnames[:] = keep
    return snapshot


HOST_TREE_EXCLUDE = ("/var/lib/bluevm", "/run/bluevm", "/.fake")


def host_tree(root):
    """tree_snapshot() of the host itself: no blueVM store, no fake state, a fixed btime"""
    snapshot = tree_snapshot(root, HOST_TREE_EXCLUDE)
    stat_path = os.path.join(os.fspath(root), "proc", "stat")
    if "/proc/stat" in snapshot and not os.path.islink(stat_path):
        with open(stat_path, encoding="utf-8") as f:
            lines = [
                "btime 0" if line.startswith("btime ") else line for line in f.read().splitlines()
            ]
        kind, mode, uid, gid, _digest = snapshot["/proc/stat"]
        digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        snapshot["/proc/stat"] = (kind, mode, uid, gid, digest)
    return snapshot


def run_cli(env, argv, expect_crash=False):
    """
    hostcli.main(argv, env) with fresh output streams, as (exit status,
    stdout, stderr); sys.stdout and sys.stderr point at the same streams,
    and the test suite's logging comes back afterwards. A KeyboardInterrupt
    or an unexpected crash fails the test.
    """
    env.stdout = io.StringIO()
    env.stderr = io.StringIO()
    saved = (sys.stdout, sys.stderr)
    sys.stdout, sys.stderr = env.stdout, env.stderr
    try:
        code = hostcli.main(list(argv), env=env)
    except SimulatedCrash:
        if not expect_crash:
            raise
        code = CRASHED
    except KeyboardInterrupt as e:
        raise AssertionError("KeyboardInterrupt escaped hostcli.main()") from e
    finally:
        sys.stdout, sys.stderr = saved
        tests.setup_logging()
    if expect_crash and code != CRASHED:
        raise AssertionError("run_cli(expect_crash=True): no crash happened")
    return code, env.stdout.getvalue(), env.stderr.getvalue()


def json_objects(text):
    """The JSON objects in ``text``, which must hold nothing else"""
    decoder = json.JSONDecoder()
    objects = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        obj, end = decoder.raw_decode(text, pos)
        objects.append(obj)
        pos = end
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return objects


def assert_read_only(env, argv):
    """Run ``argv`` and assert that it changed nothing: no file, no mutating command"""
    before = tree_snapshot(env.root)
    mutating = len([item for item in env.faults.passed if item["point"] == "runner:before"])
    record = env.faults.record
    env.faults.record = True
    try:
        code, out, err = run_cli(env, argv)
    finally:
        env.faults.record = record
    assert tree_snapshot(env.root) == before
    calls = [item for item in env.faults.passed if item["point"] == "runner:before"]
    assert len(calls) == mutating, calls
    for name in ("pool_io", "ledger"):
        # isinstance() first: any other attribute of a MissingSeam is a violation
        seam = getattr(env, name)
        if not isinstance(seam, MissingSeam) and getattr(seam, "writes", None):
            raise AssertionError("%s wrote %s" % (name, seam.writes))
    if "--json" in argv:
        assert len(json_objects(out)) == 1, out
    return code, out, err


#################
# SysfsBuilder  #
#################


# Functions f(builder) that reference_host(fresh=False) runs after the base
# host: the configured state each slice adds (S5 the vfio files, image
# manifests and the slot on vfio-pci, S7 the packaged hook in qemu.d)
CONFIGURED_STATE = []
# Functions f(builder, now) that simulate_reboot(now) runs before it writes
# the boot state (S5: the binding rules)
REBOOT_RULES = []
# Seconds that simulate_reboot() adds to the fake boottime of its env
REBOOT_BOOTTIME_STEP = 3600.0
# The content of SysfsBuilder.tool() files: an interpreter that does not
# exist, so a fake tool can never start (only FakeRunner "runs" it)
FAKE_TOOL_SCRIPT = "#!/nonexistent/bluevm-fake-tool\n# fake %s\nexit 1\n"
# A part of modules.dep of the kernel 7.2.11-300.fc45. iommufd_driver is
# built in, and mlx5-vfio-pci is another driver.
MODULES_DEP = """\
kernel/drivers/vfio/pci/vfio-pci-core.ko.xz: kernel/drivers/vfio/vfio.ko.xz \
kernel/drivers/iommu/iommufd/iommufd.ko.xz kernel/virt/lib/irqbypass.ko.xz
kernel/drivers/vfio/pci/mlx5/mlx5-vfio-pci.ko.xz: kernel/drivers/vfio/pci/vfio-pci-core.ko.xz \
kernel/drivers/net/ethernet/mellanox/mlx5/core/mlx5_core.ko.xz \
kernel/drivers/net/ethernet/mellanox/mlxfw/mlxfw.ko.xz kernel/net/psample/psample.ko.xz \
kernel/net/tls/tls.ko.xz kernel/drivers/vfio/vfio.ko.xz \
kernel/drivers/iommu/iommufd/iommufd.ko.xz kernel/virt/lib/irqbypass.ko.xz
kernel/drivers/vfio/pci/vfio-pci.ko.xz: kernel/drivers/vfio/pci/vfio-pci-core.ko.xz \
kernel/drivers/vfio/vfio.ko.xz kernel/drivers/iommu/iommufd/iommufd.ko.xz \
kernel/virt/lib/irqbypass.ko.xz
"""
# The tools that are symlinks on Fedora, with the program they lead to. That
# program looks at argv[0] and does something else under its own name.
TOOL_LINKS = {"restorecon": "setfiles", "modprobe": "kmod"}


def kernel_head(kver, start=0x300):
    """The start of an x86 kernel image; its setup header has the version text at ``start``"""
    head = bytearray(start)
    head[0x202:0x206] = b"HdrS"
    head[0x20E:0x210] = (start - 0x200).to_bytes(2, "little")
    text = " (mockbuild@example.com) (gcc (GCC) 16.1.1) #1 SMP PREEMPT_DYNAMIC\0"
    return bytes(head) + (kver + text).encode() + bytes(64)


class SysfsBuilder:
    """
    Builds a fake host tree. Every symlink target is relative; every file
    and directory gets an explicit chmod; kernels get distinct mtimes
    through os.utime. No age test ever sees a wall-clock mtime: every file
    whose age matters is stamped from explicit values or the fake clock.
    """

    # Kernels of the reference host, oldest first; the newest is the default
    KERNELS = ("6.17.4-300.fc45.x86_64", "6.17.7-300.fc45.x86_64", "6.18.1-300.fc45.x86_64")
    KERNEL_MTIME = 1765000000
    ROOT_UUID = "5f1d0b8e-0000-4000-8000-00000000b1e0"
    # The arguments of the boot entries, and /etc/default/grub, as the
    # installer of Fedora 45 leaves them
    BOOT_ARGS = "root=UUID=%s ro rootflags=subvol=root rhgb quiet" % ROOT_UUID
    GRUB_DEFAULTS = {
        "GRUB_TIMEOUT": "5",
        "GRUB_DISTRIBUTOR": "\"$(sed 's, release .*$,,g' /etc/system-release)\"",
        "GRUB_DEFAULT": "saved",
        "GRUB_DISABLE_SUBMENU": "true",
        "GRUB_TERMINAL_OUTPUT": '"console"',
        "GRUB_CMDLINE_LINUX": '"rhgb quiet"',
        "GRUB_DISABLE_RECOVERY": '"true"',
        "GRUB_ENABLE_BLSCFG": "true",
    }
    RTX = "0000:01:00.0"
    RTX_AUDIO = "0000:01:00.1"
    IGPU = "0000:0a:00.0"
    IGPU_AUDIO = "0000:0a:00.1"
    NVME = "0000:02:00.0"
    USB = "0000:03:00.0"
    NIC = "0000:04:00.0"

    def __init__(self, root, env=None):
        """``root``: the fake root; ``env``: its HostEnv, whose fake boottime a reboot moves on"""
        self.root = fake_root(root)
        self.env = env
        os.makedirs(self.root, exist_ok=True)
        os.chmod(self.root, 0o755)
        self.devpaths = {}
        self._kernel_count = 0
        self._input_count = 0
        self._usb_devnum = 1

    def local(self, hostpath):
        return os.path.join(self.root, hostpath.lstrip("/"))

    def _parents(self, hostpath):
        """Create the missing directories above ``hostpath`` with mode 0755"""
        missing = []
        parent = os.path.dirname(os.path.normpath(hostpath))
        while parent != "/" and not os.path.lexists(self.local(parent)):
            missing.append(parent)
            parent = os.path.dirname(parent)
        for directory in reversed(missing):
            os.mkdir(self.local(directory))
            os.chmod(self.local(directory), 0o755)

    def mkdir(self, hostpath, mode=0o755):
        self._parents(hostpath)
        local = self.local(hostpath)
        if not os.path.isdir(local):
            os.mkdir(local)
        os.chmod(local, mode)

    def write(self, hostpath, text, mode=0o644):
        """
        The file ``hostpath`` with ``text`` (str or bytes) and ``mode``. A
        file that is there already is written again, also a read-only one
        (/proc/cmdline is 0444): its owner gets the write bit back first,
        which a test that does not run as root needs.
        """
        self._parents(hostpath)
        local = self.local(hostpath)
        data = text.encode("utf-8") if isinstance(text, str) else text
        if os.path.isfile(local) and not os.path.islink(local):
            os.chmod(local, stat.S_IMODE(os.lstat(local).st_mode) | stat.S_IWUSR)
        with open(local, "wb") as f:
            f.write(data)
        os.chmod(local, mode)

    def symlink(self, hostpath, target):
        """A symlink at ``hostpath``; an absolute host path target is made relative"""
        self._parents(hostpath)
        if target.startswith("/"):
            target = os.path.relpath(target, os.path.dirname(hostpath))
        local = self.local(hostpath)
        if os.path.lexists(local):
            os.unlink(local)
        os.symlink(target, local)

    def remove(self, hostpath):
        local = self.local(hostpath)
        if os.path.isdir(local) and not os.path.islink(local):
            shutil.rmtree(local)
        elif os.path.lexists(local):
            os.unlink(local)

    # CPU, firmware tables, IOMMU

    def cpu(self, vendor="AuthenticAMD", flags=("svm",)):
        """/proc/cpuinfo with 12 threads, /dev/kvm and the kvm module's nested=1"""
        amd = vendor in ("AuthenticAMD", "HygonGenuine")
        model = "AMD Ryzen 5 5500GT with Radeon Graphics" if amd else "Intel(R) Core(TM) CPU"
        blocks = [
            "processor\t: %d\nvendor_id\t: %s\nmodel name\t: %s\nflags\t\t: fpu %s\n"
            % (number, vendor, model, " ".join(flags))
            for number in range(12)
        ]
        self.write("/proc/cpuinfo", "\n".join(blocks), mode=0o444)
        self.write("/dev/kvm", "", mode=0o666)
        module = "kvm_amd" if amd else "kvm_intel"
        self.write("/sys/module/%s/parameters/nested" % module, "1\n" if amd else "Y\n")

    def interrupts(self, remapped=True):
        """
        /proc/interrupts of two CPUs, with the kinds of lines that the
        reference PC has. While the IOMMU remaps interrupts, the chips of the
        devices have "IR-" in their names; its own never have.
        """
        prefix = "IR-" if remapped else ""
        rows = [
            (0, prefix + "IO-APIC", "2-edge", "timer"),
            (25, "IOMMU-MSI", "368-edge", "AMD-Vi0-Evt"),
            (28, prefix + "PCI-MSI-0000:00:01.1", "0-edge", "PCIe PME, PCIe bwctrl"),
            (47, prefix + "PCI-MSIX-0000:07:00.3", "0-edge", "xhci_hcd"),
        ]
        lines = ["            CPU0       CPU1"]
        lines += ["%4d:        136          0  %-24s %9s      %s" % row for row in rows]
        lines.append(" NMI:       5095       5560   Non-maskable interrupts")
        self.write("/proc/interrupts", "\n".join(lines) + "\n", mode=0o444)

    def acpi_table(self, name):
        self.write(
            "/sys/firmware/acpi/tables/" + name, name.encode("ascii") + b"\0" * 44, mode=0o400
        )

    def iommu_group(self, number, bdfs, dtype="DMA-FQ"):
        group = "/sys/kernel/iommu_groups/%d" % number
        self.mkdir(group + "/devices")
        self.write(group + "/type", dtype + "\n")
        for bdf in bdfs:
            self.symlink(group + "/devices/" + bdf, self.devpaths[bdf])
            self.symlink(self.devpaths[bdf] + "/iommu_group", group)

    # Devices

    def pci(
        self,
        bdf,
        vendor,
        device,
        pci_class,
        driver=None,
        module=None,
        boot_vga=None,
        group=None,
        drm=(),
        modalias=None,
        parent=None,
    ):
        """A PCI function below the root bus, or below the bridge ``parent``"""
        base = self.devpaths[parent] if parent else "/sys/devices/pci0000:00"
        devpath = base + "/" + bdf
        self.devpaths[bdf] = devpath
        self.mkdir(devpath)
        self.write(devpath + "/vendor", "0x%04x\n" % vendor)
        self.write(devpath + "/device", "0x%04x\n" % device)
        self.write(devpath + "/class", "0x%06x\n" % pci_class)
        if modalias is None:
            modalias = "pci:v%08Xd%08Xsv00000000sd00000000bc%02Xsc%02Xi%02X" % (
                vendor,
                device,
                pci_class >> 16,
                (pci_class >> 8) & 0xFF,
                pci_class & 0xFF,
            )
        self.write(devpath + "/modalias", modalias + "\n")
        if boot_vga is not None:
            self.write(devpath + "/boot_vga", "1\n" if boot_vga else "0\n")
        self.symlink("/sys/bus/pci/devices/" + bdf, devpath)
        if driver:
            self.bind(bdf, driver, module)
        if group is not None:
            self.mkdir("/sys/kernel/iommu_groups/%d/devices" % group)
            if not os.path.exists(self.local("/sys/kernel/iommu_groups/%d/type" % group)):
                self.write("/sys/kernel/iommu_groups/%d/type" % group, "DMA-FQ\n")
            self.symlink("/sys/kernel/iommu_groups/%d/devices/%s" % (group, bdf), devpath)
            self.symlink(devpath + "/iommu_group", "/sys/kernel/iommu_groups/%d" % group)
        for node in drm:
            self.mkdir(devpath + "/drm/" + node)
            self.symlink("/sys/class/drm/" + node, devpath + "/drm/" + node)
            self.write("/dev/dri/" + node, "", mode=0o660)
        return devpath

    def bind(self, bdf, driver, module=None):
        """Bind the PCI function ``bdf`` to ``driver``"""
        drvdir = "/sys/bus/pci/drivers/" + driver
        self.mkdir(drvdir)
        self.symlink(self.devpaths[bdf] + "/driver", drvdir)
        self.symlink(drvdir + "/" + bdf, self.devpaths[bdf])
        if module:
            self.mkdir("/sys/module/" + module)
            self.symlink(drvdir + "/module", "/sys/module/" + module)

    def drm_connector(self, card, name, status, bdf):
        connector = "%s/drm/%s/%s-%s" % (self.devpaths[bdf], card, card, name)
        self.mkdir(connector)
        self.write(connector + "/status", status + "\n")
        self.symlink("/sys/class/drm/%s-%s" % (card, name), connector)

    def usb_device(self, bdf, port, vendor, product, interfaces):
        """
        A USB device on the controller ``bdf``. ``interfaces``: (class,
        subclass, protocol, key_bits); key_bits gives the interface an input
        device with these key capabilities
        """
        devpath = "%s/usb1/1-%s" % (self.devpaths[bdf], port)
        self.mkdir(devpath)
        self.write(devpath + "/idVendor", "%04x\n" % vendor)
        self.write(devpath + "/idProduct", "%04x\n" % product)
        self.write(devpath + "/busnum", "1\n")
        self._usb_devnum += 1
        self.write(devpath + "/devnum", "%d\n" % self._usb_devnum)
        self.symlink("/sys/bus/usb/devices/1-%s" % port, devpath)
        for number, (cls, subclass, protocol, key_bits) in enumerate(interfaces):
            iface = "%s/1-%s:1.%d" % (devpath, port, number)
            self.mkdir(iface)
            self.write(iface + "/bInterfaceClass", "%02x\n" % cls)
            self.write(iface + "/bInterfaceSubClass", "%02x\n" % subclass)
            self.write(iface + "/bInterfaceProtocol", "%02x\n" % protocol)
            if key_bits:
                self._input_count += 1
                hid = "%s/0003:%04X:%04X.%04X" % (iface, vendor, product, self._input_count)
                inputdir = "%s/input/input%d" % (hid, self._input_count)
                self.write(inputdir + "/capabilities/key", key_bits + "\n")
                self.write(inputdir + "/id/bustype", "0003\n")
                self.symlink("/sys/class/input/input%d" % self._input_count, inputdir)
        return devpath

    def block(self, name, bdf_path, partitions=(), slaves=(), devnum=None):
        """
        A block device below the PCI function ``bdf_path`` (None: a virtual
        device such as zram0); partitions are names below it
        """
        if bdf_path is None:
            devpath = "/sys/devices/virtual/block/" + name
        else:
            devpath = "%s/nvme/nvme0/%s" % (self.devpaths[bdf_path], name)
        major, minor = (devnum or "259:0").split(":")
        self.mkdir(devpath)
        self.write(devpath + "/dev", "%s:%s\n" % (major, minor))
        self.symlink("/sys/block/" + name, devpath)
        self.symlink("/sys/class/block/" + name, devpath)
        self.write("/dev/" + name, "", mode=0o660)
        for offset, part in enumerate(partitions, start=1):
            partpath = devpath + "/" + part
            self.mkdir(partpath)
            self.write(partpath + "/dev", "%s:%d\n" % (major, int(minor) + offset))
            self.write(partpath + "/partition", "%d\n" % offset)
            self.symlink("/sys/class/block/" + part, partpath)
            self.write("/dev/" + part, "", mode=0o660)
        for slave in slaves:
            self.symlink(devpath + "/slaves/" + slave, "/sys/class/block/" + slave)
        return devpath

    # /proc and /sys files

    def mountinfo(self, entries):
        """
        /proc/self/mountinfo from entries: (mount id, parent id,
        major:minor, root, mount point, fstype, source, super options)
        """
        lines = ["%d %d %s %s %s rw,relatime - %s %s %s" % entry for entry in entries]
        self.write("/proc/self/mountinfo", "\n".join(lines) + "\n", mode=0o444)

    def swaps(self, entries):
        """entries: (device, type, size KiB)"""
        lines = ["Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority"]
        lines += ["%s\t\t%s\t%d\t\t0\t\t100" % entry for entry in entries]
        self.write("/proc/swaps", "\n".join(lines) + "\n", mode=0o444)

    def btrfs(self, fsid, members):
        for member in members:
            self.symlink(
                "/sys/fs/btrfs/%s/devices/%s" % (fsid, member), "/sys/class/block/" + member
            )

    def meminfo(self, total_kib, available_kib, hugepagesize_kib=2048):
        lines = [
            "MemTotal:       %d kB" % total_kib,
            "MemFree:        %d kB" % (available_kib - 1048576),
            "MemAvailable:   %d kB" % available_kib,
            "HugePages_Total:       0",
            "HugePages_Free:        0",
            "HugePages_Rsvd:        0",
            "HugePages_Surp:        0",
            "Hugepagesize:       %d kB" % hugepagesize_kib,
        ]
        self.write("/proc/meminfo", "\n".join(lines) + "\n", mode=0o444)

    def hugepage_pool(self, page_kib, nr=0, free=0, resv=0, surplus=0, overcommit=0):
        pool = "/sys/kernel/mm/hugepages/hugepages-%dkB" % page_kib
        values = {
            "nr_hugepages": nr,
            "free_hugepages": free,
            "resv_hugepages": resv,
            "surplus_hugepages": surplus,
            "nr_overcommit_hugepages": overcommit,
        }
        for name, value in values.items():
            self.write("%s/%s" % (pool, name), "%d\n" % value)

    def mounts(self, entries):
        """entries: (source, mount point, fstype, options)"""
        lines = ["%s %s %s %s 0 0" % entry for entry in entries]
        self.write("/proc/mounts", "\n".join(lines) + "\n", mode=0o444)

    def cmdline(self, text):
        self.write("/proc/cmdline", text + "\n", mode=0o444)

    def selinux(self, mode="enforcing"):
        if mode == "disabled":
            self.remove("/sys/fs/selinux")
        else:
            self.write("/sys/fs/selinux/enforce", "1" if mode == "enforcing" else "0")
        self.write("/etc/selinux/config", "SELINUX=%s\nSELINUXTYPE=targeted\n" % mode)

    def secure_boot(self, enabled=True, lockdown="integrity"):
        name = "SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
        self.write("/sys/firmware/efi/efivars/" + name, b"\x06\x00\x00\x00" + bytes([int(enabled)]))
        modes = ["none", "integrity", "confidentiality"]
        text = " ".join("[%s]" % mode if mode == lockdown else mode for mode in modes)
        self.write("/sys/kernel/security/lockdown", text + "\n", mode=0o444)

    def btime(self, epoch):
        self.write(
            "/proc/stat",
            "cpu  100 0 100 1000 0 0 0 0 0 0\nbtime %d\nprocesses 1000\n" % epoch,
            mode=0o444,
        )

    def current_btime(self):
        with open(self.local("/proc/stat"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    return int(line.split()[1])
        return None

    def tool(self, name):
        """
        A trusted fake tool in /usr/bin, a link to its program for those of
        TOOL_LINKS; its "#!" line names no interpreter: it cannot start
        """
        if not os.path.lexists(self.local("/usr/sbin")):
            self.mkdir("/usr/bin")
            self.symlink("/usr/sbin", "/usr/bin")
        program = TOOL_LINKS.get(name, name)
        self.write("/usr/bin/" + program, FAKE_TOOL_SCRIPT % program, mode=0o755)
        if program != name:
            self.symlink("/usr/bin/" + name, "/usr/bin/" + program)

    def grub_defaults(self, **settings):
        """
        /etc/default/grub of Fedora with other or additional ``settings``,
        written as they stand in the file; None leaves a line out
        """
        settings = dict(self.GRUB_DEFAULTS, **settings)
        lines = ["%s=%s\n" % item for item in settings.items() if item[1] is not None]
        self.write("/etc/default/grub", "".join(lines))

    def _boot_entry(self, name, kver, options, tuned):
        """
        The BLS file of the kernel ``kver`` in the form of kernel-install.
        Every user may read the file, but only root its directory.
        """
        self.mkdir("/boot/loader/entries", 0o700)
        path = "/boot/loader/entries/%s-%s.conf" % (MACHINE_ID, name)
        self.write(
            path,
            "title Fedora Linux (%s) 45 (Workstation Edition)\nversion %s\nlinux /vmlinuz-%s\n"
            "initrd /initramfs-%s.img%s\noptions %s\ngrub_users $grub_users\n"
            "grub_arg --unrestricted\ngrub_class fedora\n\n"
            % (kver, kver, kver, kver, tuned, options),
        )
        return path

    def kernel(self, kver, image=True, mtime=None, options=None):
        """
        An installed kernel with its BLS entry, modules and initramfs image;
        ``options`` is the text of the options line of the entry
        """
        self._kernel_count += 1
        if mtime is None:
            mtime = self.KERNEL_MTIME + 86400 * self._kernel_count
        self.mkdir("/boot")
        self.write("/boot/vmlinuz-" + kver, b"\x7fELF fake kernel", mode=0o755)
        paths = ["/boot/vmlinuz-" + kver]
        if image:
            self.write("/boot/initramfs-%s.img" % kver, b"fake initramfs", mode=0o600)
            paths.append("/boot/initramfs-%s.img" % kver)
        if options is None:
            options = self.BOOT_ARGS + " "
        paths.append(self._boot_entry(kver, kver, options, " $tuned_initrd"))
        self.write("/usr/lib/modules/%s/modules.dep" % kver, MODULES_DEP)
        self.write("/usr/lib/modules/%s/vmlinuz" % kver, b"\x7fELF fake kernel", mode=0o755)
        for path in paths:
            os.utime(self.local(path), (mtime, mtime), follow_symlinks=False)

    def rescue(self, image=True, kver=None):
        """The rescue kernel, a copy of ``kver``: without it, of the kernel that came first"""
        self.mkdir("/boot")
        head = kernel_head(self.KERNELS[0] if kver is None else kver)
        self.write("/boot/vmlinuz-0-rescue-" + MACHINE_ID, head, mode=0o755)
        if image:
            self.write("/boot/initramfs-0-rescue-%s.img" % MACHINE_ID, b"fake rescue", mode=0o600)
        self._boot_entry("0-rescue", "0-rescue-" + MACHINE_ID, self.BOOT_ARGS + " ", "")

    def container_marker(self, name):
        self.write(name if name.startswith("/") else "/" + name, "")

    def rpm_lock_file(self):
        self.write(FakeRpm.LOCK_PATH, "", mode=0o644)

    def default_kernel(self):
        return self.KERNELS[-1]

    def _boot_state(self, now):
        """The files a boot writes: cmdline, running kernel, /run, btime"""
        text, kver = _next_boot(self)
        self.cmdline(text)
        self.running_kernel(kver)
        self.remove("/run")
        self.mkdir("/run", 0o755)
        self.mkdir("/run/bluevm", 0o755)
        self.mkdir("/run/bluevm/hugepages", 0o700)
        self.hugepage_pool(2048)
        self.btime(int(now.timestamp()))

    def reference_host(self, fresh=True):
        """
        The machine of tests/data/testdriver/bluevm-ref.xml (section 12.2),
        all-OK for hostcheck by construction. fresh=True: nouveau and
        snd_hda_intel drive the RTX slot (card1, renderD129) and no blueVM
        file exists. fresh=False: the RTX functions have no driver and no
        DRM nodes, then each CONFIGURED_STATE entry adds its configured
        state; no record is written under /var/lib/bluevm.
        """
        self.write("/etc/machine-id", MACHINE_ID + "\n", mode=0o444)
        self.write("/etc/os-release", 'NAME="Fedora Linux"\nVERSION_ID=45\nID=fedora\n')
        self.symlink("/lib", "/usr/lib")
        self.cpu()
        self.interrupts()
        self.acpi_table("IVRS")
        self.grub_defaults()
        self.write("/etc/kernel/cmdline", self.BOOT_ARGS + " \n")
        self.mkdir("/etc/libvirt", 0o700)
        self.mkdir("/etc/modprobe.d")
        self.mkdir("/etc/dracut.conf.d")
        self.mkdir("/usr/local/lib")
        self.mkdir("/var/lib")
        self.mkdir("/var/log")
        self.mkdir("/dev/shm", 0o1777)
        for name in ("grubby", "dracut", "lsinitrd", "modprobe", "systemctl", "restorecon"):
            self.tool(name)
        for name in ("rpm", "virtqemud", "systemd-tmpfiles"):
            self.tool(name)
        self.rpm_lock_file()
        # PCI: the GPU slot shares group 1 with the dummy host bridge and the GPP bridge
        self.pci("0000:00:00.0", 0x1022, 0x1630, 0x060000, group=0)
        self.pci("0000:00:01.0", 0x1022, 0x1632, 0x060000, group=1)
        self.pci("0000:00:01.1", 0x1022, 0x1633, 0x060400, driver="pcieport", group=1)
        gpu_driver, audio_driver = ("nouveau", "snd_hda_intel") if fresh else (None, None)
        self.pci(
            self.RTX,
            0x10DE,
            0x2482,
            0x030000,
            driver=gpu_driver,
            module=gpu_driver,
            boot_vga=False,
            group=1,
            drm=("card1", "renderD129") if fresh else (),
            parent="0000:00:01.1",
        )
        self.pci(
            self.RTX_AUDIO,
            0x10DE,
            0x228B,
            0x040300,
            driver=audio_driver,
            module=audio_driver,
            group=1,
            parent="0000:00:01.1",
        )
        # Placeholders (real IDs unknown): NVMe, chipset USB controller, NIC
        for bridge, group in (("0000:00:02.1", 2), ("0000:00:02.2", 4), ("0000:00:02.3", 6)):
            self.pci(bridge, 0x1022, 0x1634, 0x060400, driver="pcieport", group=group)
        self.pci(
            self.NVME,
            0xFFFE,
            0x0001,
            0x010802,
            driver="nvme",
            module="nvme",
            group=3,
            parent="0000:00:02.1",
        )
        self.pci(
            self.USB,
            0xFFFE,
            0x0002,
            0x0C0330,
            driver="xhci_hcd",
            module="xhci_pci",
            group=5,
            parent="0000:00:02.2",
        )
        self.pci(
            self.NIC,
            0xFFFE,
            0x0003,
            0x020000,
            driver="r8169",
            module="r8169",
            group=7,
            parent="0000:00:02.3",
        )
        self.pci("0000:00:08.1", 0x1022, 0x1635, 0x060400, driver="pcieport", group=8)
        self.pci(
            self.IGPU,
            0x1002,
            0x1638,
            0x030000,
            driver="amdgpu",
            module="amdgpu",
            boot_vga=True,
            group=9,
            drm=("card0", "renderD128"),
            parent="0000:00:08.1",
        )
        self.pci(
            self.IGPU_AUDIO,
            0x1002,
            0x1637,
            0x040300,
            driver="snd_hda_intel",
            module="snd_hda_intel",
            group=10,
            parent="0000:00:08.1",
        )
        self.drm_connector("card0", "HDMI-A-1", "connected", self.IGPU)
        if fresh:
            self.drm_connector("card1", "DP-1", "disconnected", self.RTX)
        # Keyboard (boot protocol, keys) and mouse on the chipset USB controller (placeholder IDs)
        self.usb_device(
            self.USB,
            "2",
            0xFFFE,
            0x1001,
            [(3, 1, 1, "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe")],
        )
        self.usb_device(self.USB, "3", 0xFFFE, 0x1002, [(3, 1, 2, "")])
        # Storage: one NVMe with the ESP, /boot, the btrfs root and a Windows partition
        self.block(
            "nvme0n1",
            self.NVME,
            ("nvme0n1p1", "nvme0n1p2", "nvme0n1p3", "nvme0n1p4"),
            devnum="259:0",
        )
        self.block("zram0", None, devnum="251:0")
        self.btrfs(self.ROOT_UUID, ["nvme0n1p3"])
        self.mountinfo(
            [
                (60, 1, "0:30", "/root", "/", "btrfs", "/dev/nvme0n1p3", "rw,subvol=/root"),
                (61, 60, "0:30", "/home", "/home", "btrfs", "/dev/nvme0n1p3", "rw,subvol=/home"),
                (62, 60, "259:2", "/", "/boot", "ext4", "/dev/nvme0n1p2", "rw"),
                (63, 62, "259:1", "/", "/boot/efi", "vfat", "/dev/nvme0n1p1", "rw,umask=0077"),
                (64, 60, "0:40", "/", "/dev/hugepages", "hugetlbfs", "hugetlbfs", "rw,pagesize=2M"),
            ]
        )
        self.mounts(
            [
                ("/dev/nvme0n1p3", "/", "btrfs", "rw,subvol=/root"),
                ("/dev/nvme0n1p3", "/home", "btrfs", "rw,subvol=/home"),
                ("/dev/nvme0n1p2", "/boot", "ext4", "rw"),
                ("/dev/nvme0n1p1", "/boot/efi", "vfat", "rw,umask=0077"),
                ("hugetlbfs", "/dev/hugepages", "hugetlbfs", "rw,pagesize=2M"),
            ]
        )
        self.mkdir("/dev/hugepages")
        self.swaps([("/dev/zram0", "partition", 8388604)])
        self.meminfo(32 * 1048576, 28 * 1048576)
        for kver in self.KERNELS:
            self.kernel(kver)
        self.rescue()
        self.mkdir("/boot/efi", 0o700)
        self.mkdir("/boot/efi/EFI/fedora", 0o700)
        self.selinux("enforcing")
        self.secure_boot(True)
        self._boot_state(FIXED_NOW - datetime.timedelta(hours=1))
        if not fresh:
            for configure in CONFIGURED_STATE:
                configure(self)

    def simulate_reboot(self, now):
        """
        A restart at ``now`` (an aware datetime, env.clock()): each
        REBOOT_RULES entry runs first, then the boot state is written again,
        btime becomes ``now`` and the fake boottime of ``env`` moves on
        """
        current = self.current_btime()
        when = int(now.timestamp())
        assert current is None or when >= current, "simulate_reboot(): %s is before btime" % now
        for rule in REBOOT_RULES:
            rule(self, now)
        self._boot_state(now)
        if self.env is not None and isinstance(self.env.boottime, FakeBoottime):
            self.env.boottime.set(self.env.boottime() + REBOOT_BOOTTIME_STEP)

    def pci_inventory(self):
        """{bdf: (vendor, device, class, IOMMU group)} of every PCI function in the tree"""
        inventory = {}
        for bdf in sorted(os.listdir(self.local("/sys/bus/pci/devices"))):
            devdir = self.local("/sys/bus/pci/devices/" + bdf)
            values = []
            for name in ("vendor", "device", "class"):
                with open(os.path.join(devdir, name), encoding="utf-8") as f:
                    values.append(int(f.read(), 16))
            group = int(os.path.basename(os.readlink(os.path.join(devdir, "iommu_group"))))
            inventory[bdf] = (*values, group)
        return inventory


REFERENCE_XML = os.path.join(utils.DATADIR, "testdriver", "bluevm-ref.xml")


def reference_uri(caps="kvm-x86_64.xml", domcaps="kvm-x86_64-domcaps-latest.xml"):
    """
    The magic test-driver URI of the reference host: bluevm-ref.xml as a
    KVM host that says it is qemu:///system, like utils.URIs.kvm_x86
    """
    capsdir = os.path.join(utils.DATADIR, "capabilities")
    uri = "__virtinst_test__test://%s,predictable,fakeuri=qemu:///system" % REFERENCE_XML
    if caps:
        uri += ",caps=%s" % os.path.join(capsdir, caps)
    if domcaps:
        uri += ",domcaps=%s" % os.path.join(capsdir, domcaps)
    return uri


def reference_connect(**kwargs):
    """An env.connect that returns a test-driver connection on bluevm-ref.xml"""
    conn = utils.URIs.openconn(reference_uri(**kwargs))
    return lambda: conn


#############################
# Tripwire matrix (S1 part) #
#############################


def _matrix_root(tmp_path):
    root = os.path.join(tmp_path, "matrix-root")
    os.makedirs(root, exist_ok=True)
    return root


def _host_env_fields(tmp_path):
    return fake_env_fields(_matrix_root(tmp_path))


def _host_env_without(name):
    def prepare(tmp_path):
        fields = _host_env_fields(tmp_path)
        del fields[name]
        return lambda: hostrun.HostEnv(**fields)

    return prepare


def _host_env_on_host_root(tmp_path):
    fields = _host_env_fields(tmp_path)
    fields["root"] = "/"
    return lambda: hostrun.HostEnv(**fields)


def _real_runner_fake_root(tmp_path):
    env = make_env(tmp_path)
    return lambda: hostrun.RealRunner(env)


def _real_runner_host_root(_tmp_path):
    stub = types.SimpleNamespace(root="/")
    return lambda: hostrun.RealRunner(stub)


def _selinux_access(_tmp_path):
    return lambda: hostrun.SelinuxfsAccess().access("a_t", "b_t", "file", ["read"])


def _selinux_create(_tmp_path):
    return lambda: hostrun.SelinuxfsAccess().create("a_t", "b_t", "process")


def _nss_on_class(lookup):
    # The lookups are static methods: called on the class, no __init__ runs
    return lambda _tmp_path: lambda: lookup(hostrun.SystemNSS)


def _no_transact(_hostpath, _request):
    return b""


def _selinux_real_transact(query):
    # A fake HostFS, but the default transact, which opens the real selinuxfs
    def prepare(tmp_path):
        view = HostFS(_matrix_root(tmp_path))
        return lambda: query(hostrun.SelinuxfsAccess(view, None))

    return prepare


def _selinux_real_hostfs(_tmp_path):
    return lambda: hostrun.SelinuxfsAccess(None, _no_transact).access("a_t", "b_t", "file", [])


def _selinux_host_root(_tmp_path):
    view = types.SimpleNamespace(root="/")
    return lambda: hostrun.SelinuxfsAccess(view, _no_transact).access("a_t", "b_t", "file", [])


def _rpm_lock(tmp_path):
    env = make_env(tmp_path)
    return lambda: hostrun.RpmLock(env)


HOST_DEFAULTS += [
    ("HostFS('/')", lambda _tmp_path: lambda: HostFS("/")),
    ("RealRunner on a fake root", _real_runner_fake_root),
    ("RealRunner on root /", _real_runner_host_root),
]
HOST_DEFAULTS += [
    ("HostEnv without %s" % name, _host_env_without(name)) for name in hostrun.HOST_TOUCHING_FIELDS
]
HOST_DEFAULTS += [
    ("HostEnv on root /", _host_env_on_host_root),
    ("SystemNSS", lambda _tmp_path: hostrun.SystemNSS),
    ("SystemNSS.user_by_uid on the class", _nss_on_class(lambda nss: nss.user_by_uid(0))),
    ("SystemNSS.user_by_name on the class", _nss_on_class(lambda nss: nss.user_by_name("root"))),
    ("SystemNSS.group on the class", _nss_on_class(lambda nss: nss.group("root"))),
    ("SelinuxfsAccess access", _selinux_access),
    ("SelinuxfsAccess create", _selinux_create),
    (
        "SelinuxfsAccess access with the real transact",
        _selinux_real_transact(lambda query: query.access("a_t", "b_t", "file", ["read"])),
    ),
    (
        "SelinuxfsAccess create with the real transact",
        _selinux_real_transact(lambda query: query.create("a_t", "b_t", "process")),
    ),
    ("SelinuxfsAccess with the real HostFS", _selinux_real_hostfs),
    ("SelinuxfsAccess on root /", _selinux_host_root),
    ("rpm lock", _rpm_lock),
    ("inhibitor", lambda _tmp_path: lambda: hostrun.LogindInhibitor("shutdown:sleep", "test")),
    ("connect", lambda _tmp_path: hostrun.connect_system),
    ("disk_free", lambda _tmp_path: lambda: hostrun.statvfs_free("/", "/")),
    ("SystemFilesystems", lambda _tmp_path: hostrun.SystemFilesystems),
]
# On the class, like the lookups of SystemNSS. No descriptor has this
# number, so not even a broken tripwire can freeze anything.
HOST_DEFAULTS += [
    (
        "SystemFilesystems.%s on the class" % name,
        lambda _tmp_path, name=name: lambda: getattr(hostrun.SystemFilesystems, name)(1 << 20),
    )
    for name in ("identify", "freeze", "thaw", "sync")
]


class HostAccessRecorder:
    """
    While active, record and refuse every call that could reach the host
    (section 12.1): file, directory, user database, socket and libvirt
    calls, the spawn, and imports of gi. A refused call is a "host-access"
    violation and raises AssertionError; the real function never runs, so
    a broken tripwire fails the tripwire matrix without touching the host.
    """

    def __init__(self, patch):
        import ctypes
        import fcntl
        import grp
        import pwd
        import socket

        import libvirt

        from virtinst import cli

        self.calls = []
        targets = [
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (os, "stat"),
            (os, "lstat"),
            (os, "statvfs"),
            (os, "listdir"),
            (os, "scandir"),
            (os, "readlink"),
            (os, "getxattr"),
            (os, "access"),
            (os, "chdir"),
            (fcntl, "ioctl"),
            (ctypes, "CDLL"),
            (socket, "socket"),
            (libvirt, "open"),
            (libvirt, "openReadOnly"),
            (libvirt, "openAuth"),
            (cli, "getConnection"),
            (subprocess.Popen, "_execute_child"),
        ]
        targets += [(pwd, name) for name in dir(pwd) if name.startswith("getpw")]
        targets += [(grp, name) for name in dir(grp) if name.startswith("getgr")]
        for target, name in targets:
            patch.setattr(target, name, self._recorder(target, name))
        original_import = builtins.__import__

        def recording_import(name, *args, **kwargs):
            if name == "gi" or name.startswith("gi."):
                self._refuse("import", name)
            return original_import(name, *args, **kwargs)

        patch.setattr(builtins, "__import__", recording_import)

    def _refuse(self, label, detail):
        self.calls.append((label, detail))
        record_violation("host-access", "%s %r" % (label, detail))
        raise AssertionError("HostAccessRecorder: %s would reach the host" % label)

    def _recorder(self, target, name):
        label = "%s.%s" % (getattr(target, "__name__", target), name)

        def record(*args, **_kwargs):
            self._refuse(label, args[:2])

        return record


###################################################
# Slice S2: rpm --qf, modprobe, grubby, virtqemud #
###################################################


# What check "libvirt-service" and boot_snapshot() ask rpm about the reference host
FakeRpm.DEFAULT["packages"][
    "libvirt-daemon-config-network"
] = "libvirt-daemon-config-network-12.0.0-1.fc45.x86_64"
FakeRpm.DEFAULT["files"]["/usr/bin/grubby"] = "grubby"


def _root_text(env, hostpath, errors="strict"):
    """The text of a file in the fake root, or None when it does not exist"""
    local = os.path.join(env.root, hostpath.lstrip("/"))
    try:
        with open(local, encoding="utf-8", errors=errors) as f:
            return f.read()
    except FileNotFoundError:
        return None


class FakeRpmQueryFormat(FakeRpm):
    """
    FakeRpm that also answers rpm -qf --qf %{NAME}\\n <file>. Without the
    "\\n" of the format, the names of two owners run together like in rpm.
    """

    # The known formats, with what each one prints after a name
    FORMATS = {"%{NAME}": "", "%{NAME}\\n": "\n"}

    def __call__(self, argv, input_bytes):
        args = argv[1:]
        if len(args) != 4 or args[:2] != ["-qf", "--qf"] or args[2] not in self.FORMATS:
            return super().__call__(argv, input_bytes)
        return self._owned(argv, args[3], lambda name: name + self.FORMATS[args[2]])


class FakeModprobe:
    """
    modprobe -R <modalias>: the modules whose alias pattern matches, one
    per line. The state "aliases" is a list of [pattern, module].
    """

    ALIASES = [
        ["pci:v000010DEd*sv*sd*bc03sc*i*", "nouveau"],
        ["pci:v00001002d*sv*sd*bc03sc*i*", "amdgpu"],
        ["pci:v*d*sv*sd*bc04sc03i00", "snd_hda_intel"],
        ["pci:v*d*sv*sd*bc0Csc03i30", "xhci_pci"],
        ["pci:v000010DEd*sv*sd*bc0Csc80i00", "i2c_nvidia_gpu"],
    ]

    def __init__(self, env):
        self.env = env
        self.state = _FakeState(env, "modprobe", {"aliases": self.ALIASES})

    def __call__(self, argv, input_bytes):
        args = argv[1:]
        if len(args) != 2 or args[0] != "-R":
            return command_result(argv, 1, "", "Unknown fake modprobe call: %s\n" % args)
        aliases = self.state.load()["aliases"]
        modules = [name for pattern, name in aliases if fnmatch.fnmatchcase(args[1], pattern)]
        if not modules:
            kver = (_root_text(self.env, "/proc/sys/kernel/osrelease") or "").strip()
            message = "modprobe: FATAL: Module %s not found in directory /lib/modules/%s\n"
            return command_result(argv, 1, "", message % (args[1], kver))
        return command_result(argv, 0, "".join(name + "\n" for name in modules))


def _version_sort_key(name):
    """
    The order of "sort -V": numbers compare as numbers, "~" comes before
    the end of the name, and letters come before other characters
    """
    return [
        (
            [-1 if c == "~" else ord(c) if c.isalpha() else ord(c) + 256 for c in text] + [0],
            int(number or 0),
        )
        for text, number in re.findall(r"([^0-9]*)([0-9]*)", name)
    ]


class FakeGrubby:
    """
    Fedora's grubby (grubby-bls) over the BLS files of the fake root:
    --info=ALL, --default-index, and --update-kernel=ALL|<kernel> with
    --remove-args and --args. test_bluevm_tooltranscripts.py compares it
    with recorded answers of the real tool. The entries are sorted by file
    name like "sort -Vr", so the rescue entry is the last one, and entry 0
    need not be the newest kernel.

    An update of ALL changes GRUB_CMDLINE_LINUX in /etc/default/grub, then
    the entries except those that use $kernelopts, then /etc/kernel/cmdline.
    It leaves an empty GRUB_CMDLINE_LINUX alone, creates a missing
    /etc/kernel/cmdline from the last entry, and keeps only the first line
    of an existing one. When a file cannot be written, as each entry on a
    read-only /boot, it says so, goes on with the others and exits 0. No
    update changes the default entry.
    Without root, grubby sees no entries, and only a call that names a
    kernel exits 1.

    It is a shell script that works on words, in / because bluevm-host runs
    it there: a word that is a pattern becomes the names that match it,
    blanks in quotes become one space, and a -n, -e or -E in front of all
    others is lost. sed writes each line of an entry that starts with the
    letters "options", and that of GRUB_CMDLINE_LINUX up to a byte that is
    not UTF-8. "&" stands for the old line there, and a backslash is lost,
    as it is where the shell reads /etc/kernel/cmdline.

    script() sets what the state file /.fake/grubby.json holds:
    fail: calls that exit 1 for root too, "info" and "default-index".
    update_failures: one item per coming update call: None lets it work, 0
    fails it with exit 1 before any change, and N lets /boot get full after
    N entries, so that the others stay as they are.
    unwritable: patterns of host paths that no update can write.
    kernelopts: the value that grubenv has for $kernelopts, None without it.
    update_default: what the next update call that works stores as the
    default entry, like default_entry().

    The default entry is the one that SysfsBuilder.default_entry() stored,
    else entry 0. Like saved_entry it may also be an entry id, an index or
    a title. For one that names no entry --default-index prints an empty
    line, and default_index() is -1.
    """

    DEFAULT = {
        "fail": [],
        "update_failures": [],
        "unwritable": [],
        "kernelopts": None,
        "update_default": None,
    }
    DEFAULT_ENTRY = "/.fake/grubby/default"
    ENTRIES = "/boot/loader/entries"
    GRUB_DEFAULTS = "/etc/default/grub"
    CMDLINE = "/etc/kernel/cmdline"

    def __init__(self, env):
        self.env = env
        self.state = _FakeState(env, "grubby", self.DEFAULT)

    def _load(self):
        return dict(self.DEFAULT, **self.state.load())

    def script(self, **modes):
        unknown = sorted(set(modes) - set(self.DEFAULT))
        assert not unknown, "FakeGrubby.script(): unknown modes %s" % unknown
        self.state.save(dict(self._load(), **modes))

    def _local(self, hostpath):
        return os.path.join(self.env.root, hostpath.lstrip("/"))

    def _read(self, hostpath, errors="strict"):
        """The text of a host file, or None when it does not exist"""
        return _root_text(self.env, hostpath, errors)

    def _write(self, hostpath, text, errors="strict"):
        """Write a host file; an existing one keeps its mode"""
        local = self._local(hostpath)
        mode = stat.S_IMODE(os.stat(local).st_mode) if os.path.exists(local) else 0o644
        if not os.path.isdir(os.path.dirname(local)):
            os.mkdir(os.path.dirname(local))
            os.chmod(os.path.dirname(local), 0o755)
        with open(local, "w", encoding="utf-8", errors=errors) as f:
            f.write(text)
        os.chmod(local, mode)

    def entries(self):
        """
        The BLS entries in index order: dicts of their keys, plus "path",
        "id" and "kver". linux, initrd, options and title are "" in a file
        without them; the values of lines with the same key are joined.
        """
        directory = self._local(self.ENTRIES)
        names = os.listdir(directory) if os.path.isdir(directory) else []
        ids = [name[: -len(".conf")] for name in names if name.endswith(".conf")]
        entries = []
        for entry_id in sorted(ids, key=_version_sort_key, reverse=True):
            entry = {"linux": "", "initrd": "", "options": "", "title": ""}
            path = "%s/%s.conf" % (self.ENTRIES, entry_id)
            for line in self._read(path).split("\n"):
                key, _sep, value = line.partition(" ")
                entry[key] = " ".join([*entry.get(key, "").split(), *value.split()])
            entry.update(path=path, id=entry_id)
            entry["kver"] = os.path.basename(entry["linux"])[len("vmlinuz-") :]
            entries.append(entry)
        return entries

    def _args(self, entry):
        """The arguments of an entry, with the value that grubenv has for $kernelopts"""
        value = self._load()["kernelopts"] or "$kernelopts"
        args = entry["options"].split()
        args = " ".join(value if arg == "$kernelopts" else arg for arg in args).split()
        return self._expanded(args)

    def _expanded(self, words):
        """``words`` after a shell in / put the names that match in place of each pattern"""
        found = []
        for word in words:
            names = []
            if set(word) & set("*?["):
                pattern = glob.escape(self.env.root) + "/" + word.lstrip("/").replace("[^", "[!")
                start = "/" if word.startswith("/") else ""
                paths = sorted(glob.glob(pattern))
                names = [start + os.path.relpath(path, self.env.root) for path in paths]
            found += names or [word]
        return self._echoed(found)

    @staticmethod
    def _echoed(words):
        """``words`` without the first ones that "echo" takes for its own options"""
        return list(itertools.dropwhile(re.compile("-[neE]+").fullmatch, words))

    def default_index(self, entries):
        """The index of the default entry, or -1 when it names none"""
        stored = (self._read(self.DEFAULT_ENTRY) or "").strip()
        for index, entry in enumerate(entries):
            names = [entry["kver"], entry["id"], entry["title"], str(index)]
            if entry["kver"].startswith("0-rescue-"):
                names.append("rescue")
            if not stored or stored in names:
                return index
        return -1

    @staticmethod
    def info_text(entries):
        """What --info=ALL prints: the first root= has a line of its own and is not in args"""
        lines = []
        for index, entry in enumerate(entries):
            args = " ".join(entry["options"].split())
            root = re.search(r"(?<!\S)root=(\S*) ?", args)
            if root:
                args = args[: root.start()] + args[root.end() :]
            lines.append("index=%d" % index)
            lines.append('kernel="/boot%s"' % entry["linux"])
            lines.append('args="%s"' % args)
            if root:
                lines.append('root="%s"' % root.group(1))
            lines.append('initrd="/boot%s"' % entry["initrd"])
            lines.append('title="%s"' % entry["title"])
            lines.append('id="%s"' % entry["id"])
        return "".join(line + "\n" for line in lines)

    @staticmethod
    def update_args(args, remove, add):
        """
        update_args() of grubby-bls: removing key=value drops its first
        match only, removing a bare key drops every key and key=...; adding
        an argument drops every one with its key, then appends it. The real
        tool uses the arguments as patterns too.
        """
        text = " ".join(args)
        for item in remove:
            if "=" in item:
                text = re.sub(r"(^|\s)%s(\s|$)" % item, " ", text, count=1)
            else:
                text = re.sub(r"(^|\s)%s(\s|$|=\S*)" % item, " ", text)
        for item in add:
            text = re.sub(r"(^|\s)%s(\s|$|=\S*)" % item.partition("=")[0], " ", text)
        return FakeGrubby._echoed(text.split() + list(add))

    @staticmethod
    def _by_sed(start, new, line):
        """
        What "s/^<start>.*/<new>/" makes of ``line``. "." is no byte that is
        not UTF-8; escapes such as \\n are not known here.
        """
        old = re.match(re.escape(start) + "[^\udc80-\udcff]*", line)
        if old is None:
            return line
        new = re.sub(r"\\(.)|&", lambda match: match.group(1) or old.group(), new)
        return new + line[old.end() :]

    def _set_options(self, entry, args):
        new = "options " + " ".join(args)
        lines = self._read(entry["path"]).split("\n")
        text = "\n".join(self._by_sed("options", new, line) for line in lines)
        self._write(entry["path"], text)

    @staticmethod
    def _sourced(text):
        """
        The GRUB_CMDLINE_LINUX that a shell has after it read ``text``. It
        knows quotes, continued lines, +=, export and a reference to the
        variable itself, but no other expansion. A line that goes on after
        an assignment is a command and sets nothing.
        """
        value = pending = ""
        for line in text.replace("\\\n", "").split("\n"):
            pending += line + "\n"
            try:
                words = shlex.split(pending, comments=True)
            except ValueError:
                # The quotes end in a later line, or nowhere
                continue
            pending = ""
            if words[:1] == ["export"]:
                del words[0]
            name, _sep, new = words[0].partition("=") if len(words) == 1 else ("", "", "")
            new = new.replace("$GRUB_CMDLINE_LINUX", value)
            if name == "GRUB_CMDLINE_LINUX":
                value = new
            elif name == "GRUB_CMDLINE_LINUX+":
                value += new
        return value

    def _update_grub_defaults(self, remove, add):
        """
        The new value goes between double quotes as it is, so a value with
        quotes breaks the file, and so does one with "&"
        """
        text = self._read(self.GRUB_DEFAULTS, "surrogateescape") or ""
        args = self._expanded(self._sourced(text).split())
        if not args:
            return
        new = 'GRUB_CMDLINE_LINUX="%s"' % " ".join(self.update_args(args, remove, add))
        lines = [self._by_sed("GRUB_CMDLINE_LINUX=", new, line) for line in text.split("\n")]
        self._write(self.GRUB_DEFAULTS, "\n".join(lines), "surrogateescape")

    def _write_errors(self, hostpath, unwritable, write, *args):
        """Call ``write(*args)`` unless ``hostpath`` is unwritable; returns the text on stderr"""
        mounts = self._read("/proc/mounts") or ""
        if hostpath.startswith("/boot/") and re.search(r"(?m)^\S+ /boot \S+ ro\b", mounts):
            temp = os.path.join(os.path.dirname(hostpath), "sedXXXXXX")
            return "sed: couldn't open temporary file %s: Read-only file system\n" % temp
        if not any(fnmatch.fnmatchcase(hostpath, pattern) for pattern in unwritable):
            write(*args)
            return ""
        if hostpath == self.CMDLINE:
            return "/usr/bin/grubby: line 546: %s: Operation not permitted\n" % hostpath
        temp = os.path.join(os.path.dirname(hostpath), "sedXXXXXX")
        return "sed: cannot rename %s to %s: Operation not permitted\n" % (temp, hostpath)

    def _update_all(self, entries, data, remove, add, limit):
        """An update of ALL with arguments; returns the text on stderr"""
        errors = self._write_errors(
            self.GRUB_DEFAULTS, data["unwritable"], self._update_grub_defaults, remove, add
        )
        chosen = [entry for entry in entries if "$kernelopts" not in entry["options"].split()]
        errors += self._update_entries(chosen, data, remove, add, limit)
        text = self._read(self.CMDLINE)
        if text is not None:
            # "read" without -r: a backslash also joins two lines
            line = re.match(r"(?:\\.|[^\\\n])*", text, re.DOTALL).group()
            line = re.sub(r"\\(.)", lambda match: match.group(1).strip("\n"), line, flags=re.DOTALL)
            args = self._expanded(line.split())
        elif entries:
            args = self._args(entries[-1])
        else:
            args = []
            errors += "/usr/bin/grubby: line 234: bls_options: bad array subscript\n"
        text = " ".join(self.update_args(args, remove, add)) + "\n"
        errors += self._write_errors(
            self.CMDLINE, data["unwritable"], self._write, self.CMDLINE, text
        )
        if data["kernelopts"] is not None:
            args = self.update_args(data["kernelopts"].split(), remove, add)
            data["kernelopts"] = " ".join(args)
        return errors

    def _update_entries(self, entries, data, remove, add, limit):
        """Change the options lines of ``entries``, or only of the first ``limit`` ones"""
        errors = ""
        for number, entry in enumerate(entries):
            if limit is not None and number >= limit:
                errors += "sed: couldn't flush <unknown>: No space left on device\n"
                continue
            args = self.update_args(self._args(entry), remove, add)
            errors += self._write_errors(
                entry["path"], data["unwritable"], self._set_options, entry, args
            )
        return errors

    def _update(self, argv, target, remove, add):
        data = self._load()
        entries = self.entries()
        chosen = [entry for entry in entries if target == "/boot" + entry["linux"]]
        if not chosen and target != "ALL":
            return command_result(argv, 1, "", "The param %s is incorrect\n" % target)
        limit = data["update_failures"].pop(0) if data["update_failures"] else None
        if limit == 0:
            self.state.save(data)
            return command_result(argv, 1, "", "fake grubby: failed before any change\n")
        errors = ""
        if (remove or add) and target == "ALL":
            errors = self._update_all(entries, data, remove, add, limit)
        elif remove or add:
            errors = self._update_entries(chosen, data, remove, add, limit)
        if not errors and data["update_default"] is not None:
            SysfsBuilder(self.env.root).default_entry(data["update_default"])
            data["update_default"] = None
        self.state.save(data)
        return command_result(argv, 0, "", errors)

    def _without_root(self, argv, target):
        """The answer to a normal user, who can read neither the entries nor grubenv"""
        errors = "grep: /boot/grub2/grubenv: Permission denied\n"
        if target == "ALL":
            errors += (
                "sed: couldn't open temporary file /etc/default/sedXXXXXX: Permission denied\n"
                "/usr/bin/grubby: line 546: /etc/kernel/cmdline: Permission denied\n"
            )
        elif target:
            return command_result(argv, 1, "", errors + "The param %s is incorrect\n" % target)
        return command_result(argv, 0, "\n" if argv[1] == "--default-index" else "", errors)

    def __call__(self, argv, input_bytes):
        args = argv[1:]
        calls = {"--info=ALL": "info", "--default-index": "default-index"}
        options = dict(arg.split("=", 1) for arg in args if "=" in arg)
        target = options.pop("--update-kernel", None)
        if target:
            known = len(options) == len(args) - 1 and set(options) <= {"--remove-args", "--args"}
        else:
            known = len(args) == 1 and args[0] in calls
        if not known:
            return command_result(argv, 1, "", "Unknown fake grubby call: %s\n" % args)
        if self.env.euid != 0:
            return self._without_root(argv, target)
        if target:
            remove = options.get("--remove-args", "").split()
            return self._update(argv, target, remove, options.get("--args", "").split())
        if calls[args[0]] in self._load()["fail"]:
            return command_result(argv, 1, "", "fake grubby: %s failed\n" % args[0])
        entries = self.entries()
        if args[0] == "--info=ALL":
            entries = [dict(entry, options=" ".join(self._args(entry))) for entry in entries]
            return command_result(argv, 0, self.info_text(entries))
        index = self.default_index(entries)
        return command_result(argv, 0, "\n" if index < 0 else "%d\n" % index)


class FakeVirtqemud:
    """
    virtqemud --version and libvirtd --version. set_version() scripts the
    answer of one daemon: a version such as "6.4.0", or "missing" for a
    program that cannot be started. The default is the version of the
    libvirt that the tests use.
    """

    def __init__(self, env):
        self.state = _FakeState(env, "virtqemud", {"versions": {}})

    def set_version(self, version, daemon="virtqemud"):
        data = self.state.load()
        data["versions"][daemon] = version
        self.state.save(data)

    @staticmethod
    def test_driver_version():
        import libvirt

        number = libvirt.getVersion()
        return "%d.%d.%d" % (number // 1000000, number // 1000 % 1000, number % 1000)

    def __call__(self, argv, input_bytes):
        name = os.path.basename(argv[0])
        if argv[1:] != ["--version"]:
            return command_result(argv, 1, "", "Unknown fake %s call: %s\n" % (name, argv[1:]))
        version = self.state.load()["versions"].get(name) or self.test_driver_version()
        if version == "missing":
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        return command_result(argv, 0, "%s (libvirt) %s\n" % (argv[0], version))


SIMULATORS["rpm"] = FakeRpmQueryFormat
SIMULATORS["modprobe"] = FakeModprobe
SIMULATORS["grubby"] = FakeGrubby
SIMULATORS["virtqemud"] = FakeVirtqemud
SIMULATORS["libvirtd"] = FakeVirtqemud


def _default_entry(self, kver):
    """
    SysfsBuilder.default_entry(): make the boot entry of the kernel
    ``kver``, or the rescue entry for "rescue", the default one. A kver
    without an entry gives a default that names no entry.
    """
    self.write(FakeGrubby.DEFAULT_ENTRY, kver + "\n")


def _simulate_kernel_update(self, kver):
    """
    SysfsBuilder.simulate_kernel_update(): install the kernel ``kver`` like
    an update does. Its boot entry gets the arguments of /etc/kernel/cmdline,
    or without that file those of the running kernel, and becomes the
    default one. The older entries, but not the rescue entry, get
    $tuned_params and $tuned_initrd if they do not have them.
    """
    text = _root_text(self, FakeGrubby.CMDLINE)
    if text is None:
        text = _root_text(self, "/proc/cmdline")
    args = [arg for arg in text.split() if not arg.startswith(("BOOT_IMAGE=", "initrd="))]
    mtime = self.KERNEL_MTIME
    for entry in FakeGrubby(self).entries():
        if entry["kver"].startswith("0-rescue-"):
            continue
        mtime = max(mtime, os.stat(self.local("/boot" + entry["linux"])).st_mtime)
        text = _root_text(self, entry["path"])
        for key, variable in (("options", "$tuned_params"), ("initrd", "$tuned_initrd")):
            if variable not in entry[key].split():
                text = re.sub(r"(?m)^%s .*$" % key, r"\g<0> " + variable, text)
        self.write(entry["path"], text)
    self.kernel(kver, mtime=mtime + 86400, options=" ".join([*args, "$tuned_params"]))
    self.default_entry(kver)


SysfsBuilder.default_entry = _default_entry
SysfsBuilder.simulate_kernel_update = _simulate_kernel_update


##########################################
# S3: safe writes and the transactions   #
##########################################


class FakeRestorecon:
    """
    restorecon <path> and restorecon -n -v <path>, with the answers of
    policycoreutils 3.11 on Fedora 45. mislabel(env, path) gives a path a
    label that is not the policy's: "-n -v" prints "Would relabel" for it,
    and plain restorecon changes its type, never the user, role or level.
    It leaves a ``sticky`` one as it is, which has a type of CUSTOMIZABLE.
    A path that never got a label counts as right. fail(env, path) makes
    every call for a path exit 1. Only a change saves the state, so "-n -v"
    stays read-only.
    """

    WRONG = "system_u:object_r:tmp_t:s0"
    # Two of the types that the policy lists in customizable_types
    CUSTOMIZABLE = ("container_file_t", "virt_content_t")
    STICKY = "system_u:object_r:container_file_t:s0"
    DEFAULT = {"fail": [], "labels": {}}
    # (host path pattern, type of the policy); anything else is etc_t
    POLICY = (
        ("/etc/default/grub", "bootloader_etc_t"),
        ("/etc/modprobe.d/*", "modules_conf_t"),
        ("/etc/libvirt/hooks", "virt_hook_t"),
        ("/etc/libvirt/hooks/*", "virt_hook_t"),
        ("/boot/*", "boot_t"),
        ("/usr/local/lib/tmpfiles.d*", "lib_t"),
        ("/var/lib/bluevm*", "var_lib_t"),
        ("/run/bluevm*", "var_run_t"),
        ("/usr/bin/*", "bin_t"),
        ("/var/log/*", "var_log_t"),
    )

    def __init__(self, env):
        self.env = env
        self.state = _FakeState(env, "restorecon", self.DEFAULT)

    @classmethod
    def mislabel(cls, env, hostpath, sticky=False, label=None):
        fake = cls(env)
        data = fake.state.load()
        data["labels"][hostpath] = label or (cls.STICKY if sticky else cls.WRONG)
        fake.state.save(data)

    @classmethod
    def fail(cls, env, hostpath, failing=True):
        fake = cls(env)
        data = fake.state.load()
        data["fail"] = [item for item in data["fail"] if item != hostpath]
        if failing:
            data["fail"].append(hostpath)
        fake.state.save(data)

    @classmethod
    def policy_label(cls, hostpath):
        for pattern, name in cls.POLICY:
            if fnmatch.fnmatchcase(hostpath, pattern):
                return "system_u:object_r:%s:s0" % name
        return "system_u:object_r:etc_t:s0"

    def _missing(self, argv, hostpath):
        """The answer for a path that does not exist or that only root can reach, or None"""
        local = os.path.join(self.env.root, hostpath[1:])
        text = "%s: open(%s) failed: No such file or directory\n"
        try:
            self.env.hostfs.check_access(hostpath, "stat")
        except PermissionError:
            text = "%s: open(%s) failed: Permission denied\n"
            return command_result(argv, 255, "", text % (argv[0], hostpath))
        if os.path.lexists(local):
            return None
        if not os.path.isdir(os.path.dirname(local)):
            text = (
                "%s: SELinux: Could not get canonical path for %s restorecon: "
                "No such file or directory.\n"
            )
        return command_result(argv, 255, "", text % (argv[0], hostpath))

    def __call__(self, argv, input_bytes):
        dry = argv[1:3] == ["-n", "-v"]
        paths = argv[3:] if dry else argv[1:]
        if len(paths) != 1 or not paths[0].startswith("/"):
            return command_result(argv, 1, "", "Unknown fake restorecon call: %s\n" % argv[1:])
        hostpath = paths[0]
        missing = self._missing(argv, hostpath)
        if missing is not None:
            return missing
        data = self.state.load()
        if hostpath in data["fail"]:
            return command_result(argv, 1, "", "restorecon: cannot relabel %s\n" % hostpath)
        policy = self.policy_label(hostpath)
        label = data["labels"].get(hostpath)
        text, wanted = "", policy
        if label is not None and label != policy:
            user, role, name, level = label.split(":", 3)
            wanted = ":".join([user, role, policy.split(":")[2], level])
            if name in self.CUSTOMIZABLE:
                text = "%s not reset as customized by admin to %s\n" % (hostpath, label)
                wanted = label
            elif label != wanted:
                text = "Would relabel %s from %s to %s\n" % (hostpath, label, wanted)
        if dry:
            return command_result(argv, 0, text)
        if label != wanted:
            data["labels"][hostpath] = wanted
            self.state.save(data)
        return command_result(argv)


class FakeXattrs:
    """
    The getxattr() of the fake SELinuxLabeler and HostFS: the labels that
    FakeRestorecon gave, those and the ACL of SharedMemory, and ENODATA for
    everything else
    """

    def __init__(self, env):
        self.env = env
        self.state = _FakeState(env, "restorecon", FakeRestorecon.DEFAULT)

    def __call__(self, path, name, follow_symlinks=True):
        assert not follow_symlinks
        hostpath = "/" + os.path.relpath(path, self.env.root)
        if hostpath == SharedMemory.PATH:
            value = SharedMemory(self.env).attribute(name)
        else:
            assert name == "security.selinux", hostpath
            value = self.state.load()["labels"].get(hostpath)
        if value is None:
            raise OSError(errno.ENODATA, os.strerror(errno.ENODATA), path)
        return value.encode("ascii") + b"\0"


SIMULATORS["restorecon"] = FakeRestorecon
# Without ``faults``, the writer follows the FaultPlan of its env
ENV_SEAMS["writer"] = hostwrite.HostWriter
ENV_SEAMS["labeler"] = lambda env: hostwrite.SELinuxLabeler(env, getxattr=FakeXattrs(env))


def _on_host_root(factory):
    # A stub env, so only the constructor under test can refuse
    return lambda _tmp_path: lambda: factory(types.SimpleNamespace(root="/"))


HOST_DEFAULTS += [
    ("HostWriter on root /", _on_host_root(hostwrite.HostWriter)),
    ("SELinuxLabeler on root /", _on_host_root(hostwrite.SELinuxLabeler)),
    ("TxStore on root /", _on_host_root(txn.TxStore)),
]


# Step kind -> the JSON of such a step in a record, without its index. Each
# line of txn.STEP_KINDS needs one here: a test reads them all in a process
# that imports nothing but txn (T-07).
STEP_SAMPLES = {
    "dir": {
        "kind": "dir",
        "status": "applied",
        "path": "/etc/libvirt/hooks/qemu.d",
        "remove": False,
        "mode": 0o755,
        "created": True,
        "before": {"exists": False},
        "after": None,
    },
    "file": {
        "kind": "file",
        "status": "applied",
        "path": "/etc/modprobe.d/bluevm-vfio.conf",
        "remove": False,
        "content_sha256": "0" * 64,
        "mode": 0o644,
        "marker": "# Managed by bluevm-host",
        "backup": None,
        "before": {"exists": False},
        "after": None,
    },
}


def journal_states(env):
    """{txid: state} of the journal on disk, {} without one"""
    path = os.path.join(env.root, txn.JOURNAL[1:])
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return {entry["txid"]: entry["state"] for entry in json.load(f)["transactions"]}


def record_state(root, txid):
    """The state in the record.json of ``txid``, or None without one"""
    path = os.path.join(root, txn.TxStore.txdir(txid)[1:], txn.RECORD_NAME)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)["state"]


def txid_dirs(root):
    """The transaction directories below the fake root ``root``"""
    path = os.path.join(root, txn.TRANSACTIONS[1:])
    return sorted(os.listdir(path)) if os.path.isdir(path) else []


class CrashPoint:
    """
    A fault point that a recorded run passed. ``window`` is what a crash
    there leaves of the transaction: "pre-txid" (no directory), "none" (no
    record), "open" or "closed" (the record's state). ``step`` is the index
    of the active step, ``failure`` the CrashPoint where the run failed.
    """

    def __init__(self, passed, window, failure=None):
        self.point = passed["point"]
        self.path = passed["path"]
        self.nth = passed["nth"]
        self.window = window
        self.step = getattr(passed["active_step"], "index", None)
        self.phase = passed["phase"]
        self.failure = failure

    def __repr__(self):
        return "<CrashPoint %s of %s, nth %d, %s>" % (self.point, self.path, self.nth, self.window)

    def key(self):
        return (self.point, self.path, self.nth)

    def arguments(self):
        """The arguments of FaultPlan.at() for exactly this point"""
        return (self.point, self.nth, None if self.path is None else glob.escape(self.path))

    def faults(self):
        """A FaultPlan that crashes here, after the failure of the recorded run"""
        plan = FaultPlan().at(*self.arguments(), crash=True)
        if self.failure is not None:
            plan.at(*self.failure.arguments())
        return plan


class _WindowRecorder(FaultPlan):
    """A FaultPlan that records a CrashPoint for every point it passes"""

    def __init__(self, env, argv, failure):
        super().__init__(record=True)
        self.points = []
        self.failure = failure
        self.known = txid_dirs(env.root)
        self.txid = next((arg for arg in argv if txn.is_txid(arg)), None)
        if failure is not None:
            self.at(*failure.arguments())

    def _window(self, root):
        # From the files, never from the record in memory: transition()
        # sets the state before it writes it
        txids = [name for name in txid_dirs(root) if name not in self.known]
        txid = self.txid or (txids[0] if txids else None)
        if txid is None:
            return "pre-txid"
        state = record_state(root, txid)
        if state is None:
            return "none"
        return "open" if state in txn.OPEN_STATES else "closed"

    def hit(self, point, path, env):
        window = self._window(env.root)
        try:
            super().hit(point, path, env)
        finally:
            self.points.append(CrashPoint(self.passed[-1], window, self.failure))


def _recorded_points(make, argv, wanted, failure=None):
    env = make()
    env.faults = recorder = _WindowRecorder(env, argv, failure)
    code, out, err = run_cli(env, argv)
    assert code == wanted, out + err
    return recorder.points


def crash_points(make, argv, fail=None):
    """
    Every point where the command ``argv`` can crash, as CrashPoints, from
    a recorded run on the fresh env of make() (section 12.2). With
    fail="last" the run fails at the last point that its last step passes,
    and only the points of the restore after it are returned.
    """
    points = _recorded_points(make, argv, hostcli.EXIT_OK)
    if fail is None:
        return points
    assert fail == "last"
    steps = [point for point in points if point.phase == "apply" and point.step is not None]
    failure = [point for point in steps if point.step == steps[-1].step][-1]
    points = _recorded_points(make, argv, hostcli.EXIT_FAILED_RESTORED, failure)
    return points[[point.key() for point in points].index(failure.key()) + 1 :]


class CrashMatrix:
    """
    The generated crash tests of one changing command (section 12.2).
    make() gives a fresh env, each time in a directory of its own, whose
    host is ready for ``argv``; ``argv`` has --yes. ``other`` is a command
    that changes something else and works beside any closed record.
    ``seams`` are fields of the envs that look at the frozen copy.
    """

    RUNS = ("apply", "restore", "rollback")

    def __init__(self, make, argv, other, **seams):
        self.make = make
        self.argv = list(argv)
        self.other = list(other)
        self.seams = seams
        env = make()
        self.start = host_tree(env.root)
        known = txid_dirs(env.root)
        code, out, err = run_cli(env, self.argv)
        assert code == hostcli.EXIT_OK, out + err
        [self.txid] = [name for name in txid_dirs(env.root) if name not in known]
        self.undo = ["rollback", self.txid, "--yes"]
        self._applied = freeze(env)
        # (run, window, digest of the frozen tree) of the crashes so far
        self._checked = set()

    def make_applied(self):
        """A fresh env whose host has the change of ``argv``, for the rollback run"""
        path = tempfile.mkdtemp(dir=os.path.dirname(self._applied))
        root = os.path.join(path, "root")
        shutil.copytree(self._applied, root, symlinks=True)
        return recover(root, **self.seams)

    def _run(self, run):
        """(make, argv) of one of the three recorded runs"""
        return (self.make_applied, self.undo) if run == "rollback" else (self.make, self.argv)

    def points(self, run):
        make, argv = self._run(run)
        return crash_points(make, argv, fail="last" if run == "restore" else None)

    def check(self, run, point):
        """
        Crash at ``point`` of the run and check what section 12.2 promises
        for its window. A tree that an earlier crash left too, down to the
        fake time, is not checked again: nothing else survives a crash.
        """
        make, argv = self._run(run)
        env = make()
        env.faults = point.faults()
        run_cli(env, argv, expect_crash=True)
        root = env.faults.frozen
        tree = json.dumps(tree_snapshot(root), sort_keys=True).encode("ascii")
        key = (run, point.window, hashlib.sha256(tree).hexdigest())
        if key not in self._checked:
            crash = _Crash(self, root, point)
            if run == "rollback":
                crash.check_rollback()
            else:
                getattr(crash, "check_" + point.window.replace("-", "_"))()
            self._checked.add(key)
        # Hundreds of points, each with two trees of small files, would use
        # up the inodes of a tmpfs
        for path in (env.root, root):
            shutil.rmtree(path)


class _Crash:
    """The frozen copy of one crash, and the checks of its window"""

    def __init__(self, matrix, root, point):
        self.matrix = matrix
        self.root = root
        self.point = point
        self.txid = matrix.txid
        self.state = record_state(root, self.txid)
        self.lagging = journal_states(self.env())

    def env(self, euid=0):
        return recover(self.root, euid=euid, **self.matrix.seams)

    def run(self, env, argv, wanted=hostcli.EXIT_OK):
        code, out, err = run_cli(env, argv)
        assert code == wanted, "%s after %r: exit %s, not %s\n%s%s" % (
            argv,
            self.point,
            code,
            wanted,
            out,
            err,
        )
        return out

    def same(self, found, wanted):
        assert found == wanted, "%r: %r, not %r" % (self.point, found, wanted)

    def at_start(self):
        self.same(host_tree(self.root), self.matrix.start)

    def errors(self, euid=0, wanted=None):
        """
        The errors of the check "setup-transactions" that name the txid;
        ``wanted`` is the exit status that "check" must have
        """
        code, out, _err = run_cli(self.env(euid), ["check", "--setup-only", "--json"])
        assert wanted in (None, code), "%r: check exits %s" % (self.point, code)
        return [
            result
            for result in json.loads(out)["results"]
            if result["id"] == "setup-transactions"
            and result["status"] == "error"
            and self.txid in result["title"]
        ]

    def listed(self, euid=0):
        """The state that "history" shows for the txid, or None"""
        out = self.run(self.env(euid), ["history", "--json"])
        states = {item["txid"]: item["state"] for item in json.loads(out)["transactions"]}
        return states.get(self.txid)

    def check_pre_txid(self):
        self.at_start()
        assert self.txid not in txid_dirs(self.root), self.point
        assert self.txid not in self.lagging, self.point
        for euid in (0, 1000):
            self.same(self.errors(euid), [])
        env = self.env()
        self.run(env, self.matrix.argv)
        for path, mode in ((txn.STATE_DIR, 0o755), (txn.TRANSACTIONS, 0o700), (txn.RUN_DIR, 0o755)):
            self.same(stat.S_IMODE(os.stat(os.path.join(self.root, path[1:])).st_mode), mode)
            if env.labeler.enabled():
                self.same(env.labeler.context(path), FakeRestorecon.policy_label(path))

    def check_none(self):
        self.at_start()
        self.same(self.errors(), [])
        self.same(self.listed(), "interrupted")
        # Without root only the journal can tell, and it does not know yet
        listed = self.lagging.get(self.txid)
        assert listed in (None, "applying"), self.point
        self.same(self.listed(1000), listed)
        for result in self.errors(1000):
            assert "until the next command that changes the host" in result["detail"], self.point
        env = self.env()
        self.run(env, self.matrix.argv)
        assert self.txid not in txid_dirs(self.root), self.point
        self.same(journal_states(env)[self.txid], "interrupted")

    def check_open(self):
        for euid in (0, 1000):
            self.same(len(self.errors(euid, hostcli.EXIT_CHECK_ERRORS)), 1)
        self.same(self.listed(), self.state)
        assert self.listed(1000) in txn.OPEN_STATES, self.point
        self.run(self.env(), self.matrix.argv, hostcli.EXIT_REFUSED)
        self.rolled_back()

    def rolled_back(self):
        """The rollback gives the start tree, and everybody sees it"""
        self.run(self.env(), self.matrix.undo)
        self.at_start()
        for euid in (0, 1000):
            self.same(self.errors(euid), [])
            self.same(self.listed(euid), "rolled-back")

    def check_closed(self):
        assert self.state in ("applied", "failed-restored"), self.point
        if self.state == "failed-restored":
            self.at_start()
        self.same(self.errors(), [])
        self.same(self.listed(), self.state)
        self.run(self.env(), self.matrix.other)
        self.same(self.listed(1000), self.state)
        if self.state == "failed-restored":
            self.no_images()

    def no_images(self):
        """After a finished undo nobody needs the image backups"""
        images = os.path.join(self.root, txn.TxStore.txdir(self.txid)[1:], "initramfs")
        assert not (os.path.isdir(images) and os.listdir(images)), self.point

    def check_rollback(self):
        if self.state != "rolled-back":
            unfinished = self.point.window == "open"
            errors = self.errors(wanted=hostcli.EXIT_CHECK_ERRORS if unfinished else None)
            self.same(len(errors), int(unfinished))
            self.same(self.listed(), self.state)
            self.rolled_back()
            return
        self.at_start()
        self.same(self.errors(), [])
        self.same(self.listed(), "rolled-back")
        self.run(self.env(), self.matrix.other)
        self.no_images()
        self.same(self.listed(1000), "rolled-back")
        assert "Nothing to do" in self.run(self.env(), self.matrix.undo), self.point


################################
# Slice S6: the libvirt hook   #
################################

VIOLATION_CLASSES.append(qemuhook.HookTripwire)


class ListLog:
    """A log for the hook that keeps its lines as (level, text)"""

    def __init__(self):
        self.lines = []

    def info(self, text):
        self.lines.append(("info", text))

    def error(self, text):
        self.lines.append(("error", text))

    def text(self):
        return "".join("%s: %s\n" % line for line in self.lines)


class SimKernel(qemuhook.PoolIO):
    """
    env.pool_io: a PoolIO whose huge page pools do what the kernel does with
    a write to nr_hugepages (set_max_huge_pages() in mm/hugetlb.c). The
    counters are the files of the fake root, which SysfsBuilder.hugepage_pool()
    writes, so HostFS and a frozen copy see them too; MemAvailable and the
    HugePages lines of /proc/meminfo follow them. The real PoolIO still does
    every read and write first.

    Knobs, to be set at any time:

    - ``contiguous_pages``: the fresh pages that the kernel can still make,
      None for as many as MemAvailable holds. Pages given back count again.
    - ``after_compact_pages``: what compact() raises that to; None when a
      compaction helps nothing
    - ``signal_after``: a signal cuts the next writes that make fresh pages
      short, each after the pages of one number of this list. The kernel
      reports no error then.
    - ``raise_on_set``: the errno of every write to nr_hugepages, or a
      function f(page_kib, count) that returns one or None
    - ``euid``: writes fail for every user but 0

    set_in_use() is what QEMU does. ``writes`` holds ("set", page size,
    count) and ("compact",) for each try, ``calls`` every host path that was
    looked up.
    """

    def __init__(self, root, trusted_uid=0, euid=0):
        super().__init__(root, trusted_uid=trusted_uid)
        self.euid = euid
        self.contiguous_pages = None
        self.after_compact_pages = None
        self.signal_after = []
        self.raise_on_set = None
        self.writes = []
        self.calls = []

    def resolve(self, hostpath):
        self.calls.append(hostpath)
        return super().resolve(hostpath)

    def set_persistent(self, page_kib, count):
        self.writes.append(("set", page_kib, count))
        error = self.raise_on_set
        if callable(error):
            error = error(page_kib, count)  # pylint: disable=not-callable
        if self.euid != 0:
            error = errno.EACCES
        if error:
            raise OSError(error, os.strerror(error), "nr_hugepages")
        pool = self.read_pool(page_kib)
        super().set_persistent(page_kib, count)
        before = pool.nr
        # Surplus pages turn persistent first, then come fresh ones
        pool.surplus -= min(pool.surplus, max(0, count - pool.persistent))
        fresh = min(max(0, count - pool.persistent), self._fresh_pages(page_kib))
        if fresh and self.signal_after:
            fresh = min(fresh, self.signal_after.pop(0))
        pool.nr += fresh
        pool.free += fresh
        # Down: free pages go, but not those that somebody has reserved. The
        # rest above ``count`` is surplus, freed when its user is done.
        keep = max(count, pool.resv + pool.nr - pool.free)
        gone = max(0, pool.persistent - keep)
        pool.nr -= gone
        pool.free -= gone
        pool.surplus += max(0, pool.persistent - count)
        self._store(page_kib, pool, pool.nr - before)

    def compact(self):
        self.writes.append(("compact",))
        if self.euid != 0:
            return False
        # The reference host has no file for it, so the effect needs none
        super().compact()
        if self.after_compact_pages is not None:
            self.contiguous_pages = self.after_compact_pages
        return True

    def _fresh_pages(self, page_kib):
        """How many pages the kernel can still make"""
        pages = self.meminfo()["MemAvailable"] // page_kib
        return pages if self.contiguous_pages is None else min(pages, self.contiguous_pages)

    def set_in_use(self, page_kib, pages, reserved=None):
        """
        The VMs together use ``pages`` pages, and ``reserved`` more are kept
        for them until they touch those (None: as many as before). They get
        free pages that nobody has reserved, then surplus ones, as many as
        nr_overcommit_hugepages allows. What they give back leaves the pool
        first where it is surplus.
        """
        pool = self.read_pool(page_kib)
        reserved = pool.resv if reserved is None else reserved
        more = pages + reserved - (pool.nr - pool.available)
        fresh = max(0, more - pool.available)
        if fresh:
            room = min(pool.overcommit - pool.surplus, self._fresh_pages(page_kib))
            assert fresh <= room, "the pool has too few free pages"
        elif more < 0:
            fresh = -min(-more, pool.surplus)
        pool.nr += fresh
        pool.surplus += fresh
        pool.free = pool.nr - pages
        pool.resv = reserved
        self._store(page_kib, pool, fresh)

    def _store(self, page_kib, pool, added):
        """Write the counters of ``pool``, which got ``added`` pages"""
        host = SysfsBuilder(self.root)
        host.hugepage_pool(page_kib, *(getattr(pool, name) for name in pool.__slots__))
        if self.contiguous_pages is not None:
            self.contiguous_pages -= added
        values = {"MemAvailable": self.meminfo()["MemAvailable"] - added * page_kib}
        if page_kib == self.default_page_kib():
            values.update(
                HugePages_Total=pool.nr,
                HugePages_Free=pool.free,
                HugePages_Rsvd=pool.resv,
                HugePages_Surp=pool.surplus,
            )
        text = self.read_text("/proc/meminfo") + "\n"
        for name, value in values.items():
            text = re.sub(r"(?m)^(%s: +)[0-9]+" % name, r"\g<1>%d" % value, text)
        host.write("/proc/meminfo", text, mode=0o444)


class RecordingLedger(qemuhook.Ledger):
    """
    env.ledger: a Ledger that records its writes, the lock included, as
    (operation, key or timeout). ``held`` is True while its lock is held: a
    fake connection must not be called then (the hook-lock rule, section 2).
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.writes = []
        self.held = False

    @contextlib.contextmanager
    def lock(self, timeout, check_cancel=None):
        self.writes.append(("lock", timeout))
        with super().lock(timeout, check_cancel):
            self.held = True
            try:
                yield
            finally:
                self.held = False

    def save(self, entry):
        self.writes.append(("save", qemuhook.entry_key(entry)))
        super().save(entry)

    def delete(self, key):
        self.writes.append(("delete", key))
        super().delete(key)


def _pool_io_seam(env):
    return SimKernel(env.root, trusted_uid=env.trusted_uid, euid=env.euid)


def _ledger_seam(env):
    return RecordingLedger(
        env.root,
        trusted_uid=env.trusted_uid,
        monotonic=env.monotonic,
        sleep=env.sleep,
        boottime=env.boottime,
        deny=env.hostfs.check_access if env.euid != 0 else None,
    )


ENV_SEAMS["pool_io"] = _pool_io_seam
ENV_SEAMS["ledger"] = _ledger_seam


def _reboot_huge_pages(builder, _now):
    """REBOOT_RULES: no huge page survives, so their memory is available again"""
    kernel = SimKernel(builder.root, trusted_uid=os.getuid())
    for page_kib in kernel.page_sizes():
        if kernel.read_pool(page_kib).nr:
            kernel.set_in_use(page_kib, 0, reserved=0)
            kernel.set_persistent(page_kib, 0)


REBOOT_RULES.append(_reboot_huge_pages)

# These raise qemuhook.HookTripwire: the hook cannot import hostfs
HOOK_DEFAULTS = {
    "PoolIO('/')": lambda _tmp_path: lambda: qemuhook.PoolIO("/"),
    "Ledger('/')": lambda _tmp_path: lambda: qemuhook.Ledger("/"),
    "hook logger": lambda _tmp_path: qemuhook.SyslogLog,
}
HOST_DEFAULTS += HOOK_DEFAULTS.items()


def _input_device(self, parent_hostpath, key_bits, bustype=0x0003):
    """
    SysfsBuilder.input_device(): an input device below ``parent_hostpath``
    with these key capabilities; usb_device() makes those of USB devices.
    Its numbers start where usb_device() never gets.
    """
    number = 100
    while os.path.lexists(self.local("/sys/class/input/input%d" % number)):
        number += 1
    devpath = "%s/input/input%d" % (parent_hostpath, number)
    self.write(devpath + "/capabilities/key", key_bits + "\n")
    self.write(devpath + "/id/bustype", "%04x\n" % bustype)
    self.symlink("/sys/class/input/input%d" % number, devpath)
    return devpath


def _bluetooth_adapter(self, hci, device_hostpath):
    """
    SysfsBuilder.bluetooth_adapter(): the adapter ``hci`` of the USB
    interface or PCI function ``device_hostpath``
    """
    devpath = "%s/bluetooth/%s" % (device_hostpath, hci)
    self.mkdir(devpath)
    self.symlink(devpath + "/device", device_hostpath)
    self.symlink("/sys/class/bluetooth/" + hci, devpath)
    return devpath


SysfsBuilder.input_device = _input_device
SysfsBuilder.bluetooth_adapter = _bluetooth_adapter


################################
# Slice S4: setup-iommu        #
################################

STEP_SAMPLES["kernel-args"] = {
    "kind": "kernel-args",
    "status": "applied",
    "add": ["intel_iommu=on"],
    "remove": [],
    "replaced": ["intel_iommu=off"],
    "before": {
        "entries": [
            {
                "id": "0123456789abcdef0123456789abcdef-6.18.1-300.fc45.x86_64",
                "kernel": "/boot/vmlinuz-6.18.1-300.fc45.x86_64",
                "args": ["root=UUID=5f1d0b8e", "ro", "intel_iommu=off"],
            }
        ],
        "default": "0",
        "cmdline": None,
        "grub": [],
        "seed": ["root=UUID=5f1d0b8e", "ro", "intel_iommu=off"],
    },
    "recovery": {
        "text": "If the computer does not start after the restart:",
        "inverse": [
            "grubby",
            "--update-kernel=ALL",
            "--remove-args=intel_iommu=on",
            "--args=intel_iommu=off",
        ],
    },
}


#################################################
# Slice S5: dracut, lsinitrd, the early binding #
#################################################

VFIO_DATADIR = os.path.join(utils.DATADIR, "bluevm", "vfio")
MODPROBE_CONF = "/etc/modprobe.d/bluevm-vfio.conf"
DRACUT_CONF = "/etc/dracut.conf.d/bluevm-vfio.conf"
# In the order in which modprobe takes the first of two files with one name
MODPROBE_DIRS = (
    "/etc/modprobe.d",
    "/run/modprobe.d",
    "/usr/local/lib/modprobe.d",
    "/usr/lib/modprobe.d",
)


def vfio_golden(name):
    """The bytes of a golden file: "modprobe.conf" or "dracut.conf" of the reference host"""
    with open(os.path.join(VFIO_DATADIR, name), "rb") as f:
        return f.read()


def _modprobe_config(builder, directories=MODPROBE_DIRS):
    """{host path: text} of the modprobe configuration files in ``directories``"""
    found = {}
    for directory in directories:
        local = os.path.join(builder.root, directory[1:])
        for name in sorted(os.listdir(local)) if os.path.isdir(local) else []:
            if name.endswith(".conf") and os.path.exists(os.path.join(local, name)):
                path = directory + "/" + name
                found[path] = _root_text(builder, path)
    return found


def _modprobe_texts(files):
    """The texts of the modprobe configuration among ``files`` that count, in modprobe's order"""
    found = {}
    for directory in MODPROBE_DIRS:
        for path in files:
            if os.path.dirname(path) == directory and path.endswith(".conf"):
                found.setdefault(os.path.basename(path), files[path])
    return [found[name] for name in sorted(found)]


def _cpio_match(pattern, name):
    """True when cpio extracts ``name`` for ``pattern``: "*" matches "/", a backslash quotes"""
    text = ""
    for part in re.findall(r"(?s)\\.|\[[^]]+\]|.", pattern):
        wild = {"*": ".*", "?": "."}.get(part)
        literal = re.escape(part[-1]) if part[0] != "[" or len(part) == 1 else part
        text += wild or literal
    return re.fullmatch("(?s)" + text, name) is not None


def _listed(mode, count, size, name):
    """A line of "cpio -tv" for a file of root; the size of a device is its two numbers"""
    return "%s %3d root     root     %8s Sep  9 00:00 %s\n" % (mode, count, size, name)


class FakeImage:
    """
    A fake initramfs image: JSON with the kernel version, the text of the
    configuration files, the paths of the modules below kernel/drivers and,
    when it has some, {path: target} of links. A file that is only listed
    can have its size in the place of the text. It holds NODES, or other
    devices as {path: numbers}. The images that SysfsBuilder.kernel() and
    rescue() write hold no configuration. An image that a killed cp cut off
    starts with CUT: lsinitrd still finds its files, but exits 2.
    """

    CUT = b"cut off: "
    PLAIN = (b"fake initramfs", b"fake rescue")
    HOST_MODULES = ("gpu/drm/amd/amdgpu/amdgpu.ko.xz", "gpu/drm/nouveau/nouveau.ko.xz")
    # vfio-pci and what it needs
    VFIO_MODULES = (
        "vfio/pci/vfio-pci-core.ko.xz",
        "vfio/pci/vfio-pci.ko.xz",
        "vfio/vfio.ko.xz",
        "iommu/iommufd/iommufd.ko.xz",
        "../virt/lib/irqbypass.ko.xz",
    )
    FORCED = "/etc/cmdline.d/20-force_drivers.conf"
    # What dracut makes in every image, except in a container
    NODES = {
        "/dev/console": "5,   1",
        "/dev/kmsg": "1,  11",
        "/dev/null": "1,   3",
        "/dev/random": "1,   8",
        "/dev/urandom": "1,   9",
    }

    def __init__(
        self, kver="", files=None, modules=HOST_MODULES, whole=True, links=None, nodes=None
    ):
        self.kver = kver
        self.files = dict(files or {})
        self.modules = list(modules)
        self.whole = whole
        self.links = dict(links or {})
        self.nodes = dict(self.NODES if nodes is None else nodes)

    def to_bytes(self):
        data = {"files": self.files, "kver": self.kver, "modules": self.modules}
        if self.links:
            data["links"] = self.links
        if self.nodes != self.NODES:
            data["nodes"] = self.nodes
        text = json.dumps(data, sort_keys=True, indent=1) + "\n"
        return (b"" if self.whole else self.CUT) + text.encode("ascii")

    @classmethod
    def parse(cls, data):
        """The FakeImage in the bytes ``data``, or None for a damaged image"""
        if data in cls.PLAIN:
            return cls()
        whole = not data.startswith(cls.CUT)
        try:
            found = json.loads(data[0 if whole else len(cls.CUT) :].decode("ascii"))
            links, nodes = found.get("links"), found.get("nodes")
            return cls(found["kver"], found["files"], found["modules"], whole, links, nodes)
        except (ValueError, KeyError, TypeError):
            return None

    @classmethod
    def read(cls, env, image):
        """The FakeImage at a host path; None for one that is damaged or missing"""
        try:
            with open(os.path.join(env.root, image.lstrip("/")), "rb") as f:
                return cls.parse(f.read())
        except FileNotFoundError:
            return None

    def has_module(self, name):
        return any(os.path.basename(path).split(".")[0] == name for path in self.modules)

    def loads_vfio(self):
        """True when vfio-pci starts from this image: without one of its modules it does not"""
        return set(self.VFIO_MODULES) <= set(self.modules)

    def listing(self):
        """What lsinitrd prints about all that it holds, and the directories above that"""
        top = "/usr/lib/modules/%s/kernel/drivers/" % self.kver
        sizes = {os.path.normpath(top + path): 40960 for path in self.modules}
        for path, text in self.files.items():
            sizes[path] = text if isinstance(text, int) else len(text.encode("utf-8"))
        found = {path[1:]: _listed("-rw-r--r--", 1, size, path[1:]) for path, size in sizes.items()}
        for path, target in self.links.items():
            name = "%s -> %s" % (path[1:], target)
            found[path[1:]] = _listed("lrwxrwxrwx", 1, len(target), name)
        for path in [*found, *(path[1:] for path in self.nodes)]:
            while path:
                path = os.path.dirname(path)
                found.setdefault(path or ".", _listed("drwxr-xr-x", 2, 0, path or "."))
        lines = [found[path] for path in sorted(found)]
        # Its "sort -k9" takes the time of a device for the name
        lines[1:1] = [
            _listed("crw-r--r--", 1, numbers, path[1:])
            for path, numbers in sorted(self.nodes.items())
        ]
        return "".join(lines)

    def extract(self, pattern):
        """What cpio prints for ``pattern``: the files that match, joined; nothing for a link"""
        names = [path for path in sorted(self.files) if _cpio_match(pattern, path[1:])]
        return "".join(self.files[path] for path in names)


class FakeDracut:
    """
    dracut --force <image> <kver>, version 111 of Fedora 45: the image is a
    FakeImage of the modprobe and dracut configuration in the fake root. An
    image that exists is written as <image>.tmp first and then renamed; a
    missing one is written under its own name. Every file gets the time of
    env.clock(). A good run ends with a freeze of /boot.

    script() gives what the coming calls do, one item per call, None for a
    good run. "before" fails before anything is written, because /var/tmp is
    full, "full" because /boot is full, "rename" leaves only the .tmp,
    "sync" fails without a word after the image was replaced. "item" and
    "module" exit 0 without the modprobe file or the module vfio-pci in the
    image; "noise" writes a line that means nothing. "timeout" is killed
    before it writes to /boot, "timeout-copy" while it does, and "killed" is
    that with SIGKILL.
    """

    MODES = (
        "before",
        "full",
        "rename",
        "sync",
        "item",
        "module",
        "noise",
        "timeout",
        "timeout-copy",
        "killed",
    )
    WORKDIR = "/var/tmp/dracut.dwO9tQp"
    # What the shell says about the program that a SIGTERM to all of them ended
    TERMINATED = {
        "timeout": '$DRACUT_INSTALL ${dracutsysrootdir:+-r "$dracutsysrootdir"} '
        '${initdir:+-D "$initdir"} ${loginstall:+-L "$loginstall"} ${_resolve_deps:+-l} '
        '${DRACUT_FIPS_MODE:+-f} "$@"',
        "timeout-copy": 'cp --reflink=auto "${DRACUT_TMPDIR}/initramfs.img" "$outfile"',
    }

    def __init__(self, env):
        self.env = env
        self.state = _FakeState(env, "dracut", {"modes": []})

    def script(self, *modes):
        unknown = [mode for mode in modes if mode is not None and mode not in self.MODES]
        assert not unknown, "FakeDracut.script(): unknown modes %s" % unknown
        self.state.save({"modes": list(modes)})

    def _next_mode(self):
        modes = self.state.load()["modes"]
        if not modes:
            return None
        self.state.save({"modes": modes[1:]})
        return modes[0]

    def _local(self, hostpath):
        return os.path.join(self.env.root, hostpath.lstrip("/"))

    def _write(self, hostpath, data):
        """Like cp: an existing file keeps its mode, a new one gets 0600"""
        local = self._local(hostpath)
        exists = os.path.exists(local)
        with open(local, "wb") as f:
            f.write(data)
        if not exists:
            os.chmod(local, 0o600)
        now = self.env.clock().timestamp()
        os.utime(local, (now, now))

    def _settings(self, name):
        """The words of every ``name``="..." and ``name``+="..." of the dracut configuration"""
        files = {}
        for directory in ("/etc/dracut.conf.d", "/usr/lib/dracut/dracut.conf.d"):
            local = self._local(directory)
            for conf in os.listdir(local) if os.path.isdir(local) else []:
                if conf.endswith(".conf"):
                    files.setdefault(conf, directory + "/" + conf)
        words = []
        for path in ["/etc/dracut.conf", *(files[conf] for conf in sorted(files))]:
            text = (_root_text(self.env, path) or "").replace("\\\n", "")
            for adds, value in re.findall(r"(?m)^%s(\+?)=[\"']?([^\"'\n]*)" % name, text):
                words = (words if adds else []) + value.split()
        return words

    def _omits(self, forced):
        """What dracut leaves out: omit_drivers without the words that force_drivers has too"""
        words = [word.replace("-", "_") for word in self._settings("omit_drivers")]
        pattern = "|".join(word for word in words if word not in forced)

        def omits(path):
            name = os.path.basename(path).split(".")[0].replace("-", "_")
            return bool(pattern) and re.fullmatch(pattern, name) is not None

        return omits

    def build(self, kver, mode=None):
        """(FakeImage, stderr) of the image that dracut makes for ``kver`` now"""
        files = _modprobe_config(self.env, ("/etc/modprobe.d", "/usr/lib/modprobe.d"))
        forced = self._settings("force_drivers")
        errors = ""
        install = "/usr/lib/dracut/dracut-install -D %s/initramfs" % self.WORKDIR
        failed = "dracut[E]: FAILED:  %s --kerneldir /usr/lib/modules/%s -m %%s\n" % (install, kver)
        for item in self._settings("install_items"):
            text = None if mode == "item" else _root_text(self.env, item)
            if text is None:
                files.pop(item, None)
                errors += "dracut-install: ERROR: installing '%s'\n" % item
                errors += "dracut[E]: FAILED: %s -a -f %s\n" % (install, item)
            else:
                files[item] = text
        if forced:
            names = [name.replace("-", "_") for name in forced]
            files[FakeImage.FORCED] = "".join("rd.driver.pre=%s\n" % name for name in names)
            known = FakeImage(modules=FakeImage.HOST_MODULES + FakeImage.VFIO_MODULES)
            for name in names:
                if not known.has_module(name.replace("_", "-")) and not known.has_module(name):
                    errors += "dracut-install: Failed to find module '%s'\n" % name
                    errors += failed % name
        modules = list(FakeImage.HOST_MODULES)
        softdep = any(re.search(r"(?m)^softdep .*vfio-pci", text) for text in files.values())
        if mode == "module":
            path = "/lib/modules/%s/kernel/drivers/vfio/pci/vfio-pci.ko.xz" % kver
            errors += "dracut-install: dracut_install '/usr%s' '%s' ERROR\n" % (path, path)
            errors += "dracut-install: dracut_install 'vfio_pci' ERROR\n"
            errors += "dracut-install: ERROR: installing 'vfio_pci'\n" + failed % "vfio_pci"
        elif "vfio-pci" in forced or softdep:
            modules += FakeImage.VFIO_MODULES
        omits = self._omits([name.replace("-", "_") for name in forced])
        return FakeImage(kver, files, [each for each in modules if not omits(each)]), errors

    def __call__(self, argv, input_bytes):
        if len(argv) != 4 or argv[1] != "--force":
            return command_result(argv, 1, "", "Unknown fake dracut call: %s\n" % argv[1:])
        image, kver = argv[2:]
        mode = self._next_mode()
        if not os.path.isdir(self._local("/usr/lib/modules/" + kver)):
            text = (
                "realpath: /lib/modules/%s: No such file or directory\n"
                "dracut[F]: Cannot find module directory \n"
                "dracut[F]: and --no-kernel was not specified\n" % kver
            )
            return command_result(argv, 1, "", text)
        exists = os.path.exists(self._local(image))
        target = image + ".tmp" if exists else image
        if mode == "before":
            text = "zstd: error 70 : Write error : cannot write block : No space left on device \n"
            return command_result(argv, 1, "", text + "dracut[F]: Creation of %s failed\n" % target)
        if mode in self.TERMINATED:
            ended = "Terminated".ljust(27) + self.TERMINATED[mode] + "\n"
            ended = command_result(argv, -signal.SIGTERM, "", ended)
        if mode == "timeout":
            raise hostrun.CommandTimeout(ended)
        found, errors = self.build(kver, mode)
        if mode in ("timeout-copy", "killed"):
            found.whole = False
            self._write(target, found.to_bytes())
            if mode == "timeout-copy":
                raise hostrun.CommandTimeout(ended)
            os.makedirs(self._local(self.WORKDIR), exist_ok=True)
            os.chmod(self._local("/var/tmp"), 0o1777)
            return command_result(argv, -signal.SIGKILL)
        if mode == "full":
            self._write(target, b"")
            os.unlink(self._local(target))
            text = "cp: error writing '%s': No space left on device\n" % target
            return command_result(argv, 1, "", text + "dracut[F]: Creation of %s failed\n" % target)
        self._write(target, found.to_bytes())
        if mode == "rename" and exists:
            os.unlink(self._local(image))
            text = "mv: cannot move '%s' to '%s': Input/output error\n" % (target, image)
            return command_result(argv, 1, "", text + "dracut[F]: Move of %s failed\n" % image)
        if exists:
            os.replace(self._local(target), self._local(image))
        if mode == "sync":
            return command_result(argv, 1)
        if mode == "noise":
            errors += "dracut[E]: No '/dev/log' or 'logger' included for syslog logging\n"
        self.env.filesystems.all_final()
        return command_result(argv, 0, "", errors)


class FakeLsinitrd:
    """
    lsinitrd -f <path> <image> and lsinitrd <image>, started in "/" like
    blueVM starts it, where it finds no version of dracut in the image. The
    path, without its first "/", is a pattern for cpio. One that matches no
    file in the image gives no output and exit 0. A normal user, who cannot
    read the 0600 images, and a damaged image get exit 2 with -f, 6 for the
    listing; a missing image gives 1. For the listing cpio reads the image
    eight times and complains each time.
    """

    RULE = "=" * 72 + "\n"
    # The microcode comes before the image that dracut compresses
    EARLY = "".join(
        _listed(*each)
        for each in (
            ("drwxr-xr-x", 2, 0, "."),
            ("-rw-r--r--", 1, 2, "early_cpio"),
            ("drwxr-xr-x", 2, 0, "kernel"),
            ("drwxr-xr-x", 2, 0, "kernel/x86"),
            ("drwxr-xr-x", 2, 0, "kernel/x86/microcode"),
            ("-rw-r--r--", 1, 128644, "kernel/x86/microcode/AuthenticAMD.bin"),
        )
    )
    DRACUT_MODULES = (
        "nss-softokn bash systemd fips fips-crypto-policies systemd-ask-password "
        "systemd-battery-check systemd-initrd systemd-journald systemd-modules-load "
        "systemd-pcrextend systemd-sysctl systemd-tmpfiles systemd-udevd i18n drm plymouth fs-lib "
        "kernel-modules kernel-modules-extra rootfs-block terminfo udev-rules dracut-systemd "
        "usrmount systemd-sysusers base shell-interpreter shutdown openssl"
    )
    USAGE = """\
Usage: lsinitrd [options] [<initramfs file> [<filename> [<filename> [...] ]]]
Usage: lsinitrd [options] -k <kernel version>

-h, --help                  print a help message and exit.
-s, --size                  sort the contents of the initramfs by size.
-m, --mod                   list modules.
-f, --file <filename>       print the contents of <filename>.
--unpack                    unpack the initramfs, instead of displaying the contents.
                            If optional filenames are given, will only unpack specified files,
                            else the whole image will be unpacked. Won't unpack anything from \
early cpio part.
--unpackearly               unpack the early microcode part of the initramfs.
                            Same as --unpack, but only unpack files from early cpio part.
-v, --verbose               unpack verbosely.
-k, --kver <kernel version> inspect the initramfs of <kernel version>.

"""

    def __init__(self, env):
        self.env = env

    def _errors(self, image, size, found):
        """(what is said once, what cpio says each time) about an image, both "" for a good one"""
        if self.env.euid != 0:
            denied = "/usr/bin/lsinitrd: line %d: %s: Permission denied\n"
            lines = [denied % (line, image) for line in (395, 439, 477)]
            return "".join(lines), "cpio: premature end of archive\n"
        if size == 0:
            return "", "cpio: premature end of archive\n"
        if found is None:
            # Like an image that ends in its microcode
            once = "cpio: premature end of file\nERROR: src/skipcpio/skipcpio.c:149:main(): fread\n"
            return once, "cpio: premature end of archive\n"
        return "", "" if found.whole else "cpio: premature end of file\n"

    def _listing(self, image, size, found):
        text = "Image: %s: %s\n%s" % (image, "166M" if size else "0", self.RULE)
        if size and self.env.euid == 0:
            text += "Early CPIO image\n" + self.RULE + self.EARLY + self.RULE
        text += "Version: \n\nArguments: \n"
        if found is None:
            return text + "dracut modules:\n" + self.RULE * 2 + "\ndracut cmdline:\n"
        text += "\ndracut modules:\n%s\n" % self.DRACUT_MODULES.replace(" ", "\n")
        text += self.RULE + found.listing() + self.RULE + "\ndracut cmdline:\n"
        return text + found.extract("etc/cmdline.d/*.conf")

    def __call__(self, argv, input_bytes):
        args = argv[1:]
        path = args[1] if len(args) == 3 and args[0] == "-f" else None
        if path is None and (len(args) != 1 or args[0].startswith("-")):
            return command_result(argv, 1, "", "Unknown fake lsinitrd call: %s\n" % args)
        image = args[-1]
        local = os.path.join(self.env.root, image.lstrip("/"))
        if not os.path.exists(local):
            return command_result(argv, 1, "", "%s does not exist\n\n%s" % (image, self.USAGE))
        size = os.path.getsize(local)
        found = FakeImage.read(self.env, image) if self.env.euid == 0 else None
        once, error = self._errors(image, size, found)
        if path is None:
            text = self._listing(image, size, found)
            return command_result(argv, 6 if error else 0, text, once + error * 8)
        text = found.extract(path.removeprefix("/")) if found is not None else ""
        return command_result(argv, 2 if error else 0, text, once + error)


SIMULATORS["dracut"] = FakeDracut
SIMULATORS["lsinitrd"] = FakeLsinitrd

_SAMPLE_KVER = SysfsBuilder.KERNELS[-1]
_SAMPLE_IMAGE = {
    "exists": True,
    "ftype": "file",
    "sha256": "1" * 64,
    "size": 173700000,
    "mode": 0o600,
    "uid": 0,
    "gid": 0,
    "context": "system_u:object_r:boot_t:s0",
}
STEP_SAMPLES["initramfs"] = {
    "kind": "initramfs",
    "status": "applied",
    "derived": True,
    "purpose": "configure",
    "config_created": True,
    "before_sha256": None,
    "after_sha256": "2" * 64,
    "others": [{"kver": SysfsBuilder.KERNELS[0], "sha256": "3" * 64}],
    "leftovers": [
        {
            "path": "/boot/initramfs-%s.img.tmp" % _SAMPLE_KVER,
            "size": 1048576,
            "mtime": 1766300000,
        }
    ],
    "kernels": [
        {
            "kver": _SAMPLE_KVER,
            "image": "/boot/initramfs-%s.img" % _SAMPLE_KVER,
            "status": "applied",
            "before": _SAMPLE_IMAGE,
            "after": dict(_SAMPLE_IMAGE, sha256="4" * 64),
            "backup": "initramfs/%s.img" % _SAMPLE_KVER,
            "pruned": False,
            "building": False,
            "regenerate": False,
            "output": None,
        }
    ],
}


def _leftover(self, kver, age_s, now, data=b"half an image"):
    """
    SysfsBuilder.leftover(): the temp image that an interrupted dracut run
    for ``kver`` left ``age_s`` seconds before ``now``
    """
    path = "/boot/initramfs-%s.img.tmp" % kver
    self.write(path, data, mode=0o600)
    mtime = now.timestamp() - age_s
    os.utime(self.local(path), (mtime, mtime))
    return path


def _running_kernel(self, kver):
    """SysfsBuilder.running_kernel(): what "uname -r" prints"""
    self.write("/proc/sys/kernel/osrelease", kver + "\n", mode=0o444)


def _booted_entry(builder):
    """
    The boot entry of the next start: the default one, or entry 0 when the
    default names none, as in GRUB. {} on a host without boot entries.
    """
    grubby = FakeGrubby(builder)
    entries = grubby.entries()
    index = max(grubby.default_index(entries), 0)
    return dict(entries[index]) if entries else {}


class DoesNotStart(AssertionError):
    """The chosen boot entry ends in emergency mode"""


def _next_boot(builder):
    """
    For SysfsBuilder._boot_state(): (text of /proc/cmdline, version of the
    running kernel) after the next start
    """
    entry = _booted_entry(builder)
    if not entry:
        kver = builder.default_kernel()
        return "BOOT_IMAGE=(hd0,gpt2)/vmlinuz-%s %s" % (kver, builder.BOOT_ARGS), kver
    args = [arg for arg in entry["options"].split() if not arg.startswith("$")]
    kver = entry["kver"]
    if kver.startswith("0-rescue-"):
        # The rescue kernel is a copy of another one and needs the modules
        # of that one: without them the start ends in emergency mode
        with open(builder.local("/boot" + entry["linux"]), "rb") as f:
            head = f.read()
        text = head[0x200 + int.from_bytes(head[0x20E:0x210], "little") :]
        kver = text.split(b" ")[0].decode()
        modules = "/usr/lib/modules/%s/modules.dep" % kver
        if not os.path.isfile(builder.local(modules)):
            raise DoesNotStart("The rescue entry needs " + modules)
    return " ".join(["BOOT_IMAGE=(hd0,gpt2)" + entry["linux"], *args]), kver


SysfsBuilder.leftover = _leftover
SysfsBuilder.running_kernel = _running_kernel


def _last_ids(files, args):
    """The devices that vfio-pci takes: the module uses only the last ids= that it gets"""
    values = []
    for text in _modprobe_texts(files):
        for line in text.splitlines():
            words = line.split()
            if words[:1] == ["options"] and words[1].replace("-", "_") == "vfio_pci":
                values += [word[len("ids=") :] for word in words[2:] if word.startswith("ids=")]
    for arg in args:
        name, _sep, value = arg.partition("=")
        if name.replace("-", "_") == "vfio_pci.ids":
            values.append(value)
    return set(values[-1].split(",")) if values else set()


def _loads_first(files):
    """True when the configuration ``files`` load vfio-pci before a host driver"""
    return any(re.search(r"(?m)^softdep .* pre: vfio-pci", text) for text in files.values())


# Class and vendor -> (driver, module) of the host. The USB controllers have
# a driver that is built into the kernel, so no configuration comes first.
_NATIVE_DRIVERS = {
    (0x0300, 0x10DE): ("nouveau", "nouveau"),
    (0x0300, 0x1002): ("amdgpu", "amdgpu"),
    (0x0403, 0x10DE): ("snd_hda_intel", "snd_hda_intel"),
    (0x0403, 0x1002): ("snd_hda_intel", "snd_hda_intel"),
    (0x0C80, 0x10DE): ("nvidia-gpu", "i2c_nvidia_gpu"),
}


def _find_devices(self):
    """SysfsBuilder.find_devices(): learn the PCI devices of a tree that another builder made"""
    for bdf in os.listdir(self.local("/sys/bus/pci/devices")):
        target = os.readlink(self.local("/sys/bus/pci/devices/" + bdf))
        self.devpaths[bdf] = os.path.normpath(os.path.join("/sys/bus/pci/devices", target))


def _unbind(builder, bdf):
    """Take ``bdf`` from its driver, whose DRM nodes and unused directories go"""
    devpath = builder.devpaths[bdf]
    if not os.path.lexists(builder.local(devpath + "/driver")):
        return
    driver = os.path.basename(os.readlink(builder.local(devpath + "/driver")))
    directory = "/sys/bus/pci/drivers/" + driver
    builder.remove(devpath + "/driver")
    builder.remove(directory + "/" + bdf)
    if not set(os.listdir(builder.local(directory))) - {"module"}:
        if os.path.lexists(builder.local(directory + "/module")):
            module = os.path.basename(os.readlink(builder.local(directory + "/module")))
            builder.remove("/sys/module/" + module)
        builder.remove(directory)
    drm = builder.local(devpath + "/drm")
    for node in os.listdir(drm) if os.path.isdir(drm) else []:
        for name in os.listdir(builder.local("/sys/class/drm")):
            if name == node or name.startswith(node + "-"):
                builder.remove("/sys/class/drm/" + name)
        builder.remove("/dev/dri/" + node)
    builder.remove(devpath + "/drm")


def _rebind(self, bdf, driver, module=None):
    """
    SysfsBuilder.rebind(): give the function ``bdf`` to another driver, or
    to none. nouveau brings DRM nodes and a connector without a monitor.
    """
    self.find_devices()
    devpath = self.devpaths[bdf]
    link = self.local(devpath + "/driver")
    if os.path.lexists(link) and os.path.basename(os.readlink(link)) == driver:
        return
    _unbind(self, bdf)
    if driver is None:
        return
    self.bind(bdf, driver, module)
    if driver == "nouveau":
        used = os.listdir(self.local("/sys/class/drm"))
        number = next(each for each in range(16) if "card%d" % each not in used)
        for node in ("card%d" % number, "renderD1%02d" % (28 + number)):
            self.mkdir(devpath + "/drm/" + node)
            self.symlink("/sys/class/drm/" + node, devpath + "/drm/" + node)
            self.write("/dev/dri/" + node, "", mode=0o660)
        self.drm_connector("card%d" % number, "DP-1", "disconnected", bdf)


SysfsBuilder.find_devices = _find_devices
SysfsBuilder.rebind = _rebind


def _reboot_drivers(builder, _now):
    """
    REBOOT_RULES: which driver gets each PCI function at the next start.
    vfio-pci takes the devices of the last ids= that it gets, first in the
    initramfs image, when the image loads it before the others, and again
    when the installed system loads the sound driver: so at a start with an
    image that knows nothing of it, the display function goes to the DRM
    driver of that image, and the others go to vfio-pci. Without IOMMU
    groups, or with vfio_pci in module_blacklist=, it takes nothing.
    """
    entry = _booted_entry(builder)
    if not entry:
        return
    args = entry["options"].split()
    initrd = (entry["initrd"].split() or [""])[0]
    image = FakeImage.read(builder, "/boot" + initrd) or FakeImage()
    blacklists = [arg.partition("=")[2] for arg in args if arg.startswith("module_blacklist=")]
    usable = os.path.isdir(builder.local("/sys/kernel/iommu_groups")) and os.listdir(
        builder.local("/sys/kernel/iommu_groups")
    )
    if blacklists and "vfio_pci" in blacklists[-1].split(","):
        usable = False
    forced = "rd.driver.pre=vfio_pci" in image.files.get(FakeImage.FORCED, "").splitlines()
    early, late = set(), set()
    if usable:
        files = _modprobe_config(builder)
        if image.loads_vfio() and (forced or _loads_first(image.files)):
            # Once loaded, the module keeps its ids, also when it got none
            early = late = _last_ids(image.files, args)
        elif _loads_first(files):
            late = _last_ids(files, args)
    for bdf, (vendor, device, pci_class, _group) in builder.pci_inventory().items():
        native = _NATIVE_DRIVERS.get((pci_class >> 8, vendor))
        ids = "%04x:%04x" % (vendor, device)
        in_image = native is not None and image.has_module(native[1])
        if ids in early or (ids in late and not in_image):
            if pci_class >> 8 not in (0x0C03, 0x0604):
                builder.rebind(bdf, "vfio-pci", "vfio_pci")
        elif native is not None:
            builder.rebind(bdf, *native)


REBOOT_RULES.append(_reboot_drivers)


def _configured_vfio(builder):
    """
    CONFIGURED_STATE: the host after setup-vfio and a restart: both files,
    every image but that of the rescue entry with the configuration, and
    the GPU on vfio-pci
    """
    builder.write(MODPROBE_CONF, vfio_golden("modprobe.conf"))
    builder.write(DRACUT_CONF, vfio_golden("dracut.conf"))
    for entry in FakeGrubby(builder).entries():
        if not entry["kver"].startswith("0-rescue-"):
            path = "/boot/initramfs-%s.img" % entry["kver"]
            mtime = os.lstat(builder.local(path)).st_mtime
            image, _errors = FakeDracut(builder).build(entry["kver"])
            builder.write(path, image.to_bytes(), mode=0o600)
            os.utime(builder.local(path), (mtime, mtime))
    for bdf in (builder.RTX, builder.RTX_AUDIO):
        builder.rebind(bdf, "vfio-pci", "vfio_pci")


CONFIGURED_STATE.append(_configured_vfio)


class _TreeCopies(FaultPlan):
    """
    Copies the fake root at each of ``points`` of a run, as a crash there
    would. A tree that an earlier point left too, down to the fake time, is
    not copied again.
    """

    def __init__(self, points):
        super().__init__(record=True)
        self.wanted = {point.key(): point for point in points}
        self.known = set()
        self.copies = []

    def hit(self, point, path, env):
        found = self.wanted.pop((point, path, self._counts.get((point, path), 0) + 1), None)
        if found is not None:
            time = [env.clock.next.isoformat(), env.boottime(), env.monotonic(), env.rand_hex.count]
            tree = json.dumps([tree_snapshot(env.root), time], sort_keys=True).encode("ascii")
            digest = hashlib.sha256(tree).digest()
            if digest not in self.known:
                self.known.add(digest)
                frozen = freeze(env)
                root = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
                os.rename(frozen, root)
                self.copies.append((found, root))
        super().hit(point, path, env)


def run_points(make, argv, wanted=hostcli.EXIT_OK):
    """The CrashPoints of a run of ``argv`` that ends with the exit status ``wanted``"""
    return _recorded_points(make, argv, wanted)


def crash_copies(make, argv, points):
    """
    (CrashPoint, fake root) for every different tree that a crash at one of
    ``points`` in a run of ``argv`` leaves, each root in a directory of its
    own. One run gives all the trees: the fakes make every run the same, so
    the tree at a point is what a crash there leaves.
    """
    env = make()
    env.faults = plan = _TreeCopies(points)
    for failure in {point.failure for point in points} - {None}:
        plan.at(*failure.arguments())
    run_cli(env, argv)
    assert not plan.wanted, "the run did not pass %s" % list(plan.wanted.values())
    shutil.rmtree(env.root)
    return plan.copies


class SinglePassMatrix(CrashMatrix):
    """A CrashMatrix that does not run the command once more for each crash"""

    def check_all(self, run, points):
        """check() for all of ``points``; returns the number of different trees"""
        make, argv = self._run(run)
        copies = crash_copies(make, argv, points)
        for point, root in copies:
            crash = _Crash(self, root, point)
            if run == "rollback":
                crash.check_rollback()
            else:
                getattr(crash, "check_" + point.window.replace("-", "_"))()
            shutil.rmtree(os.path.dirname(root))
        return len(copies)


################################
# Slice S7: the installed hook #
################################

HOOK_SOURCE = "virtinst/bluevm/qemuhook.py"
HOOK_DIRS = ("/etc/libvirt/hooks", "/etc/libvirt/hooks/qemu.d")
# sha256 of a hook copy -> its namespace: a crash matrix runs the same bytes
# thousands of times
_HOOK_COPIES = {}


def load_hook_copy(path):
    """
    The namespace of the hook copy at the local ``path``, never that of the
    imported module. Its HookTripwire counts as a violation of this test.
    """
    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    if digest not in _HOOK_COPIES:
        _HOOK_COPIES[digest] = runpy.run_path(path)
    namespace = _HOOK_COPIES[digest]
    if namespace.get("watched_by") is not _ACTIVE["patch"]:
        namespace["watched_by"] = _ACTIVE["patch"]
        watch_hook_namespace(namespace)
    return namespace


class FakeHook:
    """
    "/etc/libvirt/hooks/qemu.d/bluevm --self-test": the bytes that are
    installed in the fake root run on that root, so a damaged copy fails
    here as it would on a real host
    """

    def __init__(self, env):
        self.env = env

    def __call__(self, argv, _input_bytes):
        assert argv == [hostrun.HOOK_PATH, "--self-test"], argv
        out = io.StringIO()
        try:
            hook = load_hook_copy(os.path.join(self.env.root, argv[0][1:]))
            reader = hook["PoolIO"](self.env.root, trusted_uid=self.env.trusted_uid)
            code = hook["self_test"](reader, out)
        except Exception as e:
            return command_result(argv, 1, out.getvalue(), "%s: %s\n" % (type(e).__name__, e))
        return command_result(argv, code, out.getvalue())


SIMULATORS[os.path.basename(hostrun.HOOK_PATH)] = FakeHook


def _installed_hook(builder):
    """CONFIGURED_STATE: what install-hooks leaves in /etc/libvirt"""
    for path in HOOK_DIRS:
        builder.mkdir(path)
    builder.write(hostrun.HOOK_PATH, code_files()[HOOK_SOURCE], 0o755)


CONFIGURED_STATE.append(_installed_hook)

STEP_SAMPLES["hook"] = {
    "kind": "hook",
    "status": "applied",
    "path": hostrun.HOOK_PATH,
    "remove": False,
    "content_sha256": "0" * 64,
    "mode": 0o755,
    "marker": "# bluevm-hook-format:",
    "backup": None,
    "before": {"exists": False},
    "after": None,
}
STEP_SAMPLES["service-reload"] = {
    "kind": "service-reload",
    "status": "applied",
    "units": ["virtqemud.service", "libvirtd.service"],
    "reloaded": ["virtqemud.service"],
}


###############################
# Slice S9: the pkexec client #
###############################

# (exit status, stderr) of pkexec itself, as pkexec 127 of Fedora 45 gave
# them in the trial of 22 December 2026; stdout stayed empty
PKEXEC_ANSWERS = {
    "cancelled": (126, "Error executing command as another user: Request dismissed\n"),
    "wrong-password": (
        127,
        "Error executing command as another user: Not authorized\n\n"
        "This incident has been reported.\n",
    ),
    "no-agent": (
        127,
        "Error executing command as another user: No authentication agent found.\n",
    ),
    "refused-value": (
        127,
        "The value for environment variable LANGUAGE contains suspicious content\n\n"
        "This incident has been reported.\n",
    ),
    "missing-helper": (
        127,
        "Error accessing /usr/bin/bluevm-host: No such file or directory\n",
    ),
}


def user_env(env):
    """The HostEnv of a normal user on the fake host of ``env``, at the same time"""
    names = ("clock", "boottime", "disk_free", "selinux_access", "selinux_create")
    shared = {name: getattr(env, name) for name in names}
    return make_env(env.root, root=env.root, euid=1000, **shared)


class FakeSpawn:
    """
    The spawn of hostclient. bluevm-host runs in this process on the fake
    host of ``env``: as root behind pkexec, else as a normal user. ``calls``
    holds (argv, keyword arguments) of each call. The coming calls take
    their answer from ``answers`` instead, where None stands for a normal
    run: a key of PKEXEC_ANSWERS, (exit status, stdout, stderr) with texts
    or bytes, or an exception to raise.
    """

    def __init__(self, env=None, answers=()):
        self.env = env
        self.answers = list(answers)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            answer = self._bluevm_host(argv)
        elif isinstance(answer, str):
            code, stderr = PKEXEC_ANSWERS[answer]
            answer = (code, "", stderr)
        code, out, err = answer
        return subprocess.CompletedProcess(argv, code, self._bytes(out), self._bytes(err))

    @staticmethod
    def _bytes(output):
        return output.encode("utf-8") if isinstance(output, str) else output

    def _bluevm_host(self, argv):
        env = self.env
        if argv[0] == hostclient.PKEXEC:
            assert argv[1] == "--disable-internal-agent", argv
            argv = argv[2:]
        else:
            env = user_env(env)
        assert os.path.basename(argv[0]) == "bluevm-host", argv
        return run_cli(env, argv[1:])


def _apply_through_pkexec(_tmp_path):
    def call():
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("BLUEVM_DEV_PKEXEC", "1")
            hostclient.apply("remove-hooks", [], "sha256:" + "0" * 64)

    return call


HOST_DEFAULTS += [
    (
        "hostclient default_spawn",
        lambda _tmp_path: lambda: hostclient.default_spawn([hostclient.PKEXEC, "--version"]),
    ),
    ("hostclient preview", lambda _tmp_path: lambda: hostclient.preview("history", [])),
    ("hostclient apply", _apply_through_pkexec),
    (
        "hostclient helper_path of an installed blueVM",
        lambda _tmp_path: lambda: hostclient.helper_path(False, prefix="/usr"),
    ),
]


##############################################
# Slice S12: a host like the PC of the owner #
##############################################

B550_XML = os.path.join(utils.DATADIR, "testdriver", "bluevm-b550.xml")
# The drivers of that PC whose module has another name; pcieport has none
_B550_MODULES = {"xhci_hcd": "xhci_pci", "piix4_smbus": "i2c_piix4", "pcieport": None}


def b550_connect():
    """An env.connect() of its own on bluevm-b550.xml, which has no VM"""
    conn = utils.URIs.openconn(reference_uri().replace(REFERENCE_XML, B550_XML))
    return lambda: conn


def fedora_access(_scon, _tcon, _tclass, perms):
    """env.selinux_access of Fedora 45: no rule for libvirt's hooks, but a permissive domain"""
    denied = [perm for perm in perms if perm in ("execute", "execute_no_trans", "map")]
    return hostrun.AccessDecision(denied, permissive=True)


class B550(SysfsBuilder):
    """
    The reference PC as its owner runs it, see pc(). Real are the PCI
    functions, their drivers and the IOMMU groups, which bluevm-b550.xml
    lists, the kernel, the boot entries, the modes, the SSD that has
    Fedora, the ports and interfaces of the USB devices, and the programs
    that have the nodes of the graphics card open. Made up are the ids of
    the USB devices and the numbers of the DRM nodes.
    """

    KERNELS = ("7.2.11-300.fc45.x86_64",)
    IGPU = "0000:07:00.0"
    IGPU_AUDIO = "0000:07:00.1"
    NVME = "0000:04:00.0"
    # The SSD that Fedora does not use. It may hold data of the owner.
    OTHER_NVME = "0000:06:00.0"
    USB = "0000:07:00.3"
    CHIPSET_USB = "0000:02:00.0"
    NIC = "0000:05:00.0"
    MEMORY_KIB = 32201008
    GIB = 1 << 30
    DISK_FREE = {
        "/": (70 * GIB, 116 * GIB),
        "/boot": (14 * 10**8, 2 * 10**9),
        "/boot/efi": (GIB // 2, 600 << 20),
    }
    KEYBOARD_ID = (0xFFFE, 0x1001)
    # Its mouse has a keyboard interface as well
    MOUSE_ID = (0xFFFE, 0x1002)
    JOYSTICK_ID = (0xFFFE, 0x1003)
    # pid -> program: what has the nodes of the card open
    DESKTOP = {2210: "Xwayland", 2304: "gnome-software", 2511: "ptyxis", 2608: "loupe"}
    PACKAGE_DAEMON = 1450

    def pc(self, disks=("nvme0n1", "nvme1n1"), rescue=True):
        """
        Build the host as it is before blueVM changes anything. ``disks``:
        the names of Fedora's SSD and of the other one at this start; they
        are not stable. The real PC has a ``rescue`` entry.
        """
        self.write("/etc/machine-id", MACHINE_ID + "\n", mode=0o444)
        self.write("/etc/os-release", 'NAME="Fedora Linux"\nVERSION_ID=45\nID=fedora\n')
        self.symlink("/lib", "/usr/lib")
        self.cpu()
        self.interrupts()
        self.acpi_table("IVRS")
        self.grub_defaults()
        self.write("/etc/kernel/cmdline", self.BOOT_ARGS + " \n")
        self.mkdir("/etc/libvirt", 0o700)
        self.mkdir("/etc/modprobe.d")
        self.mkdir("/etc/dracut.conf.d")
        self.mkdir("/usr/local/lib")
        self.mkdir("/var/lib")
        self.mkdir("/var/log")
        self.mkdir("/var/tmp", 0o1777)
        self.mkdir("/dev/shm", 0o1777)
        for name in ("grubby", "dracut", "lsinitrd", "modprobe", "systemctl", "restorecon"):
            self.tool(name)
        for name in ("rpm", "virtqemud", "systemd-tmpfiles"):
            self.tool(name)
        self.rpm_lock_file()
        self._b550_devices()
        self._b550_disks(*disks)
        self.meminfo(self.MEMORY_KIB, 27 * 1048576)
        self.hugepage_pool(1048576)
        for kver in self.KERNELS:
            self.kernel(kver)
        if rescue:
            self.rescue()
        self.mkdir("/boot/efi", 0o700)
        self.mkdir("/boot/efi/EFI/fedora", 0o700)
        self.selinux("enforcing")
        self.secure_boot(True)
        self.write("/proc/1/comm", "systemd\n")
        self.write("/proc/1/environ", b"TERM=linux\0", mode=0o400)
        self.process(self.PACKAGE_DAEMON, "dnf5daemon-server", "/usr/bin/dnf5daemon-server")
        self._boot_state(FIXED_NOW - datetime.timedelta(hours=1))
        self._desktop()

    def _b550_devices(self):
        """The PCI tree of bluevm-b550.xml, and what the desktop needs of it"""
        nodes = {"amdgpu": ("card0", "renderD128"), "nouveau": ("card1", "renderD129")}
        for device in ET.parse(B550_XML).getroot().findall("device"):
            pci = device.find("capability[@type='pci']")
            if pci is None:
                continue
            path, driver = device.findtext("path"), device.findtext("driver/name")
            parent, bdf = path.split("/")[-2:]
            group = pci.find("iommuGroup")
            self.pci(
                bdf,
                int(pci.find("vendor").get("id"), 16),
                int(pci.find("product").get("id"), 16),
                int(pci.findtext("class"), 16),
                driver=driver,
                module=_B550_MODULES.get(driver, driver),
                boot_vga=driver == "amdgpu" if driver in nodes else None,
                group=None if group is None else int(group.get("number")),
                drm=nodes.get(driver, ()),
                parent=parent if parent in self.devpaths else None,
            )
            assert self.devpaths[bdf] == path
        self.write("/sys/kernel/iommu_groups/2/type", "identity\n")
        self.drm_connector("card0", "HDMI-A-1", "connected", self.IGPU)
        self.drm_connector("card1", "DP-1", "disconnected", self.RTX)
        keys = "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe"
        keyboard, mouse, other = (3, 1, 1, keys), (3, 1, 2, ""), (3, 0, 0, "")
        self.usb_device(self.CHIPSET_USB, "5", *self.KEYBOARD_ID, [keyboard, mouse, other])
        self.usb_device(self.CHIPSET_USB, "10", *self.JOYSTICK_ID, [other])
        self.usb_device(self.USB, "2", *self.MOUSE_ID, [keyboard, mouse, other])

    def _b550_disks(self, fedora, other):
        """Fedora on one SSD; the other one has a partition that Fedora does not know"""
        esp, boot, root = ["%sp%d" % (fedora, number) for number in (1, 2, 3)]
        self.block(fedora, self.NVME, (esp, boot, root), devnum="259:0")
        self.block(other, self.OTHER_NVME, (other + "p1",), devnum="259:4")
        self.block("zram0", None, devnum="251:0")
        for disk, name in ((fedora, "nvme-FEDORA_1"), (other, "nvme-OTHER_2")):
            self.symlink("/dev/disk/by-id/" + name, "/dev/" + disk)
            self.symlink("/dev/disk/by-id/%s-part1" % name, "/dev/%sp1" % disk)
        self.btrfs(self.ROOT_UUID, [root])
        vfat = "rw,fmask=0077,dmask=0077"
        self.mountinfo(
            [
                (60, 1, "0:30", "/root", "/", "btrfs", "/dev/" + root, "rw,subvol=/root"),
                (61, 60, "0:30", "/home", "/home", "btrfs", "/dev/" + root, "rw,subvol=/home"),
                (62, 60, "259:2", "/", "/boot", "ext4", "/dev/" + boot, "rw"),
                (63, 62, "259:1", "/", "/boot/efi", "vfat", "/dev/" + esp, vfat),
                (64, 60, "0:40", "/", "/dev/hugepages", "hugetlbfs", "hugetlbfs", "rw,pagesize=2M"),
            ]
        )
        self.mounts(
            [
                ("/dev/" + root, "/", "btrfs", "rw,subvol=/root"),
                ("/dev/" + root, "/home", "btrfs", "rw,subvol=/home"),
                ("/dev/" + boot, "/boot", "ext4", "rw"),
                ("/dev/" + esp, "/boot/efi", "vfat", vfat),
                ("hugetlbfs", "/dev/hugepages", "hugetlbfs", "rw,pagesize=2M"),
            ]
        )
        self.mkdir("/dev/hugepages")
        self.swaps([("/dev/zram0", "partition", 8388604)])

    def process(self, pid, comm, exe=None, opened=()):
        """A process of the host, with the files ``opened``; its links are texts, as in procfs"""
        self.write("/proc/%d/comm" % pid, comm + "\n")
        links = [("exe", exe)] if exe else []
        links += [("fd/%d" % number, path) for number, path in enumerate(opened)]
        for name, target in links:
            local = self.local("/proc/%d/%s" % (pid, name))
            self._parents("/proc/%d/%s" % (pid, name))
            if os.path.lexists(local):
                os.unlink(local)
            os.symlink(target, local)

    def _desktop(self):
        """The programs of the desktop open the nodes of every card that has some"""
        for pid, name in self.DESKTOP.items():
            self.remove("/proc/%d" % pid)
            nodes = sorted(os.listdir(self.local("/dev/dri")))
            cards = [node for node in nodes if self._node_owner(node) == self.RTX]
            self.process(pid, name, opened=["/dev/dri/" + node for node in cards])

    def _node_owner(self, node):
        link = os.readlink(self.local("/sys/class/drm/" + node))
        return re.findall(r"[0-9a-f]{4}(?::[0-9a-f]{2}){2}\.[0-7]", link)[-1]

    def pci_inventory(self):
        """Without the two functions that have no IOMMU group; no driver changes there"""
        inventory = {}
        for bdf, devpath in sorted(self.devpaths.items()):
            link = self.local(devpath + "/iommu_group")
            if os.path.lexists(link):
                names = ("vendor", "device", "class")
                values = [int(_root_text(self, devpath + "/" + name), 16) for name in names]
                inventory[bdf] = (*values, int(os.path.basename(os.readlink(link))))
        return inventory

    def simulate_reboot(self, now):
        super().simulate_reboot(now)
        self._blacklist()
        self._desktop()

    def _blacklist(self):
        """
        No module of module_blacklist= gets a device. REBOOT_RULES only know
        what vfio_pci there means.
        """
        args = _root_text(self, "/proc/cmdline").split()
        values = [arg.partition("=")[2] for arg in args if arg.startswith("module_blacklist=")]
        names = values[-1].split(",") if values else []
        for bdf, devpath in list(self.devpaths.items()):
            link = self.local(devpath + "/driver/module")
            if os.path.lexists(link) and os.path.basename(os.readlink(link)) in names:
                self.rebind(bdf, None)

    def dnf_kernel(self, kver):
        """
        What "dnf upgrade" does with a new kernel: the boot entry of
        kernel-install and an image that dracut builds with the
        configuration of the host. Of four kernels the oldest goes
        (installonly_limit=3), never the running one or the rescue entry.
        """
        self.simulate_kernel_update(kver)
        image, _errors = FakeDracut(self.env).build(kver)
        path = "/boot/initramfs-%s.img" % kver
        mtime = os.lstat(self.local("/boot/vmlinuz-" + kver)).st_mtime
        self.write(path, image.to_bytes(), mode=0o600)
        os.utime(self.local(path), (mtime, mtime))
        running = _root_text(self, "/proc/sys/kernel/osrelease").strip()
        kernels = [entry["kver"] for entry in FakeGrubby(self).entries()]
        kernels = [each for each in kernels if not each.startswith("0-rescue-")]
        for old in list(reversed(kernels))[: max(0, len(kernels) - 3)]:
            if old != running:
                self.remove_kernel(old)

    def remove_kernel(self, kver):
        """What the removal of a kernel package takes away"""
        for path in (
            "/boot/vmlinuz-" + kver,
            "/boot/initramfs-%s.img" % kver,
            "/boot/loader/entries/%s-%s.conf" % (MACHINE_ID, kver),
            "/usr/lib/modules/" + kver,
        ):
            self.remove(path)


def b550_env(path, **kwargs):
    """
    make_env() with what only the PC of the owner has: its SELinux policy,
    its free disk space and its libvirt; ``path``/root is a B550 host
    """
    kwargs.setdefault("selinux_access", fedora_access)
    kwargs.setdefault("disk_free", FakeDiskFree(B550.DISK_FREE))
    return make_env(path, **kwargs)


####################################
# Slice L1: the shared memory file #
####################################

HOST_DEFAULTS += [
    ("lgshm local_ids", lambda _tmp_path: lambda: lgshm.local_ids((None, None))),
    ("lgshm owner_name", lambda _tmp_path: lambda: lgshm.owner_name(0)),
]


#######################################
# Slice L2a: the Looking Glass client #
#######################################

HOST_DEFAULTS += [
    ("lookingglass find_client", lambda _tmp_path: lambda: lookingglass.find_client({})),
    (
        "lookingglass popen",
        lambda _tmp_path: lambda: lookingglass.probe_client("/usr/bin/looking-glass-client"),
    ),
]

# The options keep the start of Python short
_LOOKING_GLASS_CLIENT = """#!%s -IS
import os
import signal
import sys
import time

if sys.argv[1:] == ["--help"]:
    with open(__file__ + ".answer", "rb") as f:
        os.write(2, f.read())
    sys.exit(%d)
%s
"""


def looking_glass_client(folder, answer, start="", status=255):
    """
    Write a stand-in for the Looking Glass client into ``folder`` and return
    its path. For --help it prints the bytes ``answer`` to stderr and ends
    with ``status``. With other arguments it runs the Python code ``start``,
    which has os, signal, sys and time. The answer is in a file beside it,
    <path>.answer, so a test can change it and leave the program as it is.
    """
    path = os.path.join(str(folder), "looking-glass-client")
    os.makedirs(str(folder), exist_ok=True)
    with open(path + ".answer", "wb") as f:
        f.write(answer)
    with open(path, "w", encoding="utf-8") as f:
        f.write(_LOOKING_GLASS_CLIENT % (sys.executable, status, start))
    os.chmod(path, 0o755)
    return path


class RecordingPopen:
    """
    A popen that starts real processes and records them: ``calls`` has the
    (argv, keyword arguments) of each one, ``processes`` its Popen. A
    fixture calls end() after the test, so that a failed one leaves nothing
    behind.
    """

    def __init__(self):
        self.calls = []
        self.processes = []
        # A test can replace subprocess.Popen by this object
        self._popen = subprocess.Popen

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        process = self._popen(argv, **kwargs)
        self.processes.append(process)
        return process

    def end(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
        for process in self.processes:
            process.wait(10)


#################################
# Slice L3: setup-looking-glass #
#################################


class SharedMemory:
    """
    /dev/shm/looking-glass on the fake host of ``env``. What a file of the
    test cannot have, an SELinux label and an ACL, is in the state, together
    with the time of the last change of the file: that says that it still is
    the same one, also in a copy of the fake root. Any other file has the
    label that Fedora gave to one of root, and no ACL.
    """

    PATH = "/dev/shm/looking-glass"
    LABEL = "unconfined_u:object_r:user_tmp_t:s0"
    # The time of the last change of a file from put()
    MTIME = SysfsBuilder.KERNEL_MTIME

    def __init__(self, env):
        self.root = env.root
        self.local = os.path.join(env.root, self.PATH[1:])
        self.state = _FakeState(env, "shm", {"label": self.LABEL, "acl": None, "mtime": None})

    def _load(self):
        data = self.state.load()
        changed = os.lstat(self.local).st_mtime_ns
        return data if data["mtime"] == changed else dict(self.state.default, mtime=changed)

    def set(self, **values):
        """Give the file that is there another ``label`` or ``acl``, None for none"""
        self.state.save(dict(self._load(), **values))

    def attribute(self, name):
        if name == "system.posix_acl_access":
            return self._load()["acl"]
        assert name == "security.selinux", name
        enabled = os.path.exists(os.path.join(self.root, "sys/fs/selinux/enforce"))
        return self._load()["label"] if enabled else None

    def put(self, content=b"", mode=0o644, **values):
        """A file that somebody else made earlier; ``values`` as for set()"""
        self.state.save(self.state.default)
        if os.path.lexists(self.local):
            os.unlink(self.local)
        with open(self.local, "wb") as f:
            f.write(content)
        os.chmod(self.local, mode)
        os.utime(self.local, (self.MTIME, self.MTIME))
        self.set(**values)

    def grow(self, size):
        """What QEMU does at the start of a VM; the label stays"""
        st = os.lstat(self.local)
        os.truncate(self.local, size)
        os.utime(self.local, ns=(st.st_atime_ns, st.st_mtime_ns))


class FakeTmpfiles:
    """
    "systemd-tmpfiles --create FILE" for the file of blueVM as root, with the
    answers of systemd 262 in the trial on Fedora 45. It knows the lines f and
    t about SharedMemory; anything else is an error of the test. As the real
    one, it runs the good lines beside a wrong one, f before t.
    """

    # The types that the policy of the fake host has for such a file
    TYPES = ("svirt_image_t", "svirt_tmpfs_t", "tmpfs_t", "user_tmp_t")

    def __init__(self, env):
        self.env = env
        self.shm = SharedMemory(env)

    def _line(self, fields):
        """What the line with these ``fields`` does, or ValueError with what is wrong"""
        if len(fields) < 2:
            raise ValueError("Syntax error.")
        kind, path, mode, user, group, _age = (fields + ["-"] * 4)[:6]
        assert path == SharedMemory.PATH, fields
        if kind == "t":
            name, label = fields[6].split("=", 1)
            assert name == "security.selinux", fields
            return kind, label
        assert kind == "f", fields
        found = self.env.nss.user_by_name(user), self.env.nss.group(group)
        for name, value, entry in (("user", user, found[0]), ("group", group, found[1])):
            if entry is None:
                unknown = (name, value, name)
                raise ValueError("Failed to resolve %s '%s': Unknown %s" % unknown)
        if not re.fullmatch("[0-7]+", mode):
            raise ValueError("Invalid mode '%s'." % mode)
        return kind, (int(mode, 8), found[0][0], found[1][0])

    def _make(self, mode, uid, gid):
        """The line f"""
        local = self.shm.local
        if not os.path.lexists(local):
            os.close(os.open(local, os.O_CREAT | os.O_EXCL, 0o600))
        elif not stat.S_ISREG(os.lstat(local).st_mode):
            return "%s exists and is not a regular file.\n" % SharedMemory.PATH
        os.chown(local, uid, gid)
        os.chmod(local, mode)
        return ""

    def _set_label(self, label):
        """The line t, also for what the line f left alone"""
        if not os.path.lexists(self.shm.local):
            return ""
        if label.split(":")[2] not in self.TYPES:
            text = (
                "Failed to set extended attribute security.selinux=%s on '%s': Invalid argument\n"
            )
            return text % (label, SharedMemory.PATH)
        self.shm.set(label=label)
        return ""

    def __call__(self, argv, _input_bytes):
        assert argv[1:] == ["--create", hostrun.TMPFILES_CONF], argv
        text = _root_text(self.env, argv[2])
        if text is None:
            error = "Failed to read '%s': No such file or directory\n" % argv[2]
            return command_result(argv, 1, "", error)
        lines, wrong = {}, ""
        for number, line in enumerate(text.splitlines(), 1):
            if line and not line.startswith("#"):
                try:
                    kind, values = self._line(line.split())
                    lines[kind] = values
                except ValueError as e:
                    wrong += "%s:%d: %s\n" % (argv[2], number, e)
        failed = self._make(*lines["f"]) if "f" in lines else ""
        failed += self._set_label(lines["t"]) if "t" in lines else ""
        return command_result(argv, 65 if wrong else 73 if failed else 0, "", wrong + failed)


SIMULATORS["systemd-tmpfiles"] = FakeTmpfiles

STEP_SAMPLES["shared-memory"] = {
    "kind": "shared-memory",
    "status": "applied",
    "derived": True,
    "before": {"exists": False},
    "after": {
        "exists": True,
        "ftype": "file",
        "mode": 0o660,
        "uid": 107,
        "gid": 10,
        "size": 0,
        "label": "system_u:object_r:svirt_image_t:s0",
        "links": 1,
        "acl": False,
    },
}


def _reboot_shared_memory(builder, _now):
    """REBOOT_RULES: /dev/shm is empty, and systemd runs the lines of blueVM when they are there"""
    if not os.path.isdir(builder.local("/dev/shm")):
        return
    for name in os.listdir(builder.local("/dev/shm")):
        builder.remove("/dev/shm/" + name)
    if os.path.exists(builder.local(hostrun.TMPFILES_CONF)):
        env = types.SimpleNamespace(root=builder.root, nss=getattr(builder.env, "nss", FakeNSS()))
        FakeTmpfiles(env)(["systemd-tmpfiles", "--create", hostrun.TMPFILES_CONF], None)


REBOOT_RULES.append(_reboot_shared_memory)
