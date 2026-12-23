# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The commands "hugepages status", "alloc", "free" and "free --stale" and the
checks "hugetlbfs" and "hugepages-capacity" (sections 4.2 and 6.4 of
docs/rancangan/FASE4-BLUEVM-HOST.md) on fake hosts: SimKernel plays the huge
page pools, and the ledgers are files below the fake root.

Every run here also proves the hook-lock rule of section 2: a call to
libvirt, a question or a line of output while the ledger lock is held is a
violation, and that fails the test.
"""

import builtins
import errno
import fcntl
import fractions
import functools
import io
import itertools
import os
import re
import signal
import stat
import string
import types
from unittest import mock

import libvirt
import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import SimulatedCrash
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostcheck, hostcli, hostrun, hugepagecmd, plan, qemuhook, txn
from virtinst.bluevm.qemuhook import HookError

GIB = 1048576
# The huge pages of the fake hosts, and the big ones
SIZE = 2048
GIB_PAGE = 1048576
# The pages of 24 and 16 GiB, the two profiles
DEFAULT_PAGES = 12288
BALANCED_PAGES = 8192
MANUAL = "manual-2048"

UUID = "00000000-1111-2222-3333-444444444444"
OTHER = "00000000-1111-2222-3333-555555555555"
THIRD = "00000000-1111-2222-3333-666666666666"
FOURTH = "00000000-1111-2222-3333-777777777777"

DEFAULT = ("alloc", "--profile", "default")
BALANCED = ("alloc", "--profile", "balanced")
STALE = ("free", "--stale")
UNDO = "Undo: 'sudo bluevm-host hugepages free', or a restart of the computer."
IN_PROGRESS = (
    "'allocating' and 'releasing' mean that the operation is in progress right now or was "
    "interrupted; the next huge page operation finishes an interrupted one."
)
NEEDED = (
    "left alone, because a VM that is starting may need these pages; run the command again when "
    "it runs."
)
RESTART_LIBVIRT = (
    "libvirt looks for mounted hugetlbfs file systems only when it starts: when no VM is "
    "starting, run 'sudo systemctl restart virtqemud.service', or restart the computer."
)


###########
# Helpers #
###########


class _Stream(io.StringIO):
    """An output stream of a run; output under the ledger lock is a violation"""

    def __init__(self, host):
        super().__init__()
        self._host = host

    def write(self, text):
        self._host.outside_the_lock("output %r" % text)
        return super().write(text)


class _Terminal:
    """stdin: ``answer`` comes after ``work``, what happens while the user thinks"""

    def __init__(self, host, answer, work):
        self._host = host
        self._answer = answer
        self._work = work

    def readline(self):
        self._host.outside_the_lock("a question")
        self._work()
        return self._answer + "\n"


class FakeDomain:
    """A VM of FakeLibvirt; ``error`` is raised when its XML is asked for"""

    def __init__(self, uuid, name, active=False, xml=None, error=None):
        self.uuid = uuid
        self.vm_name = name
        self.active = active
        self.xml = xml
        self.error = error

    def UUIDString(self):
        return self.uuid

    def name(self):
        return self.vm_name

    def XMLDesc(self, flags):
        assert flags == libvirt.VIR_DOMAIN_XML_INACTIVE
        if self.error is not None:
            raise self.error
        return domain_xml(self.uuid) if self.xml is None else self.xml


class FakeLibvirt:
    """
    env.connect() and the connection it returns, with the VMs ``domains``.
    ``calls`` has "connect" and the flags of each listAllDomains().
    ``error``, (number, exception), is raised by the calls after that
    number of calls. ``then`` is called once, right after the answer which
    VMs run.
    """

    def __init__(self, host):
        self._host = host
        self.domains = []
        self.calls = []
        self.error = None
        self.then = None

    def _called(self, what):
        self._host.outside_the_lock("libvirt call %s" % what)
        self.calls.append(what)
        if self.error is not None and len(self.calls) > self.error[0]:
            raise self.error[1]

    def connect(self):
        self._called("connect")
        return self

    def listAllDomains(self, flags):
        assert flags in (0, libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE)
        self._called(flags)
        found = [domain for domain in self.domains if domain.active or not flags]
        if flags and self.then is not None:
            then, self.then = self.then, None
            then()
        return found


class Host:
    """
    A fake host with ``total`` and ``available`` KiB of memory, an empty
    pool of 2 MiB pages and a hugetlbfs, and the runs of "bluevm-host
    hugepages" on it
    """

    def __init__(self, tmp_path, total=32 * GIB, available=28 * GIB, **kwargs):
        self.libvirt = FakeLibvirt(self)
        self.clock = fakes.FakeBoottime()
        self._waiting = None
        seams = {"connect": self.libvirt.connect, "sleep": self._sleep, "boottime": self.clock}
        self.env = fakes.make_env(tmp_path, **dict(seams, **kwargs))
        self.io = self.env.pool_io
        self.ledger = self.env.ledger
        self.log = fakes.ListLog()
        self.builder = fakes.SysfsBuilder(self.env.root, self.env)
        self.builder.mkdir(qemuhook.RUN_DIR)
        self.builder.mkdir(qemuhook.LEDGER_DIR, 0o700)
        self.builder.meminfo(total, available)
        self.builder.hugepage_pool(SIZE)
        self.mount("pagesize=2M")

    # The proof of the hook-lock rule

    def outside_the_lock(self, what):
        if self.ledger.held:
            fakes.record_violation("hook-lock", what)

    # Runs

    def run(self, *argv, debug=False, **kwargs):
        """(exit status, stdout, stderr) of "bluevm-host hugepages ``argv``" """
        streams = types.SimpleNamespace(StringIO=lambda: _Stream(self))
        argv = ["--debug"] * debug + ["hugepages"] + list(argv)
        with mock.patch.object(fakes, "io", streams):
            return fakes.run_cli(self.env, argv, **kwargs)

    def read(self, *argv):
        """run() of something that must change nothing, not even take the lock"""
        self.forget()
        streams = types.SimpleNamespace(StringIO=lambda: _Stream(self))
        with mock.patch.object(fakes, "io", streams):
            return fakes.assert_read_only(self.env, ["hugepages"] + list(argv))

    def json(self, *argv, read=False):
        """The JSON object of a run with --json"""
        code, out, _err = (self.read if read else self.run)(*argv, "--json")
        objects = fakes.json_objects(out)
        assert [obj["exit"] for obj in objects] == [code]
        return objects[0]

    def plan(self, *argv):
        """The plan of a dry run, as JSON"""
        return self.json(*argv, "--dry-run", read=True)["plan"]

    def answer(self, answer, work=lambda: None):
        """A terminal whose user answers with ``answer``, after ``work``"""
        self.env.isatty = lambda: True
        self.env.stdin = _Terminal(self, answer, work)

    # Others on the host

    def busy(self, work=None, leaves=True):
        """
        Another process holds the ledger lock. When the next command waits
        for it, it lets go and ``work`` happens; without ``work``, or when it
        does not ``leaves``, it never lets go.
        """
        path = self.builder.local(qemuhook.LOCK_PATH)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._waiting = (fd, work, leaves)

    def _sleep(self, seconds):
        self.env.monotonic.sleep(seconds)
        fd, work, leaves = self._waiting or (None, None, False)
        if work is None:
            return
        self._waiting = (fd, None, False)
        if leaves:
            self.leave()
        work()

    def leave(self):
        """End busy()"""
        os.close(self._waiting[0])
        self._waiting = None

    def prepare(self, uuid=UUID, gib=24):
        """What the hook does before a VM with ``gib`` GiB starts"""
        domain = qemuhook.parse_domain(domain_xml(uuid, gib))
        return qemuhook.prepare_pages(domain, self.io, self._hook_ledger(), self.log)

    def started(self, uuid=UUID):
        qemuhook.mark_started(uuid, self._hook_ledger(), self.log)

    def release(self, uuid=UUID):
        return qemuhook.release_pages(uuid, self.io, self._hook_ledger(), self.log)

    def _hook_ledger(self):
        """The Ledger of a hook, a process of its own"""
        return fakes.ENV_SEAMS["ledger"](self.env)

    # Its state

    def mount(self, *options, where="/dev/hugepages"):
        """Mount one hugetlbfs for each of ``options``, and nothing else"""
        entries = []
        for index, option in enumerate(options):
            place = where + (str(index) if index else "")
            entries.append(("hugetlbfs", place, "hugetlbfs", "rw,relatime,%s" % option))
        self.builder.mounts([("proc", "/proc", "proc", "rw")] + entries)

    def pool(self, page_kib=SIZE):
        """(persistent, free, surplus) of a pool"""
        pool = self.io.read_pool(page_kib)
        return pool.persistent, pool.free, pool.surplus

    def available(self):
        return self.io.meminfo()["MemAvailable"]

    def save(self, *entries):
        """Write ledgers, as if an earlier operation had"""
        ledger = self._hook_ledger()
        for item in entries:
            ledger.save(item)

    def ledger_file(self, key, text):
        """A ledger file with ``text``"""
        self.builder.write("%s/%s.json" % (qemuhook.LEDGER_DIR, key), text, 0o600)

    def states(self):
        """{key: state} of the valid ledgers"""
        files = self.ledger.files()
        return {item.key: item.entry["state"] for item in files if item.status == "valid"}

    def writes(self):
        """What the runs wrote to the pools, without the reads"""
        return [item[2] if item[0] == "set" else item[0] for item in self.io.writes]

    def forget(self):
        """Start with empty lists of writes"""
        self.io.writes.clear()
        self.ledger.writes.clear()


def domain_xml(uuid=UUID, gib=24, marker=True, backing="<hugepages/>", extra=""):
    """The XML of a VM with blueVM's metadata"""
    metadata = "<metadata><bluevm:vm xmlns:bluevm='%s' version='1'/></metadata>"
    return (
        "<domain type='test'><name>vm-%s</name><uuid>%s</uuid>%s"
        "<memory unit='KiB'>%d</memory>%s<vcpu>2</vcpu><memoryBacking>%s</memoryBacking>"
        "<os><type>hvm</type></os><devices/></domain>"
        % (
            uuid[-4:],
            uuid,
            metadata % qemuhook.BLUEVM_XMLNS if marker else "",
            gib * GIB,
            extra,
            backing,
        )
    )


def entry(uuid=UUID, **kwargs):
    """The ledger entry of a VM that added 100 pages to an empty pool"""
    values = {
        "format": 1,
        "kind": "vm",
        "uuid": uuid,
        "page_kib": SIZE,
        "needed": 100,
        "added": 100,
        "persistent_before": 0,
        "target": 100,
        "pool_at_release": None,
        "state": "running",
        "created": 900.0,
        "updated": 900.0,
    }
    return dict(values, **kwargs)


def manual_entry(**kwargs):
    values = entry(kind="manual", state="allocated")
    del values["uuid"]
    return dict(values, **kwargs)


def _error(code):
    """A libvirt.libvirtError with ``code``"""
    error = libvirt.libvirtError("injected \x1b libvirt error")
    error.err = (code, 0, "injected", 0, "", None, None, 0, 0)
    return error


def _crash(*_args):
    raise SimulatedCrash("the process died here")


@pytest.fixture(name="host")
def _host_fixture(tmp_path):
    return Host(tmp_path)


def test_bluevm_hugepagecmd_lock_rule_guard(host):
    # The guard of these tests notices each kind of breach
    streams = _Stream(host)
    with host.ledger.lock(1):
        for breach in (
            host.libvirt.connect,
            lambda: host.libvirt.listAllDomains(0),
            lambda: streams.write("text"),
            _Terminal(host, "y", lambda: None).readline,
        ):
            with fakes.expect_violations("hook-lock"):
                breach()


#########
# Texts #
#########


def _fields(text):
    """The fields of a text for the % operator, which has nothing but %(name)s"""
    assert "%" not in re.sub(r"%\(\w+\)s", "", text), text
    return set(re.findall(r"%\((\w+)\)s", text))


def test_bluevm_hugepagecmd_hook_texts(monkeypatch):
    texts = {code: text() for code, text in hugepagecmd.HOOK_CODE_TEXT.items()}
    # Both say the same, here what is wrong and what to do are one text
    wanted = {}
    for code, parts in qemuhook.MESSAGES.items():
        template = " ".join(part for part in parts if part)
        names = {field for _text, field, _spec, _conv in string.Formatter().parse(template)}
        names -= {None}
        assert _fields(texts[code]) == names
        wanted[code] = template.format(**{name: "%%(%s)s" % name for name in names})
    assert texts == wanted
    # Memory that ran out is not memory in small pieces
    for code in ("alloc-failed", "manual-alloc-failed"):
        assert "The free memory is too fragmented" in texts[code]
    for code in ("alloc-no-memory", "manual-alloc-no-memory"):
        assert "The memory ran out" in texts[code]
    error = HookError("vm-starting", size=2048)
    assert hugepagecmd.hook_error_text(error) == (
        "A VM that uses huge pages of 2048 KiB is starting and may need the reserved pages. Try "
        "again when it runs."
    )
    # Translated when it is shown, not when the module was imported
    monkeypatch.setattr(builtins, "_", lambda text: text.replace("A VM", "Eine VM"), raising=False)
    assert hugepagecmd.hook_error_text(error).startswith("Eine VM that uses huge pages of 2048")


def test_bluevm_hugepagecmd_libvirt_advice():
    # A reload of virtqemud does not make libvirt see a new mount
    text = hugepagecmd.HOOK_CODE_TEXT["no-hugetlbfs-mount"]() % {"size": GIB_PAGE}
    assert "pagesize=1048576K" in text
    assert "when no VM is starting, restart virtqemud or the computer" in text
    assert "reload" not in text


@pytest.mark.parametrize(
    ("kib", "text"),
    [
        (4, "4 KiB"),
        (64, "64 KiB"),
        (2048, "2 MiB"),
        (524288, "512 MiB"),
        (GIB - 1, "1023 MiB"),
        (GIB, "1 GiB"),
        # Rounded down, and a number without a fraction is exact
        (GIB + 1, "1.0 GiB"),
        (28 * GIB + GIB // 2 - 1, "28.4 GiB"),
        (28 * GIB + GIB // 2, "28.5 GiB"),
        # The PC of the owner
        (32201008, "30.7 GiB"),
        (32 * GIB, "32 GiB"),
    ],
)
def test_bluevm_hugepagecmd_size_text(kib, text):
    assert getattr(hugepagecmd, "_size_text")(kib) == text


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0 s"),
        (59, "59 s"),
        (60, "1 min"),
        (3599, "59 min"),
        (3600, "1 h 0 min"),
        (90061, "25 h 1 min"),
    ],
)
def test_bluevm_hugepagecmd_age_text(seconds, text):
    assert getattr(hugepagecmd, "_age_text")(seconds) == text


##############
# The parser #
##############


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["stat"],
        ["status", "--dry-run"],
        ["status", "--yes"],
        ["alloc"],
        ["alloc", "--page-size", "2M"],
        ["alloc", "--profile", "default", "--gib", "8"],
        ["alloc", "--profile", "huge"],
        ["alloc", "--prof", "default"],
        ["alloc", "--gib", "0"],
        ["alloc", "--gib", "4097"],
        ["alloc", "--gib", "1.5"],
        ["alloc", "--gib", "8", "--page-size", "4K"],
        ["alloc", "--gib", "8", "--stale"],
        ["alloc", "--gib", "8", "--connect", "test:///default"],
        ["free", "--gib", "8"],
        ["free", "--sta"],
        ["free", "--stale", "--connect", "test:///default"],
        ["free", UUID],
        ["free", "--expect-plan", "sha256:12"],
    ],
)
def test_bluevm_hugepagecmd_usage(host, argv):
    code, out, err = host.read(*argv)
    assert code == hostcli.EXIT_USAGE
    assert out == ""
    assert err.startswith("usage: bluevm-host ")
    assert not host.libvirt.calls


@pytest.mark.parametrize("action", [[], ["status"], ["alloc"], ["free"]])
def test_bluevm_hugepagecmd_help(host, action):
    code, out, err = host.read(*action, "--help")
    assert (code, err) == (0, "")
    assert out.startswith("usage: bluevm-host hugepages")
    for option in ("--dry-run", "--yes", "--expect-plan"):
        assert (option in out) == (action in (["alloc"], ["free"]))


##########
# status #
##########

STATUS_HEAD = """\
Memory: 32 GiB, 28 GiB available

PAGE SIZE        PAGES  FREE  RESERVED  SURPLUS  PERSISTENT  OVERCOMMIT
2 MiB (default)  0      0     0         0        0           0

hugetlbfs: /dev/hugepages (2 MiB)
"""


def test_bluevm_hugepagecmd_status(host):
    code, out, err = host.read("status")
    assert (code, err) == (0, "")
    assert out == STATUS_HEAD + "\nblueVM has added no huge pages.\n"
    # Nobody to ask libvirt about
    assert not host.libvirt.calls


def test_bluevm_hugepagecmd_status_unprivileged(tmp_path):
    host = Host(tmp_path, euid=1000)
    code, out, err = host.read("status")
    assert (code, err) == (0, "")
    assert out == STATUS_HEAD + "\nNeeds root to check: which pages blueVM added.\n"
    assert host.json("status", read=True) == {
        "format": 1,
        "tool": "bluevm-host",
        "version": mock.ANY,
        "command": "hugepages",
        "privileged": False,
        "dry_run": False,
        "memory": {"total_kib": 32 * GIB, "available_kib": 28 * GIB},
        "default_page_kib": SIZE,
        "pools": [
            {
                "page_kib": SIZE,
                "nr": 0,
                "free": 0,
                "resv": 0,
                "surplus": 0,
                "persistent": 0,
                "overcommit": 0,
            }
        ],
        "mounts": [{"path": "/dev/hugepages", "page_kib": SIZE}],
        "ledgers": None,
        "notes": ["Needs root to check: which pages blueVM added."],
        "complete_view": False,
        "exit": 0,
    }
    assert not host.libvirt.calls


def test_bluevm_hugepagecmd_status_mount_without_size(host):
    # Its pages are of the default size
    host.mount("seclabel")
    assert "\nhugetlbfs: /dev/hugepages (2 MiB)\n" in host.read("status")[1]
    mounts = host.json("status", read=True)["mounts"]
    assert mounts == [{"path": "/dev/hugepages", "page_kib": SIZE}]


def _many_ledgers(host):
    """Two pools, and a ledger file of each kind"""
    host.builder.hugepage_pool(SIZE, 700, 300, 20, 60, 5)
    host.builder.hugepage_pool(GIB_PAGE, 2, 2)
    host.mount("pagesize=2M", "pagesize=1024M,mode=700")
    host.clock.set(5000.0)
    host.save(
        entry(needed=400, added=300, created=1400.0),
        entry(OTHER, page_kib=GIB_PAGE, needed=2, added=1, state="starting", created=4999.5),
        manual_entry(state="releasing", pool_at_release=100, created=4900.0),
    )
    host.ledger_file(THIRD, '{"format": 2, "new": true}\n')
    host.ledger_file("notes\x1b[31m", "hello\n")
    host.libvirt.domains = [
        FakeDomain(UUID, "win11"),
        FakeDomain(FOURTH, "not in a ledger"),
    ]


def test_bluevm_hugepagecmd_status_ledgers(host):
    _many_ledgers(host)
    code, out, err = host.read("status")
    assert (code, err) == (0, "")
    directory = qemuhook.LEDGER_DIR
    assert out.split("\n") == [
        "Memory: 32 GiB, 28 GiB available",
        "",
        "PAGE SIZE        PAGES  FREE  RESERVED  SURPLUS  PERSISTENT  OVERCOMMIT",
        "2 MiB (default)  700    300   20        60       640         5",
        "1 GiB            2      2     0         0        2           0",
        "",
        "hugetlbfs: /dev/hugepages (2 MiB), /dev/hugepages1 (1 GiB)",
        "",
        "%-49s  PAGE SIZE  NEEDED  ADDED  STATE      AGE" % "ADDED BY",
        "VM 'win11' (%s)  2 MiB      400     300    running    1 h 0 min" % UUID,
        "%-49s  1 GiB      2       1      starting   0 s" % ("VM " + OTHER),
        "%-49s  2 MiB      100     100    releasing  1 min" % "'bluevm-host hugepages alloc'",
        "%s/%s.json is foreign, made by a newer blueVM (ledger format 2): ignored, not removed"
        % (directory, THIRD),
        "%s/notes\\x1b[31m.json is corrupt (not the name of a ledger): ignored, not removed"
        % directory,
        "",
        IN_PROGRESS,
        "'running' is what the hook recorded at the start. If the VM does not run any more, 'sudo "
        "bluevm-host hugepages free --stale' returns its pages.",
        "",
    ]
    # Read without the lock, and libvirt was asked for the names once
    assert host.libvirt.calls == ["connect", 0]


def test_bluevm_hugepagecmd_status_ledgers_json(host):
    _many_ledgers(host)
    obj = host.json("status", read=True)
    assert obj["complete_view"] is True
    assert [pool["page_kib"] for pool in obj["pools"]] == [SIZE, GIB_PAGE]
    assert obj["pools"][0] == {
        "page_kib": SIZE,
        "nr": 700,
        "free": 300,
        "resv": 20,
        "surplus": 60,
        "persistent": 640,
        "overcommit": 5,
    }
    assert obj["mounts"] == [
        {"path": "/dev/hugepages", "page_kib": SIZE},
        {"path": "/dev/hugepages1", "page_kib": GIB_PAGE},
    ]
    valid = {"status": "valid"}
    assert obj["ledgers"] == [
        dict(
            valid,
            key=UUID,
            kind="vm",
            uuid=UUID,
            name="win11",
            page_kib=SIZE,
            needed=400,
            added=300,
            state="running",
            age_seconds=3600,
        ),
        dict(
            valid,
            key=OTHER,
            kind="vm",
            uuid=OTHER,
            name=None,
            page_kib=GIB_PAGE,
            needed=2,
            added=1,
            state="starting",
            age_seconds=0,
        ),
        {"key": THIRD, "status": "foreign", "reason": "ledger format 2"},
        dict(
            valid,
            key=MANUAL,
            kind="manual",
            uuid=None,
            name=None,
            page_kib=SIZE,
            needed=100,
            added=100,
            state="releasing",
            age_seconds=100,
        ),
        {"key": "notes\x1b[31m", "status": "corrupt", "reason": "not the name of a ledger"},
    ]
    assert len(obj["notes"]) == 2


def test_bluevm_hugepagecmd_status_vm_name(host):
    # A VM name cannot forge a line or a colour
    host.save(entry())
    host.libvirt.domains = [FakeDomain(UUID, "win\n[OK] \x1b[31m")]
    _code, out, _err = host.read("status")
    assert "\nVM 'win\\x0a[OK] \\x1b[31m' (%s)  2 MiB" % UUID in out


@pytest.mark.parametrize(
    ("calls", "error", "reason"),
    [
        (0, ConnectionRefusedError("no daemon"), "no daemon"),
        (1, _error(libvirt.VIR_ERR_RPC), "injected \\x1b libvirt error"),
        (0, OSError(), "OSError"),
    ],
)
def test_bluevm_hugepagecmd_status_without_libvirt(host, calls, error, reason):
    host.save(entry())
    host.libvirt.domains = [FakeDomain(UUID, "win11")]
    host.libvirt.error = (calls, error)
    code, out, err = host.read("status")
    assert (code, err) == (0, "")
    assert "\nVM %s  2 MiB" % UUID in out
    assert "win11" not in out
    assert "\nlibvirt does not tell the names of the VMs: %s\n" % reason in out
    assert len(host.libvirt.calls) == calls + 1


@pytest.mark.parametrize("nth", [1, 2])
def test_bluevm_hugepagecmd_status_timeout(tmp_path, nth):
    # connect() or the query never returns: the UUID, and no further call
    deadline = _Deadline(nth)
    host = Host(tmp_path, call_with_deadline=deadline)
    host.save(entry())
    host.libvirt.domains = [FakeDomain(UUID, "win11")]
    obj = host.json("status", read=True)
    assert obj["exit"] == 0
    assert [item["name"] for item in obj["ledgers"]] == [None]
    assert obj["notes"][0] == (
        "libvirt does not tell the names of the VMs: libvirt did not answer within %d s."
        % hostrun.LIBVIRT_DEADLINE_SECONDS
    )
    assert deadline.calls == [hostrun.LIBVIRT_DEADLINE_SECONDS] * nth


class _Deadline:
    """env.call_with_deadline() whose ``nth`` call times out"""

    def __init__(self, nth):
        self.nth = nth
        self.calls = []

    def __call__(self, fn, seconds):
        self.calls.append(seconds)
        if len(self.calls) == self.nth:
            raise hostrun.LibvirtTimeout("libvirt did not answer within %s s." % seconds)
        return fn()


def _no_huge_pages(host):
    """A kernel without CONFIG_HUGETLBFS"""
    pools = "/sys/kernel/mm/hugepages"
    for name in os.listdir(host.builder.local("%s/hugepages-2048kB" % pools)):
        host.builder.remove("%s/hugepages-2048kB/%s" % (pools, name))
    host.builder.remove("%s/hugepages-2048kB" % pools)
    host.builder.write("/proc/meminfo", "MemTotal: %d kB\nMemAvailable: %d kB\n" % (32 * GIB, GIB))
    host.builder.mounts([])


def test_bluevm_hugepagecmd_status_no_huge_pages(host):
    _no_huge_pages(host)
    code, out, _err = host.read("status")
    assert code == 0
    assert out == (
        "Memory: 32 GiB, 1 GiB available\n\n"
        "The kernel that runs now does not support huge pages.\n\n"
        "No hugetlbfs is mounted.\n\nblueVM has added no huge pages.\n"
    )
    obj = host.json("status", read=True)
    assert (obj["default_page_kib"], obj["pools"], obj["mounts"]) == (None, [], [])


#########
# alloc #
#########


def _codes(plan_obj):
    return [refusal["code"] for refusal in plan_obj["refusals"]]


def test_bluevm_hugepagecmd_alloc_dry_run(host):
    code, out, err = host.read(*DEFAULT, "--dry-run")
    assert (code, err) == (0, "")
    digest = host.plan(*DEFAULT)["digest"]
    assert out == (
        "bluevm-host will make these changes:\n\n"
        "  Reserve 12288 pages of 2 MiB (24 GiB) now; the host keeps about 3.5 GiB available "
        "(minimum 2 GiB)\n"
        "%s\nPlan: %s\n" % (UNDO, digest)
    )
    plan_obj = host.plan(*DEFAULT)
    assert plan_obj["operation"] == "hugepages-alloc"
    assert plan_obj["changes"] == [
        {
            "id": "hugepages:manual-2048",
            "kind": "hugepages",
            "action": "reserve",
            "target": MANUAL,
            "params": {"page_kib": SIZE, "pages": DEFAULT_PAGES},
            "summary": mock.ANY,
            "diff": "",
            "details": [],
        }
    ]
    assert plan_obj["refusals"] == plan_obj["warnings"] == []
    assert plan_obj["complete_view"] is True
    assert plan_obj["reboot_required"] is False
    # What was asked for is the intent, however it was said
    assert host.plan("alloc", "--gib", "24")["digest"] == digest
    assert host.plan(*DEFAULT, "--page-size", "2M")["digest"] == digest
    assert host.plan("alloc", "--gib", "23")["digest"] != digest
    assert host.plan(*BALANCED)["changes"][0]["params"]["pages"] == BALANCED_PAGES
    assert not host.libvirt.calls


def test_bluevm_hugepagecmd_alloc(host):
    host.answer("y")
    code, out, err = host.run(*DEFAULT)
    assert (code, err) == (0, "")
    assert out.endswith(
        "Apply these changes? [y/N] Reserved 12288 pages of 2 MiB. 'sudo bluevm-host hugepages "
        "free' or a restart of the computer returns them.\n"
    )
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.available() == 4 * GIB
    # The ledger first, then the pool, then the ledger again
    assert host.writes() == [DEFAULT_PAGES]
    timeout = qemuhook.LOCK_TIMEOUT_SECONDS
    assert host.ledger.writes == [("lock", timeout), ("save", MANUAL), ("save", MANUAL)]
    wanted = manual_entry(needed=DEFAULT_PAGES, added=DEFAULT_PAGES, target=DEFAULT_PAGES)
    assert host.ledger.load(MANUAL) == dict(wanted, created=1000.0, updated=1000.0)
    assert not host.libvirt.calls
    # A VM with the default profile finds them
    assert host.prepare()["added"] == 0
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)


def test_bluevm_hugepagecmd_alloc_write_ahead(host, monkeypatch):
    # The ledger says what is coming before the first page is there
    seen = []
    write = host.io.set_persistent
    monkeypatch.setattr(
        host.io,
        "set_persistent",
        lambda *args: (seen.append((host.ledger.load(MANUAL), host.pool())), write(*args)),
    )
    assert host.run(*BALANCED, "-y")[0] == 0
    assert len(seen) == 1
    ledger, pool = seen[0]
    assert pool == (0, 0, 0)
    assert (ledger["state"], ledger["added"]) == ("allocating", BALANCED_PAGES)
    assert (ledger["persistent_before"], ledger["target"]) == (0, BALANCED_PAGES)
    assert host.states() == {MANUAL: "allocated"}


@pytest.mark.parametrize("selinux", ["enforcing", "disabled"])
def test_bluevm_hugepagecmd_alloc_run_dir(host, selinux):
    # The tmpfiles entry makes /run/bluevm at boot. Without it the command
    # does, once, and gives it the label of the policy (section 7.10).
    host.builder.selinux(selinux)
    host.builder.tool("restorecon")
    for directory in (qemuhook.LEDGER_DIR, qemuhook.RUN_DIR):
        os.rmdir(host.builder.local(directory))
    for _again in range(2):
        assert host.run(*BALANCED, "-y")[0] == 0
        assert host.run("free", "-y")[0] == 0
    calls = [["/usr/bin/restorecon", "/run/bluevm"]] if selinux == "enforcing" else []
    assert host.env.runner.calls == calls
    for directory, mode in ((qemuhook.RUN_DIR, 0o755), (qemuhook.LEDGER_DIR, 0o700)):
        assert stat.S_IMODE(os.stat(host.builder.local(directory)).st_mode) == mode


def test_bluevm_hugepagecmd_alloc_json(host):
    obj = host.json(*BALANCED, "-y")
    assert obj["result"] == {
        "state": "applied",
        "txid": None,
        "messages": [
            "Reserved 8192 pages of 2 MiB. 'sudo bluevm-host hugepages free' or a restart of the "
            "computer returns them."
        ],
        "manual_steps": [],
    }
    assert (obj["command"], obj["dry_run"], obj["exit"]) == ("hugepages", False, 0)
    assert _codes(obj["plan"]) == []


@pytest.mark.parametrize("action", [DEFAULT, ("free",), STALE])
def test_bluevm_hugepagecmd_not_confirmed(host, action):
    # A user who says no, no terminal, and --json without --yes
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    before = host.states()
    host.answer("n")
    code, out, err = host.run(*action)
    assert (code, err) == (hostcli.EXIT_NOT_CONFIRMED, "Nothing was changed.\n")
    assert out.endswith("Apply these changes? [y/N] ")
    host.env.isatty = lambda: False
    code, _out, err = host.run(*action)
    assert code == hostcli.EXIT_NOT_CONFIRMED
    assert err.startswith("Refusing to change the host without confirmation")
    obj = host.json(*action)
    assert (obj["exit"], obj["result"]) == (hostcli.EXIT_NOT_CONFIRMED, None)
    assert obj["error"]["code"] == "not-confirmed"
    assert host.pool() == (200, 200, 0)
    assert host.states() == before
    assert not host.io.writes
    assert not host.ledger.writes


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (("alloc", "--profile", "default", "-y"), "alloc --profile default"),
        (("alloc", "--gib", "8", "--page-size", "2M"), "alloc --gib 8 --page-size 2M"),
        (("free", "--yes"), "free"),
        (("free", "--stale"), "free --stale"),
    ],
)
def test_bluevm_hugepagecmd_needs_root(tmp_path, argv, command):
    host = Host(tmp_path, euid=1000)
    code, out, err = host.read(*argv)
    assert code == hostcli.EXIT_NEEDS_ROOT
    assert out.startswith("bluevm-host will make these changes:")
    assert err == "Needs root: run 'sudo bluevm-host hugepages %s'.\n" % command
    assert not host.libvirt.calls


@pytest.mark.parametrize("action", [DEFAULT, ("free",), STALE])
def test_bluevm_hugepagecmd_same_digest(tmp_path, action):
    # The GUI shows the plan of a user and applies it as root
    digests = []
    for euid in (1000, 0):
        host = Host(tmp_path / str(euid), euid=euid)
        host.builder.hugepage_pool(SIZE, 300, 300)
        root = Host(tmp_path / str(euid)) if euid else host
        if action != DEFAULT:
            root.builder.hugepage_pool(SIZE, 300, 300)
            root.save(entry(), manual_entry(persistent_before=100, target=200))
        plan_obj = host.plan(*action)
        assert plan_obj["complete_view"] == (euid == 0)
        assert plan_obj["refusals"] == []
        assert len(plan_obj["changes"]) == 1
        # Whose pages that are, only root knows
        assert bool(plan_obj["changes"][0]["details"]) == (euid == 0 and action != DEFAULT)
        unknown = [note for note in plan_obj["notes"] if note.startswith("Needs root to check: ")]
        assert bool(unknown) == (euid != 0)
        digests.append(plan_obj["digest"])
    assert digests[0] == digests[1]
    # A wrong one changes nothing
    code, _out, err = host.run(*action, "-y", "--expect-plan", "sha256:" + "0" * 64)
    assert code == hostcli.EXIT_PLAN_CHANGED
    assert err.startswith("The plan changed: it is %s now" % digests[0])
    assert host.pool() == (300, 300, 0)
    assert host.run(*action, "-y", "--expect-plan", digests[0])[0] == 0
    assert host.pool() != (300, 300, 0)


# --profile, --gib of the VM, MemTotal, MemAvailable; the refusal and
# whether the host keeps less than recommended
MEMORY = [
    ("default", 24, 32 * GIB, 28 * GIB, None, False),
    # The host must keep 4 GiB of its memory, and QEMU needs 512 MiB
    ("default", 24, 28 * GIB + GIB // 2, 28 * GIB, None, True),
    ("default", 24, 28 * GIB + GIB // 2 - 1, 28 * GIB, "host-too-small", True),
    # 2 GiB must stay available
    ("default", 24, 32 * GIB, 26 * GIB + GIB // 2, None, False),
    ("default", 24, 32 * GIB, 26 * GIB + GIB // 2 - 1, "low-memory", False),
    # 6 GiB are recommended
    ("default", 24, 30 * GIB + GIB // 2, 28 * GIB, None, False),
    ("default", 24, 30 * GIB + GIB // 2 - 1, 28 * GIB, None, True),
    # The PC of the owner, and one whose graphics take a little more
    ("default", 24, 32201008, 28 * GIB, None, False),
    ("default", 24, 30 * GIB, 28 * GIB, None, True),
    ("default", 24, 32201008, 26 * GIB, "low-memory", False),
    ("balanced", 16, 32201008, 26 * GIB, None, False),
    ("balanced", 16, 32 * GIB, 18 * GIB + GIB // 2, None, False),
    ("balanced", 16, 32 * GIB, 18 * GIB + GIB // 2 - 1, "low-memory", False),
    ("balanced", 16, 20 * GIB + GIB // 2, 20 * GIB, None, True),
    ("balanced", 16, 20 * GIB + GIB // 2 - 1, 20 * GIB, "host-too-small", True),
    ("balanced", 16, 22 * GIB + GIB // 2, 20 * GIB, None, False),
    ("balanced", 16, 22 * GIB + GIB // 2 - 1, 20 * GIB, None, True),
]


@pytest.mark.parametrize(("profile", "gib", "total", "available", "refusal", "warned"), MEMORY)
def test_bluevm_hugepagecmd_memory(tmp_path, profile, gib, total, available, refusal, warned):
    host = Host(tmp_path, total, available)
    obj = host.json("alloc", "--profile", profile, "--dry-run", read=True)
    assert _codes(obj["plan"]) == ([refusal] if refusal else [])
    assert bool(obj["plan"]["warnings"]) == warned
    assert obj["exit"] == (hostcli.EXIT_REFUSED if refusal else 0)
    # Check 11 knows it before anybody tries
    result = _capacity(host, None)[0]
    line = "%s profile (%d GiB): " % (profile.capitalize(), gib)
    (text, *more) = [item for item in result.detail.split("\n") if item.startswith(line)]
    if refusal:
        assert text.startswith(line + "a start would be refused now (%s). " % refusal)
        assert not more
    else:
        assert text.startswith(line + "fits; ")
        assert len(more) == warned
    assert result.status == "warning" or not (refusal or warned)
    # Both are what the hook says when a VM of that size starts
    if refusal:
        with pytest.raises(HookError) as excinfo:
            host.prepare(gib=gib)
        assert excinfo.value.code == refusal
        assert host.run("alloc", "--profile", profile, "-y")[0] == hostcli.EXIT_REFUSED
        assert host.pool() == (0, 0, 0)
    else:
        assert host.run("alloc", "--profile", profile, "-y")[0] == 0
        assert host.run("free", "-y")[0] == 0
        assert host.available() == available
        assert host.prepare(gib=gib)["added"] == gib * 512


@pytest.mark.parametrize(
    ("total", "wish", "advice"),
    [
        (28 * GIB, ("--profile", "default"), "Reserve less, for example with --profile balanced."),
        (21 * GIB, ("--gib", "17"), "Reserve less, for example with --profile balanced."),
        (
            20 * GIB + GIB // 2,
            ("--gib", "17"),
            "Reserve less, for example with --profile balanced.",
        ),
        # The balanced profile itself is too much: the largest size that fits
        (20 * GIB + GIB // 2 - 1, ("--gib", "17"), "Reserve at most 15 GiB on this computer."),
        (20 * GIB, ("--profile", "balanced"), "Reserve at most 15 GiB on this computer."),
        (6 * GIB, ("--gib", "3"), "Reserve at most 1 GiB on this computer."),
        (
            5 * GIB,
            ("--gib", "1"),
            "This computer has too little memory to reserve huge pages for a VM.",
        ),
        (
            4 * GIB,
            ("--gib", "1"),
            "This computer has too little memory to reserve huge pages for a VM.",
        ),
    ],
)
def test_bluevm_hugepagecmd_alloc_too_small_advice(tmp_path, total, wish, advice):
    """The advice names a size that the next try accepts"""
    host = Host(tmp_path, total, total)
    code, out, _err = host.read("alloc", *wish, "--dry-run")
    assert code == hostcli.EXIT_REFUSED
    assert "Refused (host-too-small): " in out
    assert "    How to fix: %s\n" % advice in out
    found = re.search(r"at most (\d+) GiB on", advice)
    most = int(found.group(1)) if found else 16
    if "too little" not in advice:
        assert host.read("alloc", "--gib", str(most), "--dry-run")[0] == 0
    if found:
        assert host.read("alloc", "--gib", str(most + 1), "--dry-run")[0] == hostcli.EXIT_REFUSED


def test_bluevm_hugepagecmd_alloc_memory_texts(tmp_path):
    host = Host(tmp_path, 28 * GIB, 20 * GIB)
    undo = (
        "Nothing was changed. About these changes:\n"
        "  Undo: 'sudo bluevm-host hugepages free', or a restart of the computer.\n"
    )
    assert host.read(*DEFAULT, "--dry-run")[:2] == (
        hostcli.EXIT_REFUSED,
        "bluevm-host cannot make these changes:\n\n"
        "  Refused (host-too-small): 24 GiB of huge pages plus about 512 MiB for QEMU are needed; "
        "the host has 28 GiB of memory and must keep 4 GiB.\n"
        "    How to fix: Reserve less, for example with --profile balanced.\n" + undo,
    )
    host.builder.meminfo(30 * GIB, 26 * GIB)
    assert host.read(*DEFAULT, "--dry-run")[:2] == (
        hostcli.EXIT_REFUSED,
        "bluevm-host cannot make these changes:\n\n"
        "  Refused (low-memory): 24 GiB of free memory for 12288 pages of 2 MiB plus about 512 MiB "
        "for QEMU are needed; the host has 26 GiB available and must keep 2 GiB.\n"
        "    How to fix: Close applications, reserve less, or run the command right after a "
        "restart of the computer.\n" + undo,
    )
    # Only what the pool lacks has to come out of the free memory
    host.builder.hugepage_pool(SIZE, 1024, 1024)
    host.builder.meminfo(30 * GIB, 24 * GIB)
    out = host.read(*DEFAULT, "--dry-run")[1]
    assert "(low-memory): 22 GiB of free memory for 11264 pages of 2 MiB plus about" in out
    host.builder.hugepage_pool(SIZE)
    host.builder.meminfo(30 * GIB, 28 * GIB)
    code, out, _err = host.read(*DEFAULT, "--dry-run")
    assert code == 0
    assert (
        "\nWarning: the host would keep only 5.5 GiB of its 30 GiB of memory; at least 6 GiB are "
        "recommended for the desktop, QEMU and Looking Glass.\n"
    ) in out


def test_bluevm_hugepagecmd_alloc_big_pages(host):
    argv = ("alloc", "--gib", "8", "--page-size", "1G")
    # Not on this host
    code, out, _err = host.read(*argv, "--dry-run")
    assert code == hostcli.EXIT_REFUSED
    assert (
        "  Refused (page-size-unsupported): This host has no huge pages of 1048576 KiB; it has the "
        "sizes 2048 (KiB).\n"
    ) in out
    # On this host, but nothing that libvirt can take them from
    host.builder.hugepage_pool(GIB_PAGE)
    code, out, _err = host.read(*argv, "--dry-run")
    assert code == hostcli.EXIT_REFUSED
    assert (
        "  Refused (no-hugetlbfs-mount): No hugetlbfs for huge pages of 1 GiB is mounted.\n"
        "    How to fix: Use the default page size, or mount a hugetlbfs with the option "
        "pagesize=1048576K. %s\n" % RESTART_LIBVIRT
    ) in out
    host.mount("pagesize=2M", "pagesize=1G")
    code, out, _err = host.run(*argv, "-y")
    assert code == 0
    assert "Reserved 8 pages of 1 GiB." in out
    assert host.pool(GIB_PAGE) == (8, 8, 0)
    assert host.pool() == (0, 0, 0)
    assert host.states() == {"manual-1048576": "allocated"}
    # The other size is a reservation of its own
    assert host.run("alloc", "--gib", "4", "-y")[0] == 0
    assert host.states() == {"manual-1048576": "allocated", MANUAL: "allocated"}


def test_bluevm_hugepagecmd_alloc_big_default(tmp_path):
    # default_hugepagesz=1G
    host = Host(tmp_path)
    host.builder.meminfo(32 * GIB, 28 * GIB, GIB_PAGE)
    host.builder.hugepage_pool(GIB_PAGE)
    host.mount("pagesize=1024M")
    assert host.plan(*DEFAULT)["changes"][0]["params"] == {"page_kib": GIB_PAGE, "pages": 24}


def test_bluevm_hugepagecmd_alloc_no_huge_pages(host):
    _no_huge_pages(host)
    for argv in (DEFAULT, DEFAULT + ("--page-size", "2M")):
        plan_obj = host.plan(*argv)
        assert plan_obj["refusals"] == [
            {
                "code": "no-huge-pages",
                "message": "The kernel that runs now does not support huge pages.",
                "advice": "Start a kernel with huge page support (CONFIG_HUGETLBFS), such as one "
                "of Fedora.",
            }
        ]
        assert plan_obj["changes"] == []


def test_bluevm_hugepagecmd_alloc_no_mount(host):
    # They can be reserved, but no VM gets them
    host.mount()
    plan_obj = host.plan(*DEFAULT)
    assert plan_obj["refusals"] == []
    assert plan_obj["warnings"] == [
        "No hugetlbfs is mounted for them, so libvirt cannot give them to a VM: see 'bluevm-host "
        "check'."
    ]


@pytest.mark.parametrize("state", ["allocated", "allocating", "releasing"])
def test_bluevm_hugepagecmd_alloc_again(host, state):
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(manual_entry(state=state, pool_at_release=100))
    code, out, _err = host.run(*DEFAULT, "-y")
    assert code == hostcli.EXIT_REFUSED
    assert (
        "  Refused (manual-exists): 100 huge pages of 2048 KiB are already reserved by 'sudo "
        "bluevm-host hugepages alloc'. Give them back with 'sudo bluevm-host hugepages free' "
        "first.\n"
    ) in out
    assert host.states() == {MANUAL: state}
    assert host.pool() == (100, 100, 0)
    assert not host.io.writes


@pytest.mark.parametrize(
    ("text", "what"),
    [
        ('{"format": 2}', "foreign, made by a newer blueVM (ledger format 2)"),
        ("{", "corrupt (no JSON)"),
    ],
)
def test_bluevm_hugepagecmd_alloc_unknown_ledger(host, text, what):
    host.ledger_file(MANUAL, text)
    plan_obj = host.plan(*DEFAULT)
    assert plan_obj["refusals"] == [
        {
            "code": "ledger-invalid",
            "message": "/run/bluevm/hugepages/manual-2048.json is %s: ignored, not removed" % what,
            "advice": "A restart of the computer clears the huge pages and their ledgers "
            "together.",
        }
    ]
    assert host.run(*DEFAULT, "-y")[0] == hostcli.EXIT_REFUSED
    with open(host.builder.local("/run/bluevm/hugepages/manual-2048.json"), encoding="utf-8") as f:
        assert f.read() == text
    assert not host.io.writes


@pytest.mark.parametrize(
    ("nr", "free", "resv", "shortfall"),
    [
        # Free pages that are there already count, but not those that
        # somebody has reserved or uses
        (4096, 4096, 0, 4096),
        (4096, 4096, 96, 4192),
        (4096, 1000, 0, 7192),
        (8191, 8191, 0, 1),
    ],
)
def test_bluevm_hugepagecmd_alloc_free_pages(host, nr, free, resv, shortfall):
    host.builder.hugepage_pool(SIZE, nr, free, resv)
    code, out, _err = host.run(*BALANCED, "-y")
    assert code == 0
    assert "\nThe pool has %d pages of 2 MiB for this already.\n" % (8192 - shortfall) in out
    assert host.pool() == (nr + shortfall, free + shortfall, 0)
    ledger = host.ledger.load(MANUAL)
    assert (ledger["added"], ledger["persistent_before"]) == (shortfall, nr)
    # Only the new ones go again
    assert host.run("free", "-y")[0] == 0
    assert host.pool() == (nr, free, 0)


def test_bluevm_hugepagecmd_alloc_nothing_to_do(host):
    host.builder.hugepage_pool(SIZE, 8192, 8192)
    code, out, err = host.run(*BALANCED)
    assert (code, err) == (0, "")
    assert out == "Nothing to do.\nThe pool has 8192 pages of 2 MiB for this already.\n"
    assert not host.ledger.writes


def test_bluevm_hugepagecmd_alloc_starting_vm(tmp_path):
    # A VM between "prepare" and "started" still needs its free pages, so
    # they do not count
    host = Host(tmp_path, 64 * GIB, 60 * GIB)
    host.prepare(gib=16)
    assert host.pool() == (8192, 8192, 0)
    assert host.run("alloc", "--gib", "4", "-y")[0] == 0
    assert host.pool() == (8192 + 2048, 8192 + 2048, 0)
    assert host.run("free", "-y")[0] == hostcli.EXIT_REFUSED
    # Not when it is too old to start any more
    host = Host(tmp_path / "old", 64 * GIB, 60 * GIB)
    host.prepare(gib=16)
    host.clock.set(1000.0 + qemuhook.STALE_STARTING_SECONDS)
    assert host.run("alloc", "--gib", "4", "-y")[1].startswith("Nothing to do.\n")
    # Nor when it has its pages: they are not free any more, and a
    # reservation is never larger than what was asked for
    host = Host(tmp_path / "taken", 64 * GIB, 60 * GIB)
    host.prepare(gib=16)
    host.io.set_in_use(SIZE, 8000)
    assert host.run("alloc", "--gib", "4", "-y")[0] == 0
    assert host.pool() == (8192 + 2048, 192 + 2048, 0)


################################
# What happens under the lock  #
################################


def test_bluevm_hugepagecmd_alloc_memory_gone(host):
    # A VM takes the memory while the command waits for the lock
    host.busy(lambda: host.prepare(gib=16))
    obj = host.json(*BALANCED, "-y")
    assert obj["exit"] == hostcli.EXIT_REFUSED
    # The plan is the one of now
    assert _codes(obj["plan"]) == ["low-memory"]
    assert "the host has 12 GiB available" in obj["plan"]["refusals"][0]["message"]
    assert obj["result"]["state"] is None
    assert host.states() == {UUID: "starting"}
    assert host.writes() == [8192]
    assert [item for item in host.ledger.writes if item[0] != "lock"] == []


def test_bluevm_hugepagecmd_alloc_recount(host):
    # Somebody adds 1000 free pages meanwhile: fewer are missing
    host.busy(lambda: host.builder.hugepage_pool(SIZE, 1000, 1000))
    code, out, _err = host.run(*BALANCED, "-y")
    assert code == 0
    assert "Reserved 7192 pages of 2 MiB." in out
    assert host.writes() == [8192]
    ledger = host.ledger.load(MANUAL)
    assert (ledger["needed"], ledger["added"], ledger["persistent_before"]) == (7192, 7192, 1000)


def test_bluevm_hugepagecmd_engine_recount(host):
    # alloc_manual() asks under the lock, when it has finished what others
    # left, and only when there is no reservation yet
    host.builder.hugepage_pool(SIZE, 300, 300)
    host.save(entry(state="allocating", persistent_before=200, target=300))
    seen = []

    def recount():
        seen.append((host.ledger.held, host.states(), host.pool()))
        return 50

    def alloc():
        return qemuhook.alloc_manual(host.io, host.ledger, SIZE, 100, host.log, recount)

    assert alloc() == {"added": 50, "page_kib": SIZE}
    assert seen == [(True, {}, (200, 200, 0))]
    assert host.pool() == (250, 250, 0)
    assert host.ledger.load(MANUAL)["needed"] == 50
    with pytest.raises(HookError) as excinfo:
        alloc()
    assert excinfo.value.code == "manual-exists"
    assert len(seen) == 1


def test_bluevm_hugepagecmd_alloc_enough_now(host):
    host.busy(lambda: host.builder.hugepage_pool(SIZE, 8192, 8192))
    code, out, _err = host.run(*BALANCED, "-y")
    assert code == 0
    assert out.endswith("\nNothing to do.\n")
    assert host.states() == {}
    assert not host.io.writes


def test_bluevm_hugepagecmd_alloc_enough_but_refused(host):
    # They are there now, but libvirt cannot use them any more
    host.builder.hugepage_pool(GIB_PAGE)
    host.mount("pagesize=2M", "pagesize=1G")

    def change():
        host.builder.hugepage_pool(GIB_PAGE, 4, 4)
        host.mount("pagesize=2M")

    host.busy(change)
    code, out, _err = host.run("alloc", "--gib", "4", "--page-size", "1G", "-y")
    assert code == hostcli.EXIT_REFUSED
    assert "Nothing to do" not in out
    assert "No hugetlbfs for huge pages of 1 GiB is mounted." in out
    assert not host.io.writes


def test_bluevm_hugepagecmd_alloc_twice_at_once(host):
    # Another "alloc" is faster: both saw no reservation
    host.busy(lambda: host.save(manual_entry(added=7)))
    obj = host.json(*BALANCED, "-y")
    assert obj["exit"] == hostcli.EXIT_REFUSED
    assert _codes(obj["plan"]) == ["manual-exists"]
    assert obj["plan"]["refusals"][0]["message"].startswith("7 huge pages of 2048 KiB are already")
    assert obj["result"]["messages"] == []
    assert not host.io.writes


@pytest.mark.parametrize("refused", [False, True])
def test_bluevm_hugepagecmd_alloc_plan_changed(host, refused):
    # Nothing on a real host changes what was asked for; the check is there
    # all the same
    def other_default():
        host.builder.hugepage_pool(GIB_PAGE)
        host.builder.meminfo(32 * GIB, (5 if refused else 28) * GIB, GIB_PAGE)
        host.mount("pagesize=1G", "pagesize=2M")

    message = "Something changed while this command waited; nothing was changed."
    again = " The plan above is the new one: run the command again to apply it."
    host.busy(other_default)
    # The terminal has the new plan. Only one that is not refused can be applied.
    code, out, _err = host.run(*BALANCED, "-y")
    assert code == hostcli.EXIT_PLAN_CHANGED
    assert out.count("bluevm-host will make these changes:") == (1 if refused else 2)
    assert out.splitlines()[-1] == message + ("" if refused else again)
    # With the digest of the old plan it would end like this again, and with
    # --json there is no plan above
    for expect, as_json in ((True, False), (False, True), (True, True)):
        host.builder.remove("/sys/kernel/mm/hugepages/hugepages-%dkB" % GIB_PAGE)
        host.builder.meminfo(32 * GIB, 28 * GIB)
        host.mount("pagesize=2M")
        digest = host.plan(*BALANCED)["digest"]
        host.busy(other_default)
        argv = [*BALANCED, "-y"] + ["--expect-plan", digest] * expect
        if as_json:
            obj = host.json(*argv)
            assert obj["exit"] == hostcli.EXIT_PLAN_CHANGED
            assert obj["plan"]["digest"] != digest
            assert obj["result"]["messages"] == [message]
        else:
            code, out, _err = host.run(*argv)
            assert code == hostcli.EXIT_PLAN_CHANGED
            assert out.splitlines()[-1] == message
    assert host.states() == {}
    assert not host.io.writes


@pytest.mark.parametrize("action", [DEFAULT, ("free",), STALE])
def test_bluevm_hugepagecmd_lock_timeout(host, action):
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    before = host.states()
    host.busy()
    obj = host.json(*action, "-y")
    assert obj["exit"] == hostcli.EXIT_BUSY
    assert obj["result"] == {
        "state": None,
        "txid": None,
        "messages": [
            "Another huge page operation of blueVM did not finish within %d s. Try again."
            % qemuhook.LOCK_TIMEOUT_SECONDS
        ],
        "manual_steps": [],
    }
    assert host.states() == before
    assert host.pool() == (200, 200, 0)
    host.leave()
    assert host.run(*action, "-y")[0] == 0


@pytest.mark.parametrize("action", [DEFAULT, ("free",), STALE])
def test_bluevm_hugepagecmd_internal_error(host, action):
    # Not the directory of the root user: nothing is trusted, nothing done
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    os.rename(host.builder.local("/run/bluevm"), host.builder.local("/run/moved"))
    host.builder.symlink("/run/bluevm", "/run/moved")
    obj = host.json(*action, "-y")
    assert obj["exit"] == hostcli.EXIT_ERROR
    # "alloc" looks before the engine does, to make it when it is not there
    what = "not safe to use" if action == DEFAULT else "no directory of the root user"
    assert "/run/bluevm is %s" % what in obj["error"]["message"]
    assert host.pool() == (200, 200, 0)


@pytest.mark.parametrize("action", [DEFAULT, ("free",), STALE])
def test_bluevm_hugepagecmd_container(host, action):
    # The pools are those of the host, but not its libvirt
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    host.builder.container_marker("/run/.containerenv")
    plan_obj = host.plan(*action)
    assert _codes(plan_obj) == ["container"]
    assert host.run(*action, "-y")[0] == hostcli.EXIT_REFUSED
    assert host.pool() == (200, 200, 0)
    assert host.read("status")[0] == 0


@pytest.mark.parametrize("action", [DEFAULT, ("free",), STALE])
def test_bluevm_hugepagecmd_beside_a_record(host, action):
    # A record that blocks every changing command with a transaction does
    # not block these: they have none (section 6.4)
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    txdir = txn.TxStore.txdir("20261221T101500Z-setup-vfio-0001")
    host.builder.write(txdir + "/record.json", "{", 0o600)
    records = txn.TxStore(host.env).records()
    refusals = txn.blocking_refusals(records, ["hugepages:manual"], overlapping_only=False)
    assert [refusal.code for refusal in refusals] == ["record-invalid"]
    assert host.plan(*action)["refusals"] == []
    assert host.run(*action, "-y")[0] == 0


####################################
# When the kernel gives too little #
####################################


def test_bluevm_hugepagecmd_alloc_fragmented(host):
    # 5000 pages are there, a compaction finds 1000 more, 12288 are wanted
    host.io.contiguous_pages = 5000
    host.io.after_compact_pages = 1000
    code, out, err = host.run(*DEFAULT, "-y")
    assert (code, err) == (hostcli.EXIT_FAILED_RESTORED, "")
    assert out.endswith(
        "\nCould only reserve 6000 of 12288 pages of 2 MiB; they were given back.\n"
        "The free memory is too fragmented: close applications, or try again right after a "
        "restart of the computer.\n"
    )
    # Everything is as before, and the kernel had its second chance
    assert host.writes() == [DEFAULT_PAGES, "compact", DEFAULT_PAGES, 0]
    assert host.pool() == (0, 0, 0)
    assert host.available() == 28 * GIB
    assert host.states() == {}
    obj = host.json(*DEFAULT, "-y")
    assert obj["exit"] == hostcli.EXIT_FAILED_RESTORED
    assert obj["result"]["state"] == "failed-restored"
    assert obj["result"]["manual_steps"] == []


def test_bluevm_hugepagecmd_alloc_compaction_helps(host):
    host.io.contiguous_pages = 5000
    host.io.after_compact_pages = 7288
    assert host.run(*DEFAULT, "-y")[0] == 0
    assert host.writes() == [DEFAULT_PAGES, "compact", DEFAULT_PAGES]
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)


def test_bluevm_hugepagecmd_alloc_out_of_memory(host):
    # Programs take the memory after the plan was made
    def taken(_page_kib, count):
        if count and host.io.contiguous_pages is None:
            host.io.contiguous_pages = 100
            host.builder.meminfo(32 * GIB, 5 * GIB)

    host.io.raise_on_set = taken
    code, out, _err = host.run(*BALANCED, "-y")
    assert code == hostcli.EXIT_FAILED_RESTORED
    assert out.endswith(
        "\nCould only reserve 100 of 8192 pages of 2 MiB; they were given back.\n"
        "The memory ran out: 5 GiB are available now. Close applications or reserve less.\n"
    )
    assert host.available() == 5 * GIB
    assert host.states() == {}


@pytest.mark.parametrize(
    ("code", "available", "reason"),
    [
        # Enough for the 16 GiB, so the pieces are too small
        ("manual-alloc-failed", 16 * GIB, "The free memory is too fragmented: close applications"),
        ("manual-alloc-failed", 16 * GIB - 1, "The memory ran out: 15.9 GiB are available now."),
        # The engine knows it better, also when much came back since
        ("manual-alloc-no-memory", 16 * GIB, "The memory ran out: 16 GiB are available now."),
    ],
)
@pytest.mark.parametrize("signum", [None, signal.SIGINT])
def test_bluevm_hugepagecmd_shortage(signals, monkeypatch, code, available, reason, signum):
    host = signals

    def alloc_manual(_io, _ledger, page_kib, pages, _log, recount, check_cancel):
        check_cancel()
        assert recount() == pages == 8192
        host.builder.meminfo(32 * GIB, available)
        if signum:
            signal.raise_signal(signum)
        raise HookError(code, got=100, wanted=pages, size=page_kib)

    monkeypatch.setattr(qemuhook, "alloc_manual", alloc_manual)
    obj = host.json(*BALANCED, "-y")
    assert (obj["exit"], obj["result"]["state"]) == (6, "failed-restored")
    messages = obj["result"]["messages"]
    if signum:
        assert messages == ["Cancelled by SIGINT; the previous state was restored."]
    else:
        assert messages[0] == "Could only reserve 100 of 8192 pages of 2 MiB; they were given back."
        assert messages[1].startswith(reason)
        assert len(messages) == 2


@pytest.fixture(name="signals")
def _signals_fixture(host):
    """The host with the signal guard of production"""
    host.env.signal_guard = functools.partial(hostrun.SignalGuard, host.env)
    return host


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_bluevm_hugepagecmd_alloc_cancelled(signals, signum):
    host = signals

    def interrupted(_page_kib, count):
        # The kernel stops adding pages when a signal is there
        if count:
            host.io.contiguous_pages = 3000
            signal.raise_signal(signum)

    host.io.raise_on_set = interrupted
    code, out, err = host.run(*DEFAULT, "-y")
    name = signal.Signals(signum).name
    assert code == hostcli.EXIT_FAILED_RESTORED
    # Not a word about the memory, which has nothing to do with it
    assert out.endswith("\nCancelled by %s; the previous state was restored.\n" % name)
    assert "fragmented" not in out
    # The record of the guard came out, but only after the lock was free:
    # else this is a violation
    assert err.count("Received %s; stopping at the next safe point" % name) == 2
    assert host.pool() == (0, 0, 0)
    assert host.states() == {}


def test_bluevm_hugepagecmd_alloc_signal_too_late(signals):
    # The signal cuts one write short, and the second one gets the rest
    host = signals

    def interrupted(_page_kib, _count):
        if host.io.contiguous_pages is None:
            host.io.contiguous_pages = 3000
            signal.raise_signal(signal.SIGINT)
        else:
            host.io.contiguous_pages = 100000

    host.io.raise_on_set = interrupted
    obj = host.json(*DEFAULT, "-y")
    assert obj["exit"] == 0
    assert obj["result"]["state"] == "applied"
    assert obj["result"]["messages"][0].startswith("Reserved 12288 pages of 2 MiB.")
    assert obj["result"]["messages"][1:] == ["SIGINT came too late to stop this."]
    assert host.writes() == [DEFAULT_PAGES, "compact", DEFAULT_PAGES]
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.states() == {MANUAL: "allocated"}


CANCELLED = [
    (DEFAULT, "Cancelled by %s before anything was reserved."),
    (("free",), "Cancelled by %s; nothing was changed."),
    (STALE, "Cancelled by %s; nothing was changed."),
]


@pytest.mark.parametrize("leaves", [False, True])
@pytest.mark.parametrize(("action", "text"), CANCELLED)
def test_bluevm_hugepagecmd_cancelled_while_waiting(signals, action, text, leaves):
    # Ctrl-C ends the wait for the lock at once. A lock that is free by then
    # is no reason to go on.
    host = signals
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    before = host.states()
    host.busy(lambda: signal.raise_signal(signal.SIGINT), leaves)
    code, out, err = host.run(*action, "-y")
    assert code == hostcli.EXIT_FAILED_RESTORED
    assert out.endswith("\n%s\n" % text % "SIGINT")
    assert "Received SIGINT; stopping at the next safe point\n" in err
    assert len(host.env.monotonic.slept) == 1
    assert host.states() == before
    assert not host.io.writes
    if not leaves:
        host.leave()
    # It does not stop the next run
    assert host.run(*action, "-y")[0] == 0
    assert host.io.writes


@pytest.mark.parametrize(("action", "text"), CANCELLED)
def test_bluevm_hugepagecmd_cancelled_at_once(host, action, text):
    # The first moment that the guard catches a signal
    class Guard(hostrun.SignalGuard):
        def __enter__(self):
            super().__enter__()
            signal.raise_signal(signal.SIGTERM)
            return self

    host.env.signal_guard = functools.partial(Guard, host.env)
    host.builder.hugepage_pool(SIZE, 200, 200)
    if action != DEFAULT:
        host.save(entry(), manual_entry(persistent_before=100, target=200))
    obj = host.json(*action, "-y")
    assert obj["exit"] == hostcli.EXIT_FAILED_RESTORED
    assert obj["result"] == {
        "state": None,
        "txid": None,
        "messages": [text % "SIGTERM"],
        "manual_steps": [],
    }
    assert not host.io.writes


@pytest.mark.parametrize("action", [("free",), STALE])
def test_bluevm_hugepagecmd_signal_too_late(signals, action):
    # Under the lock the pages go back all the same, and somebody says so
    host = signals
    host.builder.hugepage_pool(SIZE, 200, 200)
    host.save(entry(), manual_entry(persistent_before=100, target=200))
    host.io.raise_on_set = lambda _size, _count: signal.raise_signal(signal.SIGINT)
    obj = host.json(*action, "-y")
    assert (obj["exit"], obj["result"]["state"]) == (0, "applied")
    assert obj["result"]["messages"][0].endswith("Returned 100 pages of 2 MiB.")
    assert obj["result"]["messages"][1:] == ["SIGINT came too late to stop this."]
    assert host.pool() == (100, 100, 0)
    assert len(host.states()) == 1


@pytest.mark.parametrize("debug", [False, True])
def test_bluevm_hugepagecmd_stderr(tmp_path, debug):
    # Records for stderr wait until the lock is free, those for the log
    # file do not: it shows what a process did that died with the lock
    log_path = str(tmp_path / "bluevm-host.log")
    host = Host(tmp_path, log_path=log_path)
    log = getattr(hugepagecmd, "log")
    seen = []

    def write(_page_kib, _count):
        seen.append(host.env.stderr in [getattr(item, "stream", None) for item in log.handlers])
        log.warning("a warning under the lock")
        log.debug("a detail under the lock")
        with open(log_path, encoding="utf-8") as f:
            seen.append("a warning under the lock" in f.read())

    host.io.raise_on_set = write
    code, _out, err = host.run(*DEFAULT, "-y", debug=debug)
    assert code == 0
    assert seen == [False, True]
    assert err.count("a warning under the lock\n") == 1
    assert err.count("a detail under the lock\n") == debug
    if not debug:
        assert err == "WARNING  a warning under the lock\n"
    # --json keeps warnings off stderr
    code, _out, err = host.run("free", "-y", "--json")
    assert (code, err) == (0, "")


def test_bluevm_hugepagecmd_alloc_restore_incomplete(host):
    # The kernel gives some pages and refuses to take them back
    host.io.contiguous_pages = 600
    host.io.raise_on_set = lambda _size, count: errno.EACCES if count < 1000 else None
    obj = host.json(*DEFAULT, "-y")
    assert obj["exit"] == hostcli.EXIT_RESTORE_INCOMPLETE
    assert obj["result"]["state"] == "restore-failed"
    (message,) = obj["result"]["messages"]
    assert message.startswith("600 huge pages of 2048 KiB could not be given back after a failed")
    assert obj["result"]["manual_steps"] == ["sudo bluevm-host hugepages free"]
    assert host.states() == {MANUAL: "allocating"}
    assert IN_PROGRESS in host.read("status")[1]
    # That step works as soon as the kernel lets it
    host.io.raise_on_set = None
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert (
        "\n    Return what is there of 12288 pages of 2 MiB: the operation is in progress or was "
        "interrupted\n"
    ) in out
    assert out.endswith("\nReturned 600 pages of 2 MiB.\n")
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


def test_bluevm_hugepagecmd_alloc_write_refused(host):
    # SELinux, for example
    host.io.raise_on_set = errno.EACCES
    obj = host.json(*DEFAULT, "-y")
    assert obj["exit"] == hostcli.EXIT_FAILED_RESTORED
    assert obj["result"]["state"] == "failed-restored"
    (message,) = obj["result"]["messages"]
    assert message.startswith("Cannot change the number of huge pages of 2048 KiB: ")
    assert "Permission denied" in message
    assert message.endswith("'sudo ausearch -m avc -ts recent' shows the denial.")
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


@pytest.mark.parametrize("pages", [0, 700, BALANCED_PAGES])
def test_bluevm_hugepagecmd_alloc_dies(host, monkeypatch, pages):
    # kill -9 before, in the middle of or after the write to the pool: the
    # ledger tells, and "free" gives back what came, no more
    host.builder.hugepage_pool(SIZE, 50, 50)
    host.io.contiguous_pages = pages
    with monkeypatch.context() as patch:
        patch.setattr(host.io, "compact", _crash)
        if pages == BALANCED_PAGES:
            save = host.ledger.save
            patch.setattr(
                host.ledger,
                "save",
                lambda item: _crash() if item["state"] == "allocated" else save(item),
            )
        # The 50 pages of somebody else count for the 16 GiB
        host.run(*BALANCED, "-y", expect_crash=True)
    came = min(pages, BALANCED_PAGES - 50)
    assert host.states() == {MANUAL: "allocating"}
    assert host.pool() == (50 + came, 50 + came, 0)
    host.io.contiguous_pages = None
    assert host.run(*BALANCED, "-y")[0] == hostcli.EXIT_REFUSED
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert out.endswith("\nReturned %d pages of 2 MiB.\n" % came)
    assert (host.pool(), host.states()) == ((50, 50, 0), {})
    assert host.available() == 28 * GIB


########
# free #
########


def test_bluevm_hugepagecmd_free(host):
    # 512 pages of somebody else, 4096 of a VM that runs, 2048 reserved
    host.builder.hugepage_pool(SIZE, 512, 512)
    host.prepare(gib=8)
    host.started()
    host.io.set_in_use(SIZE, 4096)
    assert host.run("alloc", "--gib", "4", "-y")[0] == 0
    assert host.pool() == (512 + 3584 + 2048, 2048, 0)
    code, out, err = host.read("free", "--dry-run")
    assert (code, err) == (0, "")
    assert out == (
        "bluevm-host will make these changes:\n\n"
        "  Return the huge pages that 'bluevm-host hugepages alloc' reserved\n"
        "    Return 2048 pages of 2 MiB reserved by 'bluevm-host hugepages alloc'\n"
        "Plan: %s\n" % host.plan("free")["digest"]
    )
    host.answer("yes")
    code, out, err = host.run("free")
    assert (code, err) == (0, "")
    assert out.endswith("Apply these changes? [y/N] Returned 2048 pages of 2 MiB.\n")
    # Only the reserved ones went
    assert host.pool() == (512 + 3584, 0, 0)
    assert host.states() == {UUID: "running"}
    assert host.writes() == [512 + 3584]
    # Nothing is left to do, and nobody is asked
    assert host.run("free") == (
        0,
        "Nothing to do.\n'bluevm-host hugepages alloc' has reserved no pages.\n",
        "",
    )
    assert not host.libvirt.calls


def test_bluevm_hugepagecmd_free_change(host):
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(manual_entry())
    plan_obj = host.plan("free")
    assert plan_obj["operation"] == "hugepages-free"
    assert plan_obj["changes"] == [
        {
            "id": "hugepages:manual",
            "kind": "hugepages",
            "action": "release",
            "target": "manual",
            "params": {},
            "summary": "Return the huge pages that 'bluevm-host hugepages alloc' reserved",
            "diff": "",
            "details": ["Return 100 pages of 2 MiB reserved by 'bluevm-host hugepages alloc'"],
        }
    ]
    assert host.plan(*STALE)["operation"] == "hugepages-free-stale"
    # The two commands never pass for each other
    assert plan_obj["digest"] != host.plan(*STALE)["digest"]


def test_bluevm_hugepagecmd_free_both_sizes(host):
    host.builder.hugepage_pool(GIB_PAGE)
    host.mount("pagesize=2M", "pagesize=1G")
    for argv in (("alloc", "--gib", "4"), ("alloc", "--gib", "1", "--page-size", "1G")):
        assert host.run(*argv, "-y")[0] == 0
    host.ledger_file(UUID, '{"format": 2}')
    code, out, err = host.run("free", "-y")
    assert code == 0
    # What the engine has to say comes out for each size
    assert err == "WARNING  ignoring the foreign ledger %s.json: ledger format 2\n" % UUID * 2
    host.builder.remove("%s/%s.json" % (qemuhook.LEDGER_DIR, UUID))
    assert out.endswith("\nReturned 1 page of 1 GiB.\nReturned 2048 pages of 2 MiB.\n")
    assert (host.pool(), host.pool(GIB_PAGE), host.states()) == ((0, 0, 0), (0, 0, 0), {})


def test_bluevm_hugepagecmd_free_while_starting(host):
    # The VM found the reserved pages, so it added none itself: taking them
    # away now would make its start fail
    assert host.run(*DEFAULT, "-y")[0] == 0
    assert host.prepare()["added"] == 0
    refused = [
        {
            "code": "vm-starting",
            "message": "A VM that uses huge pages of 2048 KiB is starting and may need the "
            "reserved pages. Try again when it runs.",
            "advice": None,
        }
    ]
    for age in (0, qemuhook.STALE_STARTING_SECONDS - 0.5):
        host.clock.set(1000.0 + age)
        assert host.plan("free")["refusals"] == refused
        assert host.run("free", "-y")[0] == hostcli.EXIT_REFUSED
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    # A VM that did not start by then never will
    host.clock.set(1000.0 + qemuhook.STALE_STARTING_SECONDS)
    assert host.run("free", "-y")[0] == 0
    assert host.pool() == (0, 0, 0)
    assert host.states() == {UUID: "starting"}


def test_bluevm_hugepagecmd_free_other_size_starting(host):
    # It waits for pages of another size
    host.builder.hugepage_pool(GIB_PAGE, 4, 4)
    host.save(entry(page_kib=GIB_PAGE, needed=4, added=4, state="starting", created=999.0))
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(manual_entry())
    assert host.run("free", "-y")[0] == 0
    assert host.pool() == (0, 0, 0)
    assert host.states() == {UUID: "starting"}


def test_bluevm_hugepagecmd_free_start_under_the_lock(host):
    # The VM starts after the plan was shown, while the command waits
    assert host.run(*DEFAULT, "-y")[0] == 0
    host.busy(host.prepare)
    obj = host.json("free", "-y")
    assert obj["exit"] == hostcli.EXIT_REFUSED
    assert _codes(obj["plan"]) == ["vm-starting"]
    assert obj["result"]["messages"] == []
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.states() == {MANUAL: "allocated", UUID: "starting"}


def test_bluevm_hugepagecmd_free_start_after_the_first_size(host):
    # The same with pages of two sizes: those of the other one are back
    host.builder.hugepage_pool(GIB_PAGE, 3, 3)
    host.save(manual_entry(page_kib=GIB_PAGE, needed=3, added=3, target=3))
    assert host.run(*BALANCED, "-y")[0] == 0
    host.busy(lambda: host.prepare(gib=8))
    code, out, _err = host.run("free", "-y")
    # Not "refused", which says that nothing changed
    assert code == hostcli.EXIT_RESTORE_INCOMPLETE
    assert out.endswith(
        "\nReturned 3 pages of 1 GiB.\n"
        "A VM that uses huge pages of 2048 KiB is starting and may need the reserved pages. Try "
        "again when it runs.\n"
        "Finish with these commands:\n"
        "  sudo bluevm-host hugepages free\n"
    )
    assert host.states() == {MANUAL: "allocated", UUID: "starting"}


def test_bluevm_hugepagecmd_free_start_while_asking(host):
    assert host.run(*DEFAULT, "-y")[0] == 0
    host.answer("y", host.prepare)
    code, out, _err = host.run("free")
    assert code == hostcli.EXIT_REFUSED
    assert "  Refused (vm-starting): " in out
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.states() == {MANUAL: "allocated", UUID: "starting"}


def test_bluevm_hugepagecmd_free_dead_prepare(host):
    # The hook died while it added pages. That is no VM that starts: the
    # reservation goes, and so do the pages of the dead one.
    host.builder.hugepage_pool(SIZE, 300, 300)
    host.save(
        manual_entry(),
        entry(state="allocating", persistent_before=100, target=500, added=400, created=999.0),
    )
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert out.endswith("\nReturned 100 pages of 2 MiB.\n")
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


@pytest.mark.parametrize(("pool", "freed"), [(300, 100), (200, 0)])
def test_bluevm_hugepagecmd_free_interrupted(host, pool, freed):
    # "free" died before or after its write to the pool, which had 200
    # pages of somebody else: the next one finishes it, once
    host.builder.hugepage_pool(SIZE, pool, pool)
    host.save(manual_entry(state="releasing", pool_at_release=300, target=200))
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert "the operation is in progress or was interrupted" in out
    assert out.endswith("\nReturned %d pages of 2 MiB.\n" % freed)
    assert (host.pool(), host.states()) == ((200, 200, 0), {})
    assert host.run("free", "-y")[1].startswith("Nothing to do.\n")
    assert host.pool() == (200, 200, 0)


def test_bluevm_hugepagecmd_free_in_use(host):
    # The pages are reserved for the next start, but a VM uses them already
    assert host.run(*DEFAULT, "-y")[0] == 0
    host.prepare()
    host.io.set_in_use(SIZE, DEFAULT_PAGES)
    host.started()
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert out.endswith(
        "\nReturned 12288 pages of 2 MiB.\n12288 of the returned pages of 2 MiB are still in use; "
        "the kernel frees them when their VM stops.\n"
    )
    assert host.pool() == (0, 0, DEFAULT_PAGES)
    host.io.set_in_use(SIZE, 0)
    host.release()
    assert (host.pool(), host.available()) == ((0, 0, 0), 28 * GIB)


def test_bluevm_hugepagecmd_free_one_in_use(host):
    host.builder.hugepage_pool(SIZE, 100, 1)
    host.save(manual_entry(needed=2, added=2, persistent_before=98))
    out = host.run("free", "-y")[1]
    assert out.endswith(
        "\nReturned 2 pages of 2 MiB.\n1 of the returned pages of 2 MiB is still in use; the "
        "kernel frees it when its VM stops.\n"
    )


@pytest.mark.parametrize("stops", [False, True])
def test_bluevm_hugepagecmd_asked_for(host, stops):
    # A VM still uses pages that were returned: surplus pages. A new
    # reservation makes them persistent before the kernel adds others. The
    # ledger counts both, and people hear of those that they asked for.
    assert host.run("alloc", "--gib", "4", "-y")[0] == 0
    host.prepare(gib=4)
    host.io.set_in_use(SIZE, 2048)
    host.started()
    assert host.run("free", "-y")[0] == 0
    assert host.pool() == (0, 0, 2048)
    out = host.run("alloc", "--gib", "2", "-y")[1]
    assert "\nReserved 1024 pages of 2 MiB. " in out
    assert host.pool() == (3072, 1024, 0)
    assert host.ledger.load(MANUAL)["added"] == 3072
    refusals = host.plan("alloc", "--gib", "4")["refusals"]
    assert refusals[0]["message"].startswith("1024 huge pages of 2048 KiB are already reserved")
    if stops:
        host.io.set_in_use(SIZE, 0)
        host.release()
    out = host.run("free", "-y")[1]
    assert "\n    Return 1024 pages of 2 MiB reserved by 'bluevm-host hugepages alloc'\n" in out
    assert out.endswith("\nReturned 1024 pages of 2 MiB.\n")
    assert host.pool() == (0, 0, 0 if stops else 2048)


def test_bluevm_hugepagecmd_free_shared_with_a_vm(host):
    # One VM runs on reserved pages, another one was never released. The
    # free pages go first, and nobody counts a page in use twice.
    assert host.run("alloc", "--gib", "4", "-y")[0] == 0
    assert host.prepare(gib=4)["added"] == 0
    host.io.set_in_use(SIZE, 2048)
    host.started()
    assert host.prepare(OTHER, gib=2)["added"] == 1024
    host.started(OTHER)
    host.clock.set(1100.0)
    in_use = (
        "1024 of the returned pages of 2 MiB are still in use; the kernel frees them when their VM "
        "stops.\n"
    )
    out = host.run("free", "-y")[1]
    assert out.endswith("\nReturned 2048 pages of 2 MiB.\n" + in_use)
    assert host.pool() == (1024, 0, 1024)
    # Nor one of another size
    host.builder.hugepage_pool(GIB_PAGE, 2, 2)
    host.save(entry(THIRD, page_kib=GIB_PAGE, needed=2, added=2, target=2))
    host.libvirt.domains = [FakeDomain(UUID, "win11", active=True)]
    out = host.run(*STALE, "-y")[1]
    assert out.endswith(
        "\nVM %s: Returned 1024 pages of 2 MiB.\n"
        "VM %s: Returned 2 pages of 1 GiB.\n%s" % (OTHER, THIRD, in_use)
    )
    assert host.pool() == (0, 0, 2048)


def test_bluevm_hugepagecmd_free_lowered_pool(host):
    # Somebody lowered the pool by hand
    assert host.run(*BALANCED, "-y")[0] == 0
    host.builder.hugepage_pool(SIZE, 600, 600)
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert out.endswith(
        "\nReturned 600 pages of 2 MiB.\nThe other reserved pages were not in the pool any more.\n"
    )
    # A refused write leaves a ledger that knows how many are there
    host.builder.meminfo(32 * GIB, 28 * GIB)
    assert host.run(*BALANCED, "-y")[0] == 0
    host.builder.hugepage_pool(SIZE, 500, 500)
    host.io.raise_on_set = errno.EACCES
    assert host.run("free", "-y")[0] == hostcli.EXIT_FAILED_RESTORED
    host.io.raise_on_set = None
    code, out, _err = host.run("free", "-y")
    assert code == 0
    assert "\n    Return 500 pages of 2 MiB reserved by 'bluevm-host hugepages alloc'\n" in out
    assert out.endswith("\nReturned 500 pages of 2 MiB.\n")
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


def _half_done(host, *action):
    """The messages of a run that returned some of the pages and then ended"""
    obj = host.json(*action, "-y")
    assert obj["exit"] == hostcli.EXIT_RESTORE_INCOMPLETE
    assert obj["result"]["state"] == "restore-failed"
    assert obj["result"]["manual_steps"] == ["sudo bluevm-host hugepages " + " ".join(action)]
    *messages, last = obj["result"]["messages"]
    assert last == "Finish with these commands:"
    return messages


def test_bluevm_hugepagecmd_free_write_refused(host):
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.builder.hugepage_pool(GIB_PAGE, 3, 3)
    host.save(
        manual_entry(),
        manual_entry(page_kib=GIB_PAGE, needed=3, added=3, target=3),
    )
    host.io.raise_on_set = lambda size, _count: errno.EACCES if size == SIZE else None
    # What was done before is told too, and it is not back as it was
    messages = _half_done(host, "free")
    assert messages[0] == "Returned 3 pages of 1 GiB."
    assert messages[1].startswith("Cannot change the number of huge pages of 2048")
    assert host.states() == {MANUAL: "allocated"}
    # Nothing was done before
    obj = host.json("free", "-y")
    assert (obj["exit"], obj["result"]["state"]) == (6, "failed-restored")
    assert len(obj["result"]["messages"]) == 1
    host.io.raise_on_set = None
    assert host.run("free", "-y")[0] == 0
    assert (host.pool(), host.pool(GIB_PAGE), host.states()) == ((0, 0, 0), (0, 0, 0), {})


@pytest.mark.parametrize("when", ["never", "broken", "signal in the wait", "signal before it"])
def test_bluevm_hugepagecmd_free_second_lock(signals, monkeypatch, when):
    # The lock is taken once for each size
    host = signals
    run_dir, moved = host.builder.local("/run/bluevm"), host.builder.local("/run/moved")
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.builder.hugepage_pool(GIB_PAGE, 3, 3)
    host.save(
        manual_entry(),
        manual_entry(page_kib=GIB_PAGE, needed=3, added=3, target=3),
    )
    free_manual = qemuhook.free_manual

    def first_size(*args):
        done = free_manual(*args)
        if when == "never":
            host.busy()
        elif when == "broken":
            os.rename(run_dir, moved)
            host.builder.symlink("/run/bluevm", "/run/moved")
        else:
            host.busy(lambda: signal.raise_signal(signal.SIGINT), leaves=False)
        return done

    with monkeypatch.context() as patch:
        if when == "signal before it":
            # Under the lock for the first size
            host.io.raise_on_set = lambda _size, _count: signal.raise_signal(signal.SIGINT)
        else:
            patch.setattr(qemuhook, "free_manual", first_size)
        messages = _half_done(host, "free")
    assert messages[0] == "Returned 3 pages of 1 GiB."
    if when == "never":
        assert messages[1].startswith("Another huge page operation of blueVM did not finish")
        host.leave()
    elif when == "broken":
        assert messages[1].startswith("Internal error: /run/bluevm is no directory of the root")
        os.remove(run_dir)
        os.rename(moved, run_dir)
    else:
        assert messages[1] == "Cancelled by SIGINT before the other pages were returned."
        assert len(host.env.monotonic.slept) == (when == "signal in the wait")
        if when == "signal in the wait":
            host.leave()
    assert len(messages) == 2
    assert (host.pool(), host.pool(GIB_PAGE)) == ((100, 100, 0), (0, 0, 0))
    assert host.states() == {MANUAL: "allocated"}
    host.io.raise_on_set = None
    assert host.run("free", "-y")[0] == 0
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


@pytest.mark.parametrize("text", ['{"format": 2}', "{"])
def test_bluevm_hugepagecmd_free_unknown_ledger(host, text):
    # Nobody knows whose pages those are
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.ledger_file(MANUAL, text)
    host.ledger_file(UUID, text)
    code, out, _err = host.run("free", "-y")
    assert code == 0
    lines = out.split("\n")
    assert lines[0] == "Nothing to do."
    assert lines[1].startswith("/run/bluevm/hugepages/manual-2048.json is ")
    assert lines[1].endswith(": ignored, not removed")
    assert lines[2:] == [
        "A restart of the computer clears the huge pages and their ledgers together.",
        "",
    ]
    assert host.pool() == (100, 100, 0)
    assert len(host.ledger.files()) == 2


def test_bluevm_hugepagecmd_free_faster(host):
    # Another "free" ran while the user was thinking
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(manual_entry())
    host.answer("y", lambda: qemuhook.free_manual(host.io, host.ledger, SIZE, host.log))
    code, out, _err = host.run("free")
    assert code == 0
    assert out.endswith("[y/N] Nothing to do.\n")
    assert host.pool() == (0, 0, 0)


################
# free --stale #
################


def test_bluevm_hugepagecmd_stale(host):
    # Of six ledgers two are stale: a VM that is gone, and one that never
    # came to run. The one that starts needs pages of another size.
    host.builder.hugepage_pool(SIZE, 1500, 1500)
    host.save(
        entry(),
        entry(OTHER),
        entry(THIRD, state="starting", created=100.0),
        entry(FOURTH, state="starting", created=100.5, page_kib=GIB_PAGE),
        manual_entry(),
    )
    host.ledger_file("00000000-1111-2222-3333-888888888888", '{"format": 2}')
    host.libvirt.domains = [
        FakeDomain(UUID, "gone"),
        FakeDomain(OTHER, "runs", active=True),
        FakeDomain(FOURTH, "slow"),
    ]
    code, out, err = host.read(*STALE, "--dry-run")
    assert (code, err) == (0, "")
    assert out == (
        "bluevm-host will make these changes:\n\n"
        "  Return the huge pages of VMs that do not run any more\n"
        "    VM 'gone' (%s) does not run: return 100 pages of 2 MiB\n"
        "    VM %s does not run: return 100 pages of 2 MiB\n"
        "VM 'slow' (%s) may still be starting and keeps its huge pages.\n"
        "/run/bluevm/hugepages/00000000-1111-2222-3333-888888888888.json is foreign, made by a "
        "newer blueVM (ledger format 2): ignored, not removed\n"
        "Plan: %s\n" % (UUID, THIRD, FOURTH, host.plan(*STALE)["digest"])
    )
    host.libvirt.calls.clear()
    host.answer("y")
    code, out, err = host.run(*STALE)
    assert code == 0
    # The log of the engine
    assert err == (
        "WARNING  ignoring the foreign ledger 00000000-1111-2222-3333-888888888888.json: ledger "
        "format 2\n"
    )
    assert out.endswith(
        "[y/N] VM 'gone' (%s): Returned 100 pages of 2 MiB.\n"
        "VM %s: Returned 100 pages of 2 MiB.\n" % (UUID, THIRD)
    )
    assert host.pool() == (1300, 1300, 0)
    assert host.states() == {OTHER: "running", FOURTH: "starting", MANUAL: "allocated"}
    assert len(host.ledger.files()) == 4
    # Asked once for the plan and once after the answer, never under the lock
    active = libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE
    assert host.libvirt.calls == ["connect", active, 0] * 2
    # What is left is not stale
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.startswith("Nothing to do.\nVM 'slow' (%s) may still be starting" % FOURTH)


@pytest.mark.parametrize(
    ("created", "state", "freed"),
    [
        # T is 1000: a VM that asked for its pages at T or later may have
        # started after libvirt was asked
        (999.5, "running", True),
        (1000.0, "running", False),
        (1000.5, "running", False),
        # "starting" gets its time
        (100.0, "starting", True),
        (100.5, "starting", False),
        (999.5, "starting", False),
    ],
)
def test_bluevm_hugepagecmd_stale_age(host, created, state, freed):
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(entry(state=state, created=created))
    host.libvirt.then = lambda: host.clock.set(1002.0)
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.startswith("Nothing to do.\n") == (not freed)
    assert host.pool() == ((0, 0, 0) if freed else (100, 100, 0))
    assert host.states() == ({} if freed else {UUID: state})


def test_bluevm_hugepagecmd_stale_changed(host):
    # The VM starts again while the command waits for the lock: its new
    # ledger is not the one that libvirt was asked about
    host.save(entry(needed=8192, added=8192, target=8192))
    host.builder.hugepage_pool(SIZE, 8192, 8192)

    def start():
        host.prepare(gib=16)
        host.started()

    host.busy(start)
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith("\nVM %s: left alone, its ledger changed meanwhile.\n" % UUID)
    assert host.pool() == (8192, 8192, 0)
    assert host.states() == {UUID: "running"}


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("started", [False, True])
def test_bluevm_hugepagecmd_stale_start_after_the_question(host, old, started):
    # libvirt said that the VM does not run, and then it starts, before
    # the ledgers are locked: they were read before libvirt was asked, so
    # its new ledger cannot be taken for a stale one
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(entry(OTHER))
    if old:
        host.save(entry(persistent_before=100, target=200))
        host.builder.hugepage_pool(SIZE, 200, 200)

    def start():
        host.clock.set(host.clock() + 1)
        # The free pages of the stale ledger are among those it needs
        assert host.prepare(gib=8)["added"] == 3996
        if started:
            host.io.set_in_use(SIZE, 4096)
            host.started()
        host.clock.set(host.clock() + 1)

    host.answer("y", lambda: setattr(host.libvirt, "then", start))
    code, out, _err = host.run(*STALE)
    assert code == 0
    assert ("VM %s: left alone, its ledger changed meanwhile.\n" % UUID in out) == old
    if started:
        assert out.endswith(
            "VM %s: Returned 100 pages of 2 MiB.\n"
            "100 of the returned pages of 2 MiB are still in use; the kernel frees them when their "
            "VM stops.\n" % OTHER
        )
        assert host.states() == {UUID: "running"}
        assert host.pool() == (3996, 0, 100)
    else:
        assert out.endswith("VM %s: %s\n" % (OTHER, NEEDED))
        assert host.states() == {UUID: "starting", OTHER: "running"}
        assert host.pool() == (4096, 4096, 0)


@pytest.mark.parametrize(
    ("other", "freed"),
    [
        ({"state": "starting", "created": 999.5}, False),
        ({"state": "starting", "created": 100.5}, False),
        # This one will not start any more
        ({"state": "starting", "created": 100.0}, True),
        ({"state": "running", "created": 999.5}, True),
        ({"state": "starting", "created": 999.5, "page_kib": GIB_PAGE}, True),
        # Interrupted, so the command finishes it before it looks
        ({"state": "allocating", "created": 999.5}, True),
        ({"state": "releasing", "created": 999.5, "pool_at_release": 200, "target": 100}, True),
    ],
)
def test_bluevm_hugepagecmd_stale_while_starting(host, other, freed):
    # A VM between "prepare" and "started" counts on the free pages in the
    # pool, whoever added them. libvirt lists it as running already.
    host.builder.hugepage_pool(SIZE, 200, 200)
    host.save(entry(), entry(OTHER, **other))
    host.libvirt.domains = [FakeDomain(OTHER, "win11", active=True)]
    plan_obj = host.plan(*STALE)
    details = [item for item in plan_obj["changes"][0]["details"] if UUID in item]
    assert details == ["VM %s does not run: return 100 pages of 2 MiB" % UUID] * freed
    assert plan_obj["notes"] == ["VM %s: %s" % (UUID, NEEDED)] * (not freed)
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert (out == "Nothing to do.\nVM %s: %s\n" % (UUID, NEEDED)) == (not freed)
    assert ("VM %s: Returned 100 pages of 2 MiB.\n" % UUID in out) == freed
    assert (UUID in host.states()) == (not freed)
    assert bool(host.writes()) == freed


def test_bluevm_hugepagecmd_stale_after_the_start(host):
    # The advice for the pages that stay is true: once the VM has its
    # memory, the same command returns them
    host.builder.hugepage_pool(SIZE, 5000, 5000)
    host.save(entry(needed=5000, added=5000, target=5000))
    assert host.prepare(OTHER, gib=8)["added"] == 0
    assert host.run(*STALE, "-y")[:2] == (
        0,
        "Nothing to do.\n"
        "VM %s: %s\n"
        "VM %s may still be starting and keeps its huge pages.\n" % (UUID, NEEDED, OTHER),
    )
    host.io.set_in_use(SIZE, 4096)
    host.started(OTHER)
    host.libvirt.domains = [FakeDomain(OTHER, "win11", active=True)]
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith(
        "\nVM %s: Returned 5000 pages of 2 MiB.\n"
        "4096 of the returned pages of 2 MiB are still in use; the kernel frees them when their VM "
        "stops.\n" % UUID
    )
    assert host.pool() == (0, 0, 4096)
    assert host.states() == {OTHER: "running"}


def test_bluevm_hugepagecmd_stale_in_use(host):
    # A VM runs on pages of two stale ledgers: each is counted once
    host.builder.hugepage_pool(GIB_PAGE, 2, 2)
    host.builder.hugepage_pool(SIZE, 200, 50)
    host.save(entry(), entry(OTHER), entry(THIRD, page_kib=GIB_PAGE, needed=2, added=2))
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith(
        "\nVM %s: Returned 100 pages of 2 MiB.\n"
        "VM %s: Returned 100 pages of 2 MiB.\n"
        "VM %s: Returned 2 pages of 1 GiB.\n"
        "150 of the returned pages of 2 MiB are still in use; the kernel frees them when their VM "
        "stops.\n" % (UUID, OTHER, THIRD)
    )
    assert (host.pool(), host.pool(GIB_PAGE)) == ((0, 0, 150), (0, 0, 0))


def test_bluevm_hugepagecmd_stale_start_while_asking(host):
    # Or while the user thinks: libvirt says that it runs
    host.builder.hugepage_pool(SIZE, 200, 200)
    host.save(entry(), entry(OTHER))
    domain = FakeDomain(UUID, "win11")
    host.libvirt.domains = [domain]
    host.answer("y", lambda: setattr(domain, "active", True))
    code, out, _err = host.run(*STALE)
    assert code == 0
    assert out.endswith("[y/N] VM %s: Returned 100 pages of 2 MiB.\n" % OTHER)
    assert host.states() == {UUID: "running"}
    host.save(entry(OTHER))
    host.libvirt.domains.append(FakeDomain(OTHER, "win12"))
    host.answer("y", lambda: setattr(host.libvirt.domains[1], "active", True))
    code, out, _err = host.run(*STALE)
    assert (code, out[-15:]) == (0, "Nothing to do.\n")
    assert host.states() == {UUID: "running", OTHER: "running"}


@pytest.mark.parametrize(
    ("calls", "error", "reason"),
    [
        (0, ConnectionRefusedError("no \x1b daemon"), "no \\x1b daemon"),
        (1, _error(libvirt.VIR_ERR_RPC), "injected \\x1b libvirt error"),
        (2, OSError(), "OSError"),
    ],
)
def test_bluevm_hugepagecmd_stale_without_libvirt(host, calls, error, reason):
    # Without an answer nobody knows which VMs run, so nothing is freed
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(entry())
    host.libvirt.error = (calls, error)
    plan_obj = host.plan(*STALE)
    assert plan_obj["refusals"] == [
        {
            "code": "libvirt-unreachable",
            "message": "libvirt does not tell which VMs run: %s" % reason,
            "advice": "Start libvirt, for example with 'sudo systemctl start virtqemud.socket'.",
        }
    ]
    assert len(host.libvirt.calls) == calls + 1
    assert host.run(*STALE, "-y")[0] == hostcli.EXIT_REFUSED
    assert (host.pool(), host.states()) == ((100, 100, 0), {UUID: "running"})
    assert not host.io.writes


@pytest.mark.parametrize(("nth", "in_plan"), [(1, True), (2, True), (3, False), (4, False)])
def test_bluevm_hugepagecmd_stale_timeout(tmp_path, nth, in_plan):
    # connect() or the query of the VMs never returns, for the plan or
    # after the answer: refused, nothing changed, and no further call.
    # libvirt runs, so nobody has to start it
    deadline = _Deadline(nth)
    host = Host(tmp_path, call_with_deadline=deadline)
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(entry())
    obj = host.json(*STALE, "-y")
    assert obj["exit"] == hostcli.EXIT_REFUSED
    assert obj["plan"]["refusals"] == [
        {
            "code": "libvirt-unreachable",
            "message": "libvirt does not tell which VMs run: libvirt did not answer within %d s."
            % hostrun.LIBVIRT_DEADLINE_SECONDS,
            "advice": "libvirt is busy; a VM may be starting. Try again later.",
        }
    ]
    assert (obj["result"] is None) == in_plan
    assert deadline.calls == [hostrun.LIBVIRT_DEADLINE_SECONDS] * nth
    assert (host.pool(), host.states()) == ((100, 100, 0), {UUID: "running"})
    assert not host.io.writes
    assert not host.ledger.writes


def test_bluevm_hugepagecmd_stale_nothing(host):
    # libvirt is not needed to know that no VM has a ledger
    host.libvirt.error = (0, ConnectionRefusedError("no daemon"))
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(manual_entry())
    assert host.run(*STALE, "-y") == (0, "Nothing to do.\n", "")
    assert not host.libvirt.calls
    assert host.states() == {MANUAL: "allocated"}


def test_bluevm_hugepagecmd_stale_after_interrupted_release(host, monkeypatch):
    # T-NF-04: the release of a VM wrote the pool and died before it could
    # delete the ledger. "alloc" gets as many pages, so the pool looks as
    # it did before the release: they must not be freed for the VM.
    host.prepare()
    host.started()
    with monkeypatch.context() as patch:
        patch.setattr(qemuhook.Ledger, "delete", _crash)
        with pytest.raises(SimulatedCrash):
            host.release()
    assert host.states() == {UUID: "releasing"}
    assert host.pool() == (0, 0, 0)
    assert host.run(*DEFAULT, "-y")[0] == 0
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.run(*STALE, "-y")[0] == 0
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.states() == {MANUAL: "allocated"}


def test_bluevm_hugepagecmd_stale_after_unfinished_release(host, monkeypatch):
    # The same, but "alloc" cannot finish the old release either: both
    # ledgers stay, and still only the reserved pages are in the pool
    host.prepare()
    host.started()
    delete = qemuhook.Ledger.delete

    def broken(self, key):
        if key == UUID:
            raise OSError(errno.EIO, "injected")
        delete(self, key)

    with monkeypatch.context() as patch:
        patch.setattr(qemuhook.Ledger, "delete", broken)
        with pytest.raises(OSError):
            host.release()
        assert host.run(*DEFAULT, "-y")[0] == 0
    assert host.states() == {UUID: "releasing", MANUAL: "allocated"}
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith("\nVM %s: Returned 0 pages of 2 MiB.\n" % UUID)
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.states() == {MANUAL: "allocated"}


def test_bluevm_hugepagecmd_stale_finishes_operations(host):
    # Interrupted operations are finished whatever their age and whoever
    # they belong to; settled ledgers of others stay
    host.builder.hugepage_pool(SIZE, 1000, 1000)
    host.save(
        entry(state="allocating", persistent_before=900, target=1100, added=200, created=999.9),
        entry(OTHER, added=300),
        manual_entry(state="releasing", pool_at_release=1100, target=1000),
    )
    host.libvirt.domains = [FakeDomain(OTHER, "runs", active=True)]
    plan_obj = host.plan(*STALE)
    finish = ": finish the operation '%s' if it was interrupted"
    assert plan_obj["changes"][0]["details"] == [
        "VM %s" % UUID + finish % "allocating",
        "'bluevm-host hugepages alloc'" + finish % "releasing",
    ]
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith(
        "\nVM %s: Returned 100 pages of 2 MiB.\n"
        "'bluevm-host hugepages alloc': Returned 0 pages of 2 MiB.\n" % UUID
    )
    assert host.pool() == (900, 900, 0)
    assert host.states() == {OTHER: "running"}


@pytest.mark.parametrize(
    ("unfinished", "freed"),
    [
        ({"state": "releasing", "pool_at_release": 300, "target": 200}, 100),
        # It got 60 of its 100 pages
        ({"state": "allocating", "persistent_before": 240, "target": 340}, 60),
    ],
)
def test_bluevm_hugepagecmd_stale_finishes_that_of_a_running_vm(host, unfinished, freed):
    # Whoever holds the lock knows that the operation is over, so libvirt's
    # list of running VMs says nothing about it
    host.builder.hugepage_pool(SIZE, 300, 300)
    host.save(entry(**unfinished))
    host.libvirt.domains = [FakeDomain(UUID, "win11", active=True)]
    owner = "VM 'win11' (%s)" % UUID
    assert host.plan(*STALE)["changes"][0]["details"] == [
        "%s: finish the operation '%s' if it was interrupted" % (owner, unfinished["state"])
    ]
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith("\n%s: Returned %d pages of 2 MiB.\n" % (owner, freed))
    assert (host.pool()[0], host.states()) == (300 - freed, {})


def test_bluevm_hugepagecmd_stale_in_progress(host):
    # What looked interrupted was at work, and is done under the lock
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(manual_entry(state="allocating"), entry(OTHER, state="allocating", created=999.0))

    def finish():
        host.save(manual_entry())
        host.save(entry(OTHER, state="starting", created=999.0))

    host.busy(finish)
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith(
        "\nVM %s: left alone, its ledger changed meanwhile.\n"
        "'bluevm-host hugepages alloc': left alone, its ledger changed meanwhile.\n" % OTHER
    )
    assert host.pool() == (100, 100, 0)
    assert host.states() == {MANUAL: "allocated", OTHER: "starting"}


def test_bluevm_hugepagecmd_stale_write_refused(host):
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.save(entry())
    host.io.raise_on_set = errno.EACCES
    obj = host.json(*STALE, "-y")
    assert obj["exit"] == hostcli.EXIT_FAILED_RESTORED
    assert obj["result"]["messages"][0].startswith("Cannot change the number of huge pages of 2048")
    assert host.states() == {UUID: "running"}
    host.io.raise_on_set = None
    assert host.run(*STALE, "-y")[0] == 0
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


@pytest.mark.parametrize(
    "first",
    [
        {},
        # Finished before the others are looked at, so before the one that fails
        {"state": "releasing", "pool_at_release": 3, "target": 0},
    ],
)
def test_bluevm_hugepagecmd_stale_half_done(host, first):
    # Pages of two sizes, and the second pool cannot be written
    host.builder.hugepage_pool(SIZE, 100, 100)
    host.builder.hugepage_pool(GIB_PAGE, 3, 1)
    big, small = (OTHER, UUID) if first else (UUID, OTHER)
    host.save(
        entry(small),
        entry(big, **{"page_kib": GIB_PAGE, "needed": 3, "added": 3, "target": 3, **first}),
    )
    host.libvirt.domains = [FakeDomain(big, "gone")]
    host.io.raise_on_set = lambda size, _count: errno.EACCES if size == SIZE else None
    messages = _half_done(host, *STALE)
    assert messages[:2] == [
        "VM 'gone' (%s): Returned 3 pages of 1 GiB." % big,
        "2 of the returned pages of 1 GiB are still in use; the kernel frees them when their VM "
        "stops.",
    ]
    assert messages[2].startswith("Cannot change the number of huge pages of 2048 KiB: ")
    assert len(messages) == 3
    assert host.states() == {small: "running"}
    host.io.raise_on_set = None
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith("\nVM %s: Returned 100 pages of 2 MiB.\n" % small)
    assert (host.pool(), host.states()) == ((0, 0, 0), {})


def test_bluevm_hugepagecmd_stale_write_refused_after_a_kept_one(host):
    # The VM of the first ledger starts again while the command waits, so
    # nothing was returned when the second one fails
    host.builder.hugepage_pool(SIZE, 200, 200)
    host.save(entry(), entry(OTHER))
    host.busy(lambda: host.save(entry(created=1000.0)))
    host.io.raise_on_set = errno.EACCES
    obj = host.json(*STALE, "-y")
    assert (obj["exit"], obj["result"]["state"]) == (6, "failed-restored")
    kept, refused = obj["result"]["messages"]
    assert kept == "VM %s: left alone, its ledger changed meanwhile." % UUID
    assert refused.startswith("Cannot change the number of huge pages of 2048 KiB: ")
    assert obj["result"]["manual_steps"] == []
    assert (host.pool(), len(host.states())) == ((200, 200, 0), 2)


def test_bluevm_hugepagecmd_stale_unprivileged(tmp_path):
    host = Host(tmp_path, euid=1000)
    plan_obj = host.plan(*STALE)
    assert plan_obj["complete_view"] is False
    assert plan_obj["notes"] == ["Needs root to check: which pages that is now."]
    assert plan_obj["changes"][0]["details"] == []
    assert not host.libvirt.calls


################
# Setup checks #
################

FITS = {
    24: "Default profile (24 GiB): fits; the host keeps 7.5 GiB of its 32 GiB of memory, and about "
    "3.5 GiB stay available right after the start.",
    16: "Balanced profile (16 GiB): fits; the host keeps 15.5 GiB of its 32 GiB of memory, and "
    "about 11.5 GiB stay available right after the start.",
}
NEEDS_ROOT = "Needs root to check: which pages blueVM added."


def test_bluevm_hugepagecmd_provider_order():
    # Section 4.2: checks 10 and 11, after the kernel parameters
    names = [function for _module, function in hostcli.CHECK_PROVIDERS]
    first = names.index("check_hugetlbfs")
    assert names[first + 1] == "check_hugepages_capacity"
    assert names.index("check_iommu_params") < first < names.index("check_selinux")


def _hugetlbfs(host):
    (result,) = hugepagecmd.check_hugetlbfs(host.env, None)
    assert (result.check_id, result.title) == ("hugetlbfs", "hugetlbfs")
    assert (result.action, result.note) == (None, False)
    return result.status, result.detail, result.advice


@pytest.mark.parametrize(
    ("options", "detail"),
    [
        (["pagesize=2M"], "hugetlbfs: /dev/hugepages (2 MiB)"),
        # Without a size it is the default one
        (["seclabel"], "hugetlbfs: /dev/hugepages (2 MiB)"),
        (
            ["pagesize=1024M", "pagesize=2048K"],
            "hugetlbfs: /dev/hugepages (1 GiB), /dev/hugepages1 (2 MiB)",
        ),
    ],
)
def test_bluevm_hugepagecmd_check_hugetlbfs(host, options, detail):
    host.mount(*options)
    assert _hugetlbfs(host) == ("ok", detail, None)


@pytest.mark.parametrize(
    ("options", "mounts"),
    [([], "No hugetlbfs is mounted."), (["pagesize=1G"], "hugetlbfs: /dev/hugepages (1 GiB)")],
)
def test_bluevm_hugepagecmd_check_hugetlbfs_missing(host, options, mounts):
    host.mount(*options)
    assert _hugetlbfs(host) == (
        "error",
        mounts + "\nlibvirt cannot start a VM with huge pages of 2 MiB.",
        # A reload of virtqemud would not be enough
        "Mount it with 'sudo systemctl unmask dev-hugepages.mount' and 'sudo systemctl start "
        "dev-hugepages.mount'. " + RESTART_LIBVIRT,
    )


def test_bluevm_hugepagecmd_check_no_huge_pages(host):
    _no_huge_pages(host)
    text = "The kernel that runs now does not support huge pages."
    advice = "Start a kernel with huge page support (CONFIG_HUGETLBFS), such as one of Fedora."
    assert _hugetlbfs(host) == ("error", text, advice)
    (result,) = _capacity(host, host.libvirt)
    assert (result.status, result.detail, result.advice) == ("warning", text, None)
    assert not host.libvirt.calls


def _capacity(host, conn):
    """What check "hugepages-capacity" says; it only reads, and takes no lock"""
    host.forget()
    results = hugepagecmd.check_hugepages_capacity(host.env, conn)
    assert {result.check_id for result in results} == {"hugepages-capacity"}
    assert {result.action for result in results} == {None}
    assert not host.io.writes
    assert not host.ledger.writes
    return results


def test_bluevm_hugepagecmd_check_capacity(host):
    # No VM, or none of blueVM: the profiles
    host.libvirt.domains = [FakeDomain(OTHER, "other", xml=domain_xml(OTHER, 64, marker=False))]
    for conn in (None, host.libvirt):
        (result,) = _capacity(host, conn)
        assert (result.status, result.title) == ("ok", "Memory for huge pages")
        assert result.detail == "\n".join(FITS.values())
        assert (result.advice, result.note) == (None, False)
    assert host.libvirt.calls == [libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE, 0]


def test_bluevm_hugepagecmd_check_capacity_unprivileged(tmp_path):
    host = Host(tmp_path, euid=1000)
    (result,) = _capacity(host, host.libvirt)
    # Not a note: something is not known
    assert (result.status, result.note) == ("info", False)
    assert result.detail == "\n".join([FITS[24], FITS[16], NEEDS_ROOT])
    host.builder.meminfo(30 * GIB, 28 * GIB)
    assert _capacity(host, host.libvirt)[0].status == "warning"


def test_bluevm_hugepagecmd_check_capacity_warnings(tmp_path):
    host = Host(tmp_path, 30 * GIB, 18 * GIB)
    (result,) = _capacity(host, None)
    assert result.status == "warning"
    assert result.detail == (
        "Default profile (24 GiB): a start would be refused now (low-memory). 24 GiB of free "
        "memory for 12288 pages of 2 MiB plus about 512 MiB for QEMU are needed; the host has 18 "
        "GiB available and must keep 2 GiB.\n"
        "Balanced profile (16 GiB): a start would be refused now (low-memory). 16 GiB of free "
        "memory for 8192 pages of 2 MiB plus about 512 MiB for QEMU are needed; the host has 18 "
        "GiB available and must keep 2 GiB."
    )
    # Once, although both need it, and the commands as a choice (MEM-1)
    assert result.advice == (
        "Close applications or other VMs, or choose a profile with less memory. "
        "Or reserve the pages right after a restart with one of these commands: "
        "'sudo bluevm-host hugepages alloc --profile default', "
        "'sudo bluevm-host hugepages alloc --profile balanced'."
    )
    host.builder.meminfo(30 * GIB, 28 * GIB)
    (result,) = _capacity(host, None)
    assert result.status == "warning"
    assert result.detail.split("\n")[:2] == [
        "Default profile (24 GiB): fits; the host keeps 5.5 GiB of its 30 GiB of memory, and about "
        "3.5 GiB stay available right after the start.",
        "Default profile (24 GiB): the host would keep only 5.5 GiB of its 30 GiB of memory; at "
        "least 6 GiB are recommended for the desktop, QEMU and Looking Glass.",
    ]
    assert result.advice == "Choose a profile with less memory."
    host.builder.meminfo(24 * GIB, 23 * GIB)
    (result,) = _capacity(host, None)
    assert result.detail.startswith(
        "Default profile (24 GiB): a start would be refused now (host-too-small). 24 GiB of huge "
        "pages plus about 512 MiB for QEMU are needed; the host has 24 GiB of memory and must keep "
        "4 GiB.\nBalanced profile (16 GiB): fits; "
    )
    assert result.advice == "Choose a profile with less memory."


@pytest.mark.parametrize(
    ("gib", "page_kib", "command"),
    [
        (16, SIZE, "alloc --gib 16"),
        # A part of a GiB needs a whole one
        (15 + 2 / 1024, SIZE, "alloc --gib 16"),
        (24, SIZE, "alloc --gib 24"),
        # Pages of the default size are no use to this VM
        (16, GIB_PAGE, "alloc --gib 16 --page-size 1G"),
    ],
)
def test_bluevm_hugepagecmd_check_capacity_reserve(tmp_path, gib, page_kib, command):
    # The PC of the owner with applications open. The advice is to reserve
    # what this VM needs; more would be lost to the desktop.
    host = Host(tmp_path, 32201008, 17 * GIB)
    host.builder.hugepage_pool(GIB_PAGE)
    host.mount("pagesize=2M", "pagesize=1G")
    pages = "<hugepages><page size='%d' unit='KiB'/></hugepages>" % page_kib
    xml = domain_xml(gib=gib, backing=pages)
    host.libvirt.domains = [FakeDomain(UUID, "win11", xml=xml)]
    (result,) = _capacity(host, host.libvirt)
    assert result.detail.startswith("VM 'win11': a start would be refused now (low-memory). ")
    # Nobody chooses a profile for a VM that is there (gui-15)
    assert result.advice == (
        "Close applications or other VMs. Or reserve the pages right after a restart with 'sudo "
        "bluevm-host hugepages %s'." % command
    )
    # The hook says the same when it refuses that start
    prepare = functools.partial(
        qemuhook.prepare_pages, qemuhook.parse_domain(xml), host.io, host.ledger, host.log
    )
    with pytest.raises(HookError) as excinfo:
        prepare()
    assert excinfo.value.code == "low-memory"
    text = (
        "Close applications, or reserve the memory right after the computer started: run 'sudo "
        "bluevm-host hugepages %s'." % command
    )
    assert excinfo.value.message().endswith(text)
    assert hugepagecmd.hook_error_text(excinfo.value).endswith(text)
    # It works
    host.builder.meminfo(32201008, 28 * GIB)
    assert host.run(*command.split(), "-y")[0] == 0
    host.builder.meminfo(32201008, 3 * GIB)
    assert _capacity(host, host.libvirt)[0].detail.startswith("VM 'win11': fits; ")
    assert prepare()["added"] == 0
    # Pages that "alloc" has no option for
    host.builder.hugepage_pool(64)
    host.mount("pagesize=2M", "pagesize=64K")
    xml = domain_xml(backing="<hugepages><page size='64' unit='KiB'/></hugepages>")
    host.libvirt.domains = [FakeDomain(UUID, "win11", xml=xml)]
    (result,) = _capacity(host, host.libvirt)
    assert "(low-memory)" in result.detail
    assert result.advice == "Close applications or other VMs."


def test_bluevm_hugepagecmd_check_capacity_reserve_choice(tmp_path):
    # Every command once and behind the other advice (MEM-1): "alloc" takes
    # only one of them
    host = Host(tmp_path, 32201008, 17 * GIB)
    host.libvirt.domains = [
        FakeDomain(uuid, name, xml=domain_xml(uuid, gib))
        for uuid, name, gib in (
            (UUID, "a", 24),
            (OTHER, "b", 16),
            (THIRD, "c", 64),
            (FOURTH, "d", 16),
        )
    ]
    (result,) = _capacity(host, host.libvirt)
    assert re.findall(r"now \(([a-z-]+)\)", result.detail) == [
        "low-memory",
        "low-memory",
        "host-too-small",
        "low-memory",
    ]
    assert result.advice == (
        "Close applications or other VMs. "
        "Lower the memory of the VM in its details (both values). "
        "Or reserve the pages right after a restart with one of these commands: "
        "'sudo bluevm-host hugepages alloc --gib 24', "
        "'sudo bluevm-host hugepages alloc --gib 16'."
    )
    host.builder.meminfo(32201008, 28 * GIB)
    assert host.run("alloc", "--gib", "16", "-y")[0] == 0
    code, out, _err = host.run("alloc", "--gib", "24", "-y")
    assert (code, "Refused (manual-exists)" in out) == (8, True)


@pytest.mark.parametrize(
    ("mib", "video_kib"),
    [(8490, 0), (24576, 576 * 1024), (24576, 500)],
    ids=["vm", "qemu-gib", "qemu-mib"],
)
def test_bluevm_hugepagecmd_check_capacity_sizes(tmp_path, mib, video_kib):
    # One KiB too little: the numbers never seem to fit, like those of the
    # hook (S6-GUI-2)
    video = "<devices><video><model type='vga' vram='%d'/></video></devices>" % video_kib
    xml = domain_xml(gib=mib / 1024).replace("<devices/>", video)
    needed = (mib + 512) * 1024 + video_kib
    host = Host(tmp_path, 64 * GIB, 64 * GIB)
    host.libvirt.domains = [FakeDomain(UUID, "win11", xml=xml)]
    text = re.compile(
        r"\((?P<code>[a-z-]+)\)\. ([0-9.]+) ([GM])iB of .* plus about ([0-9.]+) ([GM])iB for QEMU "
        r"are needed; the host has ([0-9.]+) (G)iB .* must keep ([0-9.]+) (G)iB\."
    )
    for code, keep in (("host-too-small", 4 * GIB), ("low-memory", 2 * GIB)):
        floor = needed + keep
        host.builder.meminfo(floor - 1 if code == "host-too-small" else 64 * GIB, floor - 1)
        (result,) = _capacity(host, host.libvirt)
        found = text.search(result.detail)
        assert found.group("code") == code
        sizes = [fractions.Fraction(size) for size in found.groups()[1::2]]
        units = [{"G": GIB, "M": 1024}[unit] for unit in found.groups()[2::2]]
        vm, qemu, has, must = [size * unit for size, unit in zip(sizes, units)]
        assert must == keep
        assert floor - 1 - GIB / 10 < has < floor <= vm + qemu + must < floor + GIB / 5
        host.builder.meminfo(64 * GIB if code == "low-memory" else floor, floor)
        assert "VM 'win11': fits; " in _capacity(host, host.libvirt)[0].detail


@pytest.mark.parametrize(
    ("total", "text"),
    [
        (28 * GIB, "a start would be refused now (host-too-small). 24 GiB of huge pages plus "),
        # It starts, and leaves the desktop little
        (30 * GIB, "the host would keep only 5.5 GiB of its 30 GiB of memory; at least 6 GiB "),
    ],
)
def test_bluevm_hugepagecmd_check_capacity_too_big(tmp_path, total, text):
    host = Host(tmp_path, total, total - 2 * GIB)
    host.libvirt.domains = [FakeDomain(UUID, "win11")]
    (result,) = _capacity(host, host.libvirt)
    assert result.status == "warning"
    assert "VM 'win11': " + text in result.detail
    assert result.advice == "Lower the memory of the VM in its details (both values)."


def test_bluevm_hugepagecmd_check_capacity_reserved(host):
    # Reserved pages are there for the next start, whatever is available
    assert host.run(*DEFAULT, "-y")[0] == 0
    host.builder.meminfo(32 * GIB, GIB)
    (result,) = _capacity(host, None)
    assert result.status == "ok"
    assert result.detail.split("\n") == [
        FITS[24].replace("3.5 GiB stay", "512 MiB stay"),
        FITS[16].replace("11.5 GiB stay", "512 MiB stay"),
        "Added for 'bluevm-host hugepages alloc': 12288 pages of 2 MiB, allocated",
    ]


def test_bluevm_hugepagecmd_check_capacity_vms(host):
    # The memory and the pages of each VM of blueVM, from its next XML
    host.builder.hugepage_pool(GIB_PAGE, 2, 2)
    big = "<hugepages><page size='1048576' unit='KiB'/></hugepages>"
    shmem = "<devices><shmem name='looking-glass'><size unit='M'>3072</size></shmem></devices>"
    host.libvirt.domains = [
        FakeDomain(UUID, "win11"),
        FakeDomain(OTHER, "runs", active=True, xml=domain_xml(OTHER, 64)),
        FakeDomain(THIRD, "plain\n[OK]", xml=domain_xml(THIRD, 64, backing="")),
        FakeDomain(FOURTH, "other", xml=domain_xml(FOURTH, 64, marker=False)),
    ]
    (result,) = _capacity(host, host.libvirt)
    assert result.status == "ok"
    # By name, whatever the order of libvirt is
    assert result.detail.split("\n") == [
        "VM 'plain\\x0a[OK]': does not use huge pages.",
        "VM 'runs' runs now.",
        FITS[24].replace("Default profile (24 GiB)", "VM 'win11'"),
    ]
    assert host.libvirt.calls == [libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE, 0]
    # 1 GiB pages, first without a mount for them
    host.libvirt.domains = [FakeDomain(UUID, "win11", xml=domain_xml(backing=big))]
    (result,) = _capacity(host, host.libvirt)
    assert (result.status, result.detail) == (
        "warning",
        "VM 'win11': a start would be refused now (no-hugetlbfs-mount). No hugetlbfs for huge "
        "pages of 1 GiB is mounted.",
    )
    assert result.advice.endswith(RESTART_LIBVIRT)
    host.mount("pagesize=2M", "pagesize=1G")
    (result,) = _capacity(host, host.libvirt)
    # Two of its 24 pages are there
    assert result.detail == FITS[24].replace("Default profile (24 GiB)", "VM 'win11'").replace(
        "3.5 GiB stay", "5.5 GiB stay"
    )
    # Looking Glass memory counts for QEMU
    xml = domain_xml().replace("<devices/>", shmem)
    host.libvirt.domains = [FakeDomain(UUID, "win11", xml=xml)]
    (result,) = _capacity(host, host.libvirt)
    assert "(low-memory)" in result.detail
    assert "plus about 3.5 GiB for QEMU" in result.detail
    # What the hook refuses for the XML alone
    xml = domain_xml(extra="<maxMemory slots='4' unit='KiB'>99999999</maxMemory>")
    host.libvirt.domains = [FakeDomain(UUID, "win11", xml=xml)]
    (result,) = _capacity(host, host.libvirt)
    assert result.status == "warning"
    assert result.detail.startswith(
        "VM 'win11': a start would be refused now (unsupported-memory). VM 'vm-4444' uses "
    )
    assert result.advice is None


def test_bluevm_hugepagecmd_check_capacity_gone_vm(host):
    # A VM that is undefined after the list was made
    host.libvirt.domains = [
        FakeDomain(OTHER, "gone", error=_error(libvirt.VIR_ERR_NO_DOMAIN)),
        FakeDomain(UUID, "win11"),
    ]
    (result,) = _capacity(host, host.libvirt)
    assert result.status == "ok"
    assert result.detail.startswith("VM 'win11': fits; ")


@pytest.mark.parametrize("how", ["list", "xml", "timeout"])
def test_bluevm_hugepagecmd_check_capacity_without_answer(tmp_path, how):
    # The profiles then, but nobody can say OK
    kwargs = {"call_with_deadline": _Deadline(1)} if how == "timeout" else {}
    host = Host(tmp_path, **kwargs)
    error = _error(libvirt.VIR_ERR_RPC)
    reason = "injected \\x1b libvirt error"
    host.libvirt.domains = [FakeDomain(UUID, "win11", error=error if how == "xml" else None)]
    if how == "list":
        host.libvirt.error = (1, error)
    if how == "timeout":
        reason = "libvirt did not answer within %d s." % hostrun.LIBVIRT_DEADLINE_SECONDS
    (result,) = _capacity(host, host.libvirt)
    assert (result.status, result.note) == ("info", False)
    assert result.detail.split("\n") == [
        FITS[24],
        FITS[16],
        "libvirt does not tell which VMs are defined: %s" % reason,
    ]


def test_bluevm_hugepagecmd_check_capacity_ledgers(tmp_path):
    host = Host(tmp_path, 64 * GIB, 60 * GIB)
    host.libvirt.domains = [
        FakeDomain(UUID, "win11", active=True),
        FakeDomain(OTHER, "second", xml=domain_xml(OTHER, 16)),
    ]
    host.prepare()
    host.started()
    host.io.set_in_use(SIZE, DEFAULT_PAGES)
    host.save(manual_entry(page_kib=GIB_PAGE, state="allocating"))
    host.ledger_file(THIRD, "{")
    # The ledgers are read before libvirt is asked, so not this one
    host.libvirt.then = lambda: host.save(entry(FOURTH))
    results = _capacity(host, host.libvirt)
    assert [result.status for result in results] == ["ok"]
    assert results[0].detail.split("\n")[2:] == [
        "Added for VM 'win11' (%s): 12288 pages of 2 MiB, running" % UUID,
        "/run/bluevm/hugepages/%s.json is corrupt (no JSON): ignored, not removed" % THIRD,
        "Added for 'bluevm-host hugepages alloc': 100 pages of 1 GiB, allocating (in progress "
        "right now, or interrupted)",
    ]
    # The memory of the VM that runs is why a second one would not start
    host.ledger.delete(FOURTH)
    host.builder.meminfo(64 * GIB, 17 * GIB)
    (result,) = _capacity(host, host.libvirt)
    assert result.status == "warning"
    lines = result.detail.split("\n")
    assert lines[0].startswith("VM 'second': a start would be refused now (low-memory). ")
    assert lines[1:3] == [
        "In use now, for example by a running VM: 12288 pages of 2 MiB.",
        "VM 'win11' runs now.",
    ]


def test_bluevm_hugepagecmd_check_capacity_stale(host):
    # owner-07: QEMU went without a word to the hook, whose ledger still says
    # "running". Every other program misses that memory, and the command that
    # the check names returns it.
    stale = {"needed": DEFAULT_PAGES, "added": DEFAULT_PAGES, "target": DEFAULT_PAGES}
    host.builder.hugepage_pool(GIB_PAGE, 2, 2)
    host.builder.hugepage_pool(SIZE, DEFAULT_PAGES, DEFAULT_PAGES)
    # One VM is not even defined any more
    host.save(entry(**stale), entry(OTHER, page_kib=GIB_PAGE, needed=2, added=2, target=2))
    host.libvirt.domains = [FakeDomain(UUID, "win11")]
    main, warning = _capacity(host, host.libvirt)
    assert (main.status, main.advice) == ("ok", None)
    # Its next start would use them
    assert main.detail == FITS[24].replace("Default profile (24 GiB)", "VM 'win11'").replace(
        "3.5 GiB stay", "27.5 GiB stay"
    )
    assert (warning.status, warning.note) == ("warning", False)
    assert warning.title == "Huge pages of a VM that does not run are still reserved"
    assert warning.detail.split("\n") == [
        "VM 'win11' (%s) does not run, but 24 GiB of memory (12288 pages of 2 MiB) is still "
        "reserved for it." % UUID,
        "VM %s does not run, but 2 GiB of memory (2 pages of 1 GiB) is still reserved for it."
        % OTHER,
    ]
    command = "sudo bluevm-host hugepages free --stale"
    assert warning.advice == "Run '%s' to return this memory." % command
    assert host.run(*command.split()[3:], "-y")[0] == 0
    assert (host.states(), host.pool(), host.pool(GIB_PAGE)) == ({}, (0, 0, 0), (0, 0, 0))
    assert [result.status for result in _capacity(host, host.libvirt)] == ["ok"]


@pytest.mark.parametrize("answer", ["none", "error", "timeout"])
def test_bluevm_hugepagecmd_check_capacity_unknown_state(tmp_path, answer):
    # Without an answer of libvirt nobody knows whether the VM runs, and the
    # word of the ledger may be an old one. An operation has its own state.
    kwargs = {"call_with_deadline": _Deadline(1)} if answer == "timeout" else {}
    host = Host(tmp_path, **kwargs)
    host.builder.hugepage_pool(SIZE, 300, 300)
    host.save(
        entry(),
        entry(OTHER, state="starting", created=1000.0, page_kib=GIB_PAGE),
        entry(THIRD, state="releasing", pool_at_release=300),
        manual_entry(),
    )
    host.libvirt.error = (0, _error(libvirt.VIR_ERR_RPC))
    (result,) = _capacity(host, None if answer == "none" else host.libvirt)
    assert result.status == ("ok" if answer == "none" else "info")
    assert result.detail.split("\n")[2:6] == [
        "Reserved for VM %s: 100 pages of 2 MiB" % UUID,
        "Reserved for VM %s: 100 pages of 1 GiB" % OTHER,
        "Added for VM %s: 100 pages of 2 MiB, releasing (in progress right now, or interrupted)"
        % THIRD,
        "Added for 'bluevm-host hugepages alloc': 100 pages of 2 MiB, allocated",
    ]


def test_bluevm_hugepagecmd_check_capacity_stale_agrees(tmp_path):
    # The check warns of exactly the pages that "free --stale" would return
    # now, and says "running" of no VM that libvirt does not list
    cases = itertools.product(
        # An operation that is interrupted, a start that is over or not
        [("running", 100.0), ("starting", 100.0), ("starting", 100.5), ("releasing", 100.0)],
        # Its pages, whether it runs, and what a VM that starts now needs
        (0, 100),
        (False, True),
        (None, SIZE, GIB_PAGE),
    )
    found = set()
    for number, case in enumerate(cases):
        (state, created), added, active, other = case
        host = Host(tmp_path / str(number))
        host.builder.hugepage_pool(SIZE, 200, 200)
        at_release = 200 if state == "releasing" else None
        host.save(entry(state=state, created=created, added=added, pool_at_release=at_release))
        if other:
            host.save(entry(OTHER, state="starting", created=999.0, page_kib=other))
        host.libvirt.domains = [FakeDomain(UUID, "win11", active=active)]
        results = _capacity(host, host.libvirt)
        text = "\n".join(result.detail for result in results)
        warned = "VM 'win11' (%s) does not run, but 200 MiB" % UUID in text
        [details] = [change["details"] for change in host.plan(*STALE)["changes"]]
        returned = "VM 'win11' (%s) does not run: return 100 pages of 2 MiB" % UUID in details
        assert warned == returned == (len(results) == 2), case
        # Once, in one of the results
        assert text.count(UUID) == 1, case
        assert active or (", running" in text) is False, case
        found.add(warned)
    assert found == {False, True}


def test_bluevm_hugepagecmd_check_capacity_starting(tmp_path):
    # Free pages that another VM waits for do not count, its own do
    host = Host(tmp_path, 64 * GIB, 30 * GIB)
    host.libvirt.domains = [
        FakeDomain(UUID, "first"),
        FakeDomain(OTHER, "second", xml=domain_xml(OTHER)),
    ]
    host.prepare()
    (result,) = _capacity(host, host.libvirt)
    lines = result.detail.split("\n")
    assert lines[0].startswith("VM 'first': fits; ")
    assert lines[1].startswith("VM 'second': a start would be refused now (low-memory). 24 GiB of ")
    # The hook says the same
    with pytest.raises(HookError) as excinfo:
        host.prepare(OTHER)
    assert excinfo.value.code == "low-memory"
    # Only root knows of the other VM
    user = Host(tmp_path / "user", 64 * GIB, 30 * GIB, euid=1000)
    user.builder.hugepage_pool(SIZE, DEFAULT_PAGES, DEFAULT_PAGES)
    user.libvirt.domains = host.libvirt.domains
    (result,) = _capacity(user, user.libvirt)
    assert result.status == "info"
    assert result.detail.count(": fits; ") == 2


def test_bluevm_hugepagecmd_check_capacity_overcommit(host):
    host.builder.hugepage_pool(SIZE, overcommit=1)
    host.builder.hugepage_pool(GIB_PAGE, overcommit=4)
    results = _capacity(host, None)
    assert [result.status for result in results] == ["ok", "info", "info"]
    for result, pages in zip(results[1:], ("1 page of 2 MiB", "4 pages of 1 GiB")):
        # A note: nothing is missing, so the summary stays "No problems found."
        assert result.note is True
        assert result.title == "Huge pages beyond the pool"
        assert result.detail == (
            "The kernel may add up to %s by itself (nr_overcommit_hugepages). blueVM does not need "
            "them, and its memory checks do not count them." % pages
        )
    assert hostcheck.summarize(results) == ("ok", "No problems found.")


########################
# The whole life of it #
########################


def test_bluevm_hugepagecmd_libvirt(tmp_path):
    # The calls that FakeLibvirt answers, with the libvirt that is installed
    conn = fakes.reference_connect()()
    for uuid, gib in ((UUID, 24), (OTHER, 16)):
        conn.defineXML(domain_xml(uuid, gib))
    conn.defineXML(domain_xml(THIRD, 8, marker=False))
    conn.lookupByUUIDString(OTHER).create()
    host = Host(tmp_path, connect=lambda: conn)
    (result,) = _capacity(host, conn)
    assert result.status == "ok"
    assert [line[:12] for line in result.detail.split("\n")] == ["VM 'vm-4444'", "VM 'vm-5555'"]
    assert ": fits; " in result.detail.split("\n")[0]
    assert result.detail.endswith("VM 'vm-5555' runs now.")
    host.builder.hugepage_pool(SIZE, 200, 200)
    host.save(entry(), entry(OTHER))
    obj = host.json("status", read=True)
    assert [item["name"] for item in obj["ledgers"]] == ["vm-4444", "vm-5555"]
    code, out, _err = host.run(*STALE, "-y")
    assert code == 0
    assert out.endswith("\nVM 'vm-4444' (%s): Returned 100 pages of 2 MiB.\n" % UUID)
    assert host.states() == {OTHER: "running"}
    assert host.pool() == (100, 100, 0)


def test_bluevm_hugepagecmd_with_the_hook(host):
    # Reserve, start, stop, start again without a reservation, lose the
    # release, clean up: the pool ends as it was
    host.builder.hugepage_pool(SIZE, 64, 64)
    available = host.available()
    assert host.run(*DEFAULT, "-y")[0] == 0
    assert host.pool()[0] == DEFAULT_PAGES
    for freed in (0, 0):
        host.prepare()
        host.io.set_in_use(SIZE, DEFAULT_PAGES)
        host.started()
        host.io.set_in_use(SIZE, 0)
        assert host.release()["freed"] == freed
    assert host.run("free", "-y")[0] == 0
    assert host.pool() == (64, 64, 0)
    host.prepare()
    host.started()
    host.clock.set(5000.0)
    # The VM is gone, and libvirt never ran the hook for it
    assert host.run("free", "-y")[1].startswith("Nothing to do.")
    assert host.pool()[0] == DEFAULT_PAGES
    assert host.run(*STALE, "-y")[0] == 0
    assert (host.pool(), host.states()) == ((64, 64, 0), {})
    assert host.available() == available


###############
# Translation #
###############


def _translate(text):
    """A language without a Latin letter; the fields of ``text`` stay"""
    return re.sub(r"(%(?:\(\w+\))?[sd])|[A-Za-z]", lambda match: match.group(1) or "\u00d7", text)


def _translate_plural(one, many, count):
    return _translate(one if count == 1 else many)


def _scenarios(tmp_path):
    """JSON objects of runs that show about every text, and the results of the checks"""
    host = Host(tmp_path, 30 * GIB)
    host.libvirt.domains = [FakeDomain(UUID, "7")]
    big = ("--page-size", "1G")
    objects = [host.plan(*DEFAULT, *big), host.json(*DEFAULT, "-y")]
    host.save(entry(state="allocating"), entry(OTHER))
    objects += [host.json(*argv, "--dry-run") for argv in (DEFAULT, ("free",), STALE)]
    objects += [host.json("status"), host.json("free", "-y"), host.json("free", "-y")]
    objects += [host.json(*STALE, "-y"), host.json(*STALE, "-y")]
    # Refusals with an advice
    host.builder.hugepage_pool(GIB_PAGE)
    objects.append(host.plan("alloc", "--gib", "4", *big))
    objects += [host.plan("alloc", "--gib", gib) for gib in ("25", "28")]
    host.libvirt.error = (0, OSError("7"))
    host.save(entry(), entry(OTHER, state="starting", created=999.0), manual_entry())
    objects += [host.json("status"), host.plan(*STALE), host.plan("free")]
    host.libvirt.error = None
    objects += [host.plan(*STALE), host.json("free", "-y", "--dry-run")]
    host.env.ledger.delete(MANUAL)
    # What can go wrong
    host.io.contiguous_pages = 10
    objects.append(host.json(*BALANCED, "-y"))
    host.io.raise_on_set = errno.EIO
    objects.append(host.json(*BALANCED, "-y"))
    host.busy()
    objects.append(host.json(*BALANCED, "-y"))
    host.leave()
    # Half-way, now that no VM is starting any more
    host.env.ledger.delete(OTHER)
    host.builder.hugepage_pool(SIZE, 200, 200)
    host.save(manual_entry(), manual_entry(page_kib=GIB_PAGE))
    objects.append(host.json("free", "-y"))
    assert objects[-1]["exit"] == hostcli.EXIT_RESTORE_INCOMPLETE
    host.env.ledger.delete(MANUAL)
    host.io.raise_on_set = None
    host.builder.hugepage_pool(SIZE, overcommit=2)
    results = _capacity(host, None) + hugepagecmd.check_hugetlbfs(host.env, None)
    host.libvirt.domains = [
        FakeDomain(UUID, "7", xml=domain_xml(backing="")),
        FakeDomain(OTHER, "8", active=True),
        FakeDomain(THIRD, "9"),
    ]
    host.mount()
    results += _capacity(host, host.libvirt) + hugepagecmd.check_hugetlbfs(host.env, None)
    host.builder.meminfo(24 * GIB, 23 * GIB)
    results += _capacity(host, None)
    host.builder.meminfo(30 * GIB, 10 * GIB)
    results += _capacity(host, None)
    _no_huge_pages(host)
    results += hugepagecmd.check_hugetlbfs(host.env, None) + _capacity(host, None)
    objects += [host.json("status"), host.plan(*DEFAULT)]
    return objects, results


def _strings(value, key=None):
    """(key, string) for the strings of a JSON value; those of a list have its key"""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _strings(item, name)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, key)
    elif isinstance(value, str):
        yield key, value


# The keys of the texts for people; everything else is for programs
TEXT_KEYS = {"summary", "details", "notes", "warnings", "message", "messages", "advice"}
# What a text may have in it that is no language: units, commands, states
WORDS = set("KiB MiB GiB s sudo bluevm host hugepages alloc free stale check".split())
WORDS |= {"starting", "allocating", "running", "releasing", "allocated"}
WORDS |= {"profile", "default", "balanced"}


def test_bluevm_hugepagecmd_translation(tmp_path, monkeypatch):
    # A translation that rewrites every string leaves codes, ids, states,
    # paths and digests as they are (T-19), and no text has English in it
    plain_objects, plain_results = _scenarios(tmp_path / "plain")
    monkeypatch.setattr(builtins, "_", _translate, raising=False)
    monkeypatch.setattr(builtins, "ngettext", _translate_plural, raising=False)
    objects, results = _scenarios(tmp_path / "translated")
    seen, texts = set(), []
    for plain, translated in zip(plain_objects, objects):
        before, after = list(_strings(plain)), list(_strings(translated))
        assert [key for key, _text in before] == [key for key, _text in after]
        for (key, old), (_same, new) in zip(before, after):
            if key in TEXT_KEYS:
                seen.add(key)
                texts.append(new)
            else:
                assert new == old, key
    assert seen == TEXT_KEYS
    for plain, translated in zip(plain_results, results):
        for name in ("check_id", "status", "action", "note"):
            assert getattr(plain, name) == getattr(translated, name)
        texts += [translated.title, translated.detail, translated.advice or ""]
    assert len(results) == len(plain_results)
    # Without UUIDs, mount points, codes and what the system says about a
    # failed write
    names = [r"\b[0-9a-f]{8}(-[0-9a-f]{4,12}){4}", "/dev/hugepages", r"\[Errno 5\] .*_hugepages'"]
    names += [r"\(%s\)" % code for code in qemuhook.MESSAGES]
    for text in texts:
        words = set(re.findall(r"[A-Za-z]+", re.sub("|".join(names), "", text)))
        assert words <= WORDS, text


def test_bluevm_hugepagecmd_constants():
    # The profiles whose names --profile takes
    assert set(plan.PROFILE_VM_GIB) == {"default", "balanced"}
    assert hugepagecmd.PAGE_SIZES == {"2M": SIZE, "1G": GIB_PAGE}
