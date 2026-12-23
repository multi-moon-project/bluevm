# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The libvirt qemu hook (section 7 of docs/rancangan/FASE4-BLUEVM-HOST.md) on
fake hosts: SimKernel plays the huge page pools and the ledgers are files
below the fake root. Only the proofs of section 7.9 start processes, and
those are sys.executable. The domains go through libvirt only in a private
test-driver connection.
"""

import ast
import collections
import contextlib
import errno
import fcntl
import fractions
import functools
import io
import itertools
import json
import math
import os
import random
import re
import shutil
import stat
import string
import subprocess
import sys
import types
import xml.etree.ElementTree as ET

import libvirt
import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import SimulatedCrash
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import detect, hostfs, hostrun, plan, profile, qemuhook
from virtinst.bluevm.qemuhook import HookError, HookTripwire, Pool

HOOK_FILE = os.path.join(utils.TOPDIR, "virtinst", "bluevm", "qemuhook.py")
COMPAREDIR = os.path.join(utils.DATADIR, "bluevm", "compare")
TESTDRIVERDIR = os.path.join(utils.DATADIR, "testdriver")

GIB = 1048576
# The huge pages of the reference host
SIZE = 2048
GIB_PAGE = 1048576
# The pages of the golden profiles with 24 and 16 GiB
DEFAULT_PAGES = 12288
INSTALL_PAGES = 8192

# The VM of the golden profiles, and two others
UUID = "00000000-1111-2222-3333-444444444444"
OTHER = "00000000-1111-2222-3333-555555555555"
THIRD = "00000000-1111-2222-3333-666666666666"
MANUAL = "manual-2048"

RTX = fakes.SysfsBuilder.RTX
RTX_AUDIO = fakes.SysfsBuilder.RTX_AUDIO
IGPU = fakes.SysfsBuilder.IGPU
NVME = fakes.SysfsBuilder.NVME
USB = fakes.SysfsBuilder.USB
NIC = fakes.SysfsBuilder.NIC

# The key capabilities of a full keyboard
KEYBOARD_KEYS = "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe"

MARKER = "<metadata><bluevm:vm xmlns:bluevm='%s' version='1'/></metadata>" % qemuhook.BLUEVM_XMLNS

# Every operation that libvirt runs a qemu hook for, with its sub-operation
OPERATIONS = [
    ("prepare", "begin"),
    ("start", "begin"),
    ("started", "begin"),
    ("stopped", "end"),
    ("release", "end"),
    ("migrate", "begin"),
    ("restore", "begin"),
    ("reconnect", "begin"),
    ("attach", "begin"),
]


#######################
# Domains and a host  #
#######################


def _golden(name):
    with open(os.path.join(COMPAREDIR, name + ".xml"), encoding="utf-8") as f:
        return f.read()


def _domain(devices="", memory_gib=24, backing="<hugepages/>", uuid=UUID, marker=MARKER, extra=""):
    """The XML of a small VM with blueVM's marker"""
    return (
        "<domain type='test'><name>win11</name><uuid>%s</uuid>%s"
        "<memory unit='KiB'>%d</memory><vcpu>2</vcpu><memoryBacking>%s</memoryBacking>%s"
        "<os><type>hvm</type></os><devices>%s</devices></domain>"
        % (uuid, marker, memory_gib * GIB, backing, extra, devices)
    )


def _address(bdf):
    domain, bus, rest = bdf.split(":")
    slot, function = rest.split(".")
    text = "<address %s domain='0x%s' bus='0x%s' slot='0x%s' function='0x%s'/>"
    return text % ("type='pci'", domain, bus, slot, function)


def _pci(bdf, managed=" managed='no'"):
    return "<hostdev mode='subsystem' type='pci'%s><source>%s</source></hostdev>" % (
        managed,
        _address(bdf).replace("type='pci' ", ""),
    )


def _interface(bdf, managed=" managed='no'"):
    return "<interface type='hostdev'%s><source>%s</source></interface>" % (managed, _address(bdf))


def _nvme_source(bdf, managed=" managed='no'"):
    return "<source type='pci'%s namespace='1'>%s</source>" % (
        managed,
        _address(bdf).replace("type='pci' ", ""),
    )


def _nvme(bdf, managed=" managed='no'"):
    return _disk("nvme", _nvme_source(bdf, managed), "vdn")


def _usb(vendor=None, product=None, address=None):
    source = ""
    if vendor is not None:
        source += "<vendor id='0x%04x'/><product id='0x%04x'/>" % (vendor, product)
    if address is not None:
        source += "<address bus='%d' device='%d'/>" % address
    return "<hostdev mode='subsystem' type='usb'><source>%s</source></hostdev>" % source


def _disk(kind, source, target="vda"):
    return "<disk type='%s' device='disk'>%s<target dev='%s' bus='virtio'/></disk>" % (
        kind,
        source,
        target,
    )


def _block_disk(path, target="vda"):
    return _disk("block", "<source dev='%s'/>" % path, target)


def _file_disk(path, target="vda"):
    return _disk("file", "<source file='%s'/>" % path, target)


def _share(path, readonly=False):
    return (
        "<filesystem type='mount' accessmode='passthrough'><source dir='%s'/>"
        "<target dir='share'/>%s</filesystem>" % (path, "<readonly/>" if readonly else "")
    )


def _scsi(adapter, unit, bus=0, target=0):
    return (
        "<hostdev mode='subsystem' type='scsi'><source><adapter name='%s'/>"
        "<address bus='%d' target='%d' unit='%d'/></source></hostdev>"
        % (adapter, bus, target, unit)
    )


def _reference(builder):
    """The reference host with its GPU ready for a VM"""
    builder.reference_host(fresh=False)
    for bdf in (RTX, RTX_AUDIO):
        builder.bind(bdf, "vfio-pci", "vfio_pci")


def _only_pages(builder):
    """A host with 128 GiB, huge pages and nothing else, for tests that run a lot on it"""
    builder.mkdir("/run")
    builder.meminfo(128 * GIB, 120 * GIB)
    builder.hugepage_pool(SIZE)


class Host:
    """The fake host that ``build(builder)`` makes, with the seams of the hook"""

    def __init__(self, tmp_path, build=_reference, **kwargs):
        self.env = fakes.make_env(tmp_path, **kwargs)
        self.builder = fakes.SysfsBuilder(self.env.root, self.env)
        build(self.builder)
        self.io = self.env.pool_io
        self.ledger = self.env.ledger
        self.log = fakes.ListLog()

    # The hook

    def run(self, operation, xml=None, name="win11", log=None):
        """run_hook() for ``operation`` with the default profile or ``xml``; the exit status"""
        data = (_golden("profile-default") if xml is None else xml).encode("utf-8")
        argv = ["qemu", name, operation, dict(OPERATIONS)[operation], "-"]
        log = self.log if log is None else log
        return qemuhook.run_hook(argv, io.BytesIO(data), io=self.io, ledger=self.ledger, log=log)

    def prepare(self, memory_gib=24, uuid=UUID, **kwargs):
        """prepare_pages() for a small VM"""
        domain = qemuhook.parse_domain(_domain(memory_gib=memory_gib, uuid=uuid, **kwargs))
        return qemuhook.prepare_pages(domain, self.io, self.ledger, self.log)

    def started(self, uuid=UUID):
        qemuhook.mark_started(uuid, self.ledger, self.log)

    def release(self, key=UUID):
        return qemuhook.release_pages(key, self.io, self.ledger, self.log)

    def alloc(self, pages, page_kib=SIZE):
        return qemuhook.alloc_manual(self.io, self.ledger, page_kib, pages, self.log)

    def free(self, page_kib=SIZE):
        return qemuhook.free_manual(self.io, self.ledger, page_kib, self.log)

    def stale(self, *keys):
        """release_stale() for the ledgers of ``keys`` as they are now"""
        candidates = [self.ledger.load(key) for key in keys]
        return qemuhook.release_stale(self.io, self.ledger, candidates, self.log)

    def guard(self, devices):
        """
        The refusals for a VM with ``devices``, as (code, source or bdf,
        what or reason): what guard_domain() gives, after checking that a
        prepare logs the same, ends with 1 only then and writes nothing
        """
        xml = _domain(devices, backing="")
        domain = qemuhook.parse_domain(xml)
        functions = {bdf: self.io.pci_function(bdf) for bdf, _origin, _m in domain.pci_hostdevs}
        errors = qemuhook.guard_domain(
            domain,
            qemuhook.host_inventory(self.io),
            functions,
            qemuhook.classify_sources(domain, self.io),
        )
        log = fakes.ListLog()
        assert self.run("prepare", xml, log=log) == (1 if errors else 0)
        assert [text for level, text in log.lines if level == "error"] == [
            "prepare win11: %s (%s)" % (error.message(), error.code) for error in errors
        ]
        assert not self.writes()
        return [
            (
                error.code,
                error.fields.get("source", error.fields.get("bdf")),
                error.fields.get("what", error.fields.get("reason", error.fields.get("driver"))),
            )
            for error in errors
        ]

    # Its state

    def pool(self, page_kib=SIZE):
        """(persistent, free, surplus) of a pool"""
        pool = self.io.read_pool(page_kib)
        return pool.persistent, pool.free, pool.surplus

    def set_pool(self, nr, page_kib=SIZE, **kwargs):
        """Give the pool ``nr`` pages, free ones, that blueVM knows nothing about"""
        self.builder.hugepage_pool(page_kib, nr, kwargs.pop("free", nr), **kwargs)

    def available(self):
        return self.io.meminfo()["MemAvailable"]

    def local(self, hostpath):
        return self.builder.local(hostpath)

    def writes(self):
        """What the hook wrote, or tried to, the ledger lock included"""
        return self.io.writes + self.ledger.writes

    def ledgers(self):
        """{key: state} of the ledger files, all of them valid"""
        files = self.ledger.files()
        assert not [item.reason for item in files if item.status != "valid"]
        return {item.key: item.entry["state"] for item in files}

    def errors(self):
        return [text for level, text in self.log.lines if level == "error"]


@pytest.fixture(autouse=True)
def _trees_fixture(tmp_path):
    """
    Remove the fake hosts of each test. One has 480 files, and pytest keeps
    the directories of three runs: together more than a small /tmp can hold.
    """
    yield
    shutil.rmtree(tmp_path)


@pytest.fixture(name="host")
def _host_fixture(tmp_path):
    return Host(tmp_path)


def _crash(*_args, **_kwargs):
    raise SimulatedCrash("the hook died here")


#####################################
# Constants, header and messages    #
#####################################


def test_bluevm_qemuhook_constants():
    assert qemuhook.BLUEVM_XMLNS == profile.BLUEVM_XMLNS
    assert qemuhook.HOST_MIN_KIB == plan.HOST_MIN_GIB * GIB
    assert qemuhook.HOST_RECOMMENDED_KIB == plan.HOST_RECOMMENDED_GIB * GIB
    assert qemuhook.VENDOR_NVIDIA == detect.VENDOR_NVIDIA
    # The limits of section 7.1
    assert (qemuhook.HOOK_FORMAT, qemuhook.LEDGER_FORMAT) == (1, 1)
    assert qemuhook.MIN_AVAILABLE_AFTER_KIB == 2 * GIB
    assert qemuhook.QEMU_OVERHEAD_KIB == 512 * 1024
    assert qemuhook.STALE_STARTING_SECONDS == 900
    assert qemuhook.LOCK_TIMEOUT_SECONDS == 20
    assert qemuhook.STARTED_LOCK_TIMEOUT_SECONDS == 5
    assert qemuhook.MAX_XML_BYTES == 8 * 1024 * 1024
    assert qemuhook.LEDGER_DIR == "/run/bluevm/hugepages"
    assert qemuhook.LOCK_PATH == "/run/bluevm/hugepages.lock"
    assert qemuhook.HANDLED == {("prepare", "begin"), ("started", "begin"), ("release", "end")}
    # The paths that an unprivileged bluevm-host may not read
    assert (qemuhook.LEDGER_DIR, "dir") in hostrun.ROOT_ONLY_PATHS
    # What SimKernel and the tests here count with
    assert qemuhook.pages_needed(24 * GIB, SIZE) == DEFAULT_PAGES


@pytest.mark.parametrize("variable", qemuhook.TEST_ENV_VARS)
def test_bluevm_qemuhook_tripwire_variables(monkeypatch, variable):
    # Each variable alone arms the tripwires of HostFS and of the hook
    for name in qemuhook.TEST_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, "1")
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(hostfs.HostAccessForbidden):
            hostfs.HostFS("/")
    for factory in (qemuhook.PoolIO, qemuhook.Ledger, qemuhook.SyslogLog):
        with fakes.expect_violations("HookTripwire"):
            with pytest.raises(HookTripwire):
                factory()
    assert issubclass(HookTripwire, RuntimeError)


def test_bluevm_qemuhook_production_defaults(monkeypatch):
    # Outside the test suite the defaults work: the hook that libvirt runs
    # gets no others. The recorder refuses every host access, and there is
    # none: "/" itself needs no lookup, and syslog connects later.
    opened, written = [], []
    monkeypatch.setattr(qemuhook.syslog, "openlog", lambda *args: opened.append(args))
    monkeypatch.setattr(qemuhook.syslog, "syslog", lambda *args: written.append(args))
    with pytest.MonkeyPatch.context() as patch:
        recorder = fakes.HostAccessRecorder(patch)
        for name in qemuhook.TEST_ENV_VARS:
            patch.delenv(name, raising=False)
        assert qemuhook.PoolIO().root == qemuhook.Ledger().root == "/"
        log = qemuhook.SyslogLog()
        assert qemuhook.PoolIO().trusted_uid == qemuhook.Ledger().trusted_uid == 0
    assert not recorder.calls
    log.info("some text")
    log.error("other text")
    assert opened == [("bluevm-hook", qemuhook.syslog.LOG_PID, qemuhook.syslog.LOG_DAEMON)]
    assert written == [
        (qemuhook.syslog.LOG_INFO, "some text"),
        (qemuhook.syslog.LOG_ERR, "other text"),
    ]


def test_bluevm_qemuhook_header():
    with open(HOOK_FILE, "rb") as f:
        data = f.read()
    # What install-hooks and check look for (section 6.3)
    assert data.startswith(b"#!/usr/bin/python3 -IB\n# bluevm-hook-format: 1\n")
    lines = data.decode("ascii").splitlines()
    assert lines[2:5] == [
        '# blueVM libvirt qemu hook. Installed by "bluevm-host install-hooks" as',
        '# /etc/libvirt/hooks/qemu.d/bluevm; remove it with "bluevm-host remove-hooks".',
        "# Standard library only. It never calls libvirt and never writes to stdout.",
    ]
    assert lines.count("HOOK_FORMAT = %d" % qemuhook.HOOK_FORMAT) == 1


def test_bluevm_qemuhook_messages():
    codes = {
        "bad-xml",
        "unsupported-memory",
        "no-huge-pages",
        "page-size-unsupported",
        "no-hugetlbfs-mount",
        "host-too-small",
        "low-memory",
        "lock-timeout",
        "alloc-failed",
        "alloc-no-memory",
        "pool-write-failed",
        "restore-incomplete",
        "boot-vga",
        "gpu-in-use-by-host",
        "gpu-in-use-other-maker",
        "host-storage",
        "host-boot-share",
        "host-input",
        "guard-unverified",
        "internal",
    }
    # Those of section 7.8 and four for the "hugepages" commands
    assert set(qemuhook.MESSAGES) == codes | {
        "manual-alloc-failed",
        "manual-alloc-no-memory",
        "manual-exists",
        "vm-starting",
    }
    with open(HOOK_FILE, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    strings = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)]
    for code, (reason, advice) in qemuhook.MESSAGES.items():
        # The table is one place, the code that raises it another
        assert strings.count(code) >= 2, code
        fields = []
        for template in (reason, advice):
            assert "\n" not in template
            assert template == template.strip()
            # A dialog of the Setup tab shows them without "blueVM hook: "
            assert not template[:1].islower(), code
            for _text, field, spec, conversion in string.Formatter().parse(template):
                if field is not None:
                    assert re.match(r"^[a-z]+$", field), (code, field)
                    assert (spec, conversion) == ("", None)
                    fields.append(field)
            for word in ("setsebool", "permissive", "amd_iommu", "nodedev-detach"):
                assert word not in template
            # A VM that exists got its profile long ago (gui-15)
            assert "profile" not in template
            # Each command needs root (gui-3)
            for program in ("bluevm-host", "ausearch"):
                assert template.count(program) == template.count("'sudo %s " % program), code
        values = {field: "<%s>" % field for field in fields}
        error = HookError(code, **values)
        assert all(value in error.message() for value in values.values())
        # What is wrong comes first, and "check" shows only that (gui-16)
        assert error.reason() == reason.format(**values)
        rest = error.message().removeprefix(error.reason())
        assert rest == (" " + advice.format(**values) if advice else "")
        assert reason.endswith(".") or not advice, code


# Long values that a real computer can have, for each text: a VM with a name
# of 40 characters, and "hugepages alloc" with all its options
LONG_NAME = "windows-11-workstation-nvidia-rtx-3070ti"
LONG_COMMAND = "sudo bluevm-host hugepages alloc --gib 24 --page-size 1G"
LONG_DISK = "/dev/disk/by-id/nvme-VENDOR_MODEL_NUMBER_1TB_S0123456789ABCDE-part4"
LONG_UUID = "ledger /run/bluevm/hugepages/%s.json" % UUID
DENIED = "[Errno 13] Permission denied: '/sys/kernel/mm/hugepages/hugepages-%dkB/nr_hugepages'"
LOST_DISK = "cannot find the disk of /home (btrfs /dev/mapper/luks-%s 0:45)" % UUID
LONG_VALUES = {
    "bad-xml": {"error": "mismatched tag: line 1234, column 56"},
    "unsupported-memory": {
        "name": LONG_NAME,
        "feature": "different huge pages for parts of its memory",
    },
    "no-huge-pages": {"name": LONG_NAME},
    "page-size-unsupported": {"size": GIB_PAGE, "sizes": "64, 2048, 32768"},
    "no-hugetlbfs-mount": {"size": GIB_PAGE},
    "host-too-small": {
        "name": LONG_NAME,
        "need": "24.0 GiB",
        "overhead": "544 MiB",
        "floor": "4.0 GiB",
        "total": "27.3 GiB",
    },
    "low-memory": {
        "name": LONG_NAME,
        "need": "26.6 GiB",
        "available": "21.3 GiB",
        "command": LONG_COMMAND,
    },
    "lock-timeout": {"seconds": 20},
    "alloc-failed": {"name": LONG_NAME, "command": LONG_COMMAND},
    "alloc-no-memory": {"name": LONG_NAME, "command": LONG_COMMAND},
    "manual-alloc-failed": {"got": 11000, "wanted": DEFAULT_PAGES, "size": SIZE},
    "manual-alloc-no-memory": {"got": 11000, "wanted": DEFAULT_PAGES, "size": SIZE},
    "manual-exists": {"pages": DEFAULT_PAGES, "size": SIZE},
    "vm-starting": {"size": GIB_PAGE},
    "pool-write-failed": {"size": GIB_PAGE, "error": DENIED % GIB_PAGE},
    "restore-incomplete": {"left": 11000, "size": SIZE, "error": DENIED % SIZE},
    "boot-vga": {"bdf": IGPU},
    "gpu-in-use-by-host": {
        "bdf": RTX,
        "driver": "nova_core",
        "nodes": "card1, controlD65, renderD128",
    },
    "gpu-in-use-other-maker": {
        "bdf": RTX,
        "driver": "amdgpu",
        "nodes": "card1, controlD65, renderD128",
    },
    "host-storage": {
        "source": LONG_DISK,
        "what": "a partition of nvme0n1, which holds /, /home, /boot, /boot/efi, btrfs",
    },
    "host-boot-share": {"source": "/boot/loader/entries"},
    "host-input": {
        "source": "PCI device " + USB,
        "what": "keyboard on USB device fffe:1001, Bluetooth keyboard on USB device fffe:3001",
    },
    "guard-unverified": {
        "source": "PCI device " + NVME,
        "reason": "the disks of the host are not all known (%s)" % LOST_DISK,
    },
    "internal": {
        "error": "the %s is corrupt (bad value of persistent_before) and is not replaced; remove "
        "it by hand" % LONG_UUID
    },
}


@pytest.mark.parametrize("code", sorted(qemuhook.MESSAGES))
def test_bluevm_qemuhook_message_length(code):
    # gui-3: the Run button of virt-manager shows 512 characters, and the
    # advice comes last. Before the message are its own words and libvirt's.
    before = (
        "Error starting domain: Hook script execution failed: internal error: Child process "
        "(LC_ALL=C PATH=/usr/local/bin:/usr/bin USER=root /etc/libvirt/hooks/qemu.d/bluevm %s "
        "prepare begin -) unexpected exit status 1: blueVM hook: "
    )
    assert len(LONG_NAME) == 40
    assert 512 - len(before % LONG_NAME) == 250
    assert len(HookError(code, **LONG_VALUES[code]).message()) < 250


def test_bluevm_qemuhook_message_fields():
    # Every HookError has the fields that its text names, or showing it
    # would fail in the middle of a "started"
    with open(HOOK_FILE, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    raised = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "HookError":
            if not isinstance(node.args[0], ast.Constant):
                continue
            code = node.args[0].value
            raised.add(code)
            given = {word.arg for word in node.keywords}
            both = "".join(qemuhook.MESSAGES[code])
            named = {item[1] for item in string.Formatter().parse(both)}
            assert named - {None} <= given, (code, node.lineno)
    # Between these two capacity() chooses
    assert set(qemuhook.MESSAGES) - raised == {"host-too-small", "low-memory"}


def test_bluevm_qemuhook_error():
    # A name or path in a message never breaks the line or the terminal
    error = HookError("host-storage", source="/dev/a\nb\x1b[31m\u202e\udc80", what="x", extra=[1])
    assert error.code == "host-storage"
    assert error.fields["extra"] == [1]
    text = "/dev/a\\x0ab\\x1b[31m\\u202e\\udc80 holds host storage (x)"
    assert error.message().startswith(text)
    assert str(error) == error.message()
    assert "\n" not in str(error)
    assert HookError("lock-timeout", seconds=20).fields == {"seconds": 20}


def test_bluevm_qemuhook_printable():
    # The hook's copy of hostrun.printable()
    chars = "az \x00\n\x1b\x7f\x85\xa0\xad\xe9\u200b\u2028\u202e\u4e2d\udc80\U0001f600\U000e0001"
    texts = [chars] + list(chars)
    texts += ["".join(random.Random(seed).choices(chars, k=20)) for seed in range(50)]
    for text in texts:
        assert qemuhook.printable(text) == hostrun.printable(text)
        assert qemuhook.printable(text).isprintable()
    assert qemuhook.printable(12) == "12"


@pytest.mark.parametrize(
    ("kib", "down", "up"),
    [
        (512 * 1024, "512 MiB", "512 MiB"),
        (512 * 1024 + 1, "512 MiB", "513 MiB"),
        (GIB, "1.0 GiB", "1.0 GiB"),
        (GIB + 1, "1.0 GiB", "1.1 GiB"),
        (28 * GIB + GIB // 2, "28.5 GiB", "28.5 GiB"),
        # The memory of the reference computer
        (32201008, "30.7 GiB", "30.8 GiB"),
    ],
)
def test_bluevm_qemuhook_size_text(kib, down, up):
    size_text = getattr(qemuhook, "_size_text")
    assert (size_text(kib), size_text(kib, up=True)) == (down, up)


##################
# The domain XML #
##################

_LISTS = (
    "pci_hostdevs",
    "usb_hostdevs",
    "block_sources",
    "image_sources",
    "scsi_sources",
    "dir_sources",
    "volume_sources",
    "unchecked",
    "unverified",
)


def _devices(domain):
    """The device lists of a DomainInfo that are not empty"""
    return {name: getattr(domain, name) for name in _LISTS if getattr(domain, name)}


def _values(domain):
    return {name: getattr(domain, name) for name in vars(domain)}


def _connect():
    """A test-driver connection of its own, unlike test:///default"""
    return libvirt.open("test://" + os.path.join(TESTDRIVERDIR, "empty.xml"))


def _libvirt_xml(conn, xml):
    """``xml`` as libvirt writes it, which is what the hook gets"""
    dom = conn.defineXML(xml)
    try:
        return dom.XMLDesc(0)
    finally:
        dom.undefine()


def test_bluevm_qemuhook_parse_profiles():
    domain = qemuhook.parse_domain(_golden("profile-default"))
    assert _values(domain) == {
        "name": "win11-nvidia",
        "uuid": UUID,
        "memory_kib": 24 * GIB,
        "uses_hugepages": True,
        "page_kib": None,
        "video_kib": 0,
        "shmem_kib": 32 * 1024,
        # 512 MiB for QEMU and the Looking Glass memory
        "overhead_kib": 544 * 1024,
        "pci_hostdevs": [(RTX, "hostdev", False), (RTX_AUDIO, "hostdev", False)],
        "usb_hostdevs": [],
        "block_sources": [],
        "image_sources": [],
        "scsi_sources": [],
        "dir_sources": [],
        "volume_sources": [],
        "unchecked": [],
        "unverified": [],
    }
    install = qemuhook.parse_domain(_golden("profile-install"))
    assert install.memory_kib == 16 * GIB
    assert install.uses_hugepages
    assert [path for path, _origin in install.image_sources] == [
        "/pool-dir/testvol1.img",
        "/pool-dir/iso-vol",
        "/pool-dir/testvol2.img",
    ]


def test_bluevm_qemuhook_parse_libvirt():
    # The hook gets libvirt's XML and "check" the same, so both forms of a
    # profile give one result
    conn = _connect()
    try:
        for name, vram in (("profile-default", 0), ("profile-install", 16 * 1024)):
            ours = _golden(name)
            theirs = _libvirt_xml(conn, ours)
            assert theirs != ours
            assert qemuhook.find_marker(theirs.encode()) is True
            expected = _values(qemuhook.parse_domain(ours))
            # libvirt fills in the video memory of the install profile's VGA
            # adapter, which virtinst leaves to it
            expected["video_kib"] += vram
            expected["overhead_kib"] += vram
            assert _values(qemuhook.parse_domain(theirs.encode())) == expected
    finally:
        conn.close()


# id: (device XML, the lists that parse_domain() fills)
DEVICES = {
    "pci": (_pci(RTX), {"pci_hostdevs": [(RTX, "hostdev", False)]}),
    # Decimal, hexadecimal and octal, as in C
    "pci-number-forms": (
        "<hostdev mode='subsystem' type='pci' managed='no'><source>"
        "<address domain='0' bus='010' slot='0x1F' function='07'/></source></hostdev>",
        {"pci_hostdevs": [("0000:08:1f.7", "hostdev", False)]},
    ),
    "pci-managed": (_pci(RTX, " managed='yes'"), {"pci_hostdevs": [(RTX, "hostdev", True)]}),
    "pci-managed-absent": (_pci(RTX, ""), {"pci_hostdevs": [(RTX, "hostdev", False)]}),
    "interface": (_interface(NIC), {"pci_hostdevs": [(NIC, "interface", False)]}),
    "interface-managed": (
        _interface(NIC, " managed='yes'"),
        {"pci_hostdevs": [(NIC, "interface", True)]},
    ),
    "interface-managed-absent": (
        _interface(NIC, ""),
        {"pci_hostdevs": [(NIC, "interface", False)]},
    ),
    "interface-network": ("<interface type='network'><source network='default'/></interface>", {}),
    # libvirt takes this controller from its host driver whatever the XML says
    "nvme": (_nvme(NVME), {"pci_hostdevs": [(NVME, "disk nvme", True)]}),
    "nvme-managed": (
        _nvme(NVME, " managed='yes'"),
        {"pci_hostdevs": [(NVME, "disk nvme", True)]},
    ),
    "nvme-managed-absent": (_nvme(NVME, ""), {"pci_hostdevs": [(NVME, "disk nvme", True)]}),
    "nvme-backing": (
        "<disk type='file' device='disk'><source file='/var/top.qcow2'/><backingStore type='nvme'>"
        "<format type='raw'/>%s<backingStore/></backingStore><target dev='vda' bus='virtio'/>"
        "</disk>" % _nvme_source(NVME),
        {
            "image_sources": [("/var/top.qcow2", "disk")],
            "pci_hostdevs": [(NVME, "disk nvme", True)],
        },
    ),
    "usb-product": (_usb(0x046D, 0xC52B), {"usb_hostdevs": [(0x046D, 0xC52B, None, None)]}),
    "usb-address": (_usb(address=(1, 2)), {"usb_hostdevs": [(None, None, 1, 2)]}),
    "usb-both": (
        _usb(0x046D, 0xC52B, (1, 2)),
        {"usb_hostdevs": [(0x046D, 0xC52B, 1, 2)]},
    ),
    "block": (_block_disk("/dev/sdb"), {"block_sources": [("/dev/sdb", "disk")]}),
    "file-in-dev": (_file_disk("/dev/sdb1"), {"block_sources": [("/dev/sdb1", "disk")]}),
    "file": (_file_disk("/var/a.img"), {"image_sources": [("/var/a.img", "disk")]}),
    "file-dev-prefix": (_file_disk("/devel/a"), {"image_sources": [("/devel/a", "disk")]}),
    "cdrom-empty": ("<disk type='file' device='cdrom'><target dev='sda' bus='sata'/></disk>", {}),
    "volume": (
        _disk("volume", "<source pool='default' volume='win.img'/>"),
        {
            "volume_sources": [("default", "win.img")],
            "unchecked": [("volume win.img of pool default", "disk volume")],
        },
    ),
    "network": (
        _disk("network", "<source protocol='nbd' name='x'><host name='h'/></source>"),
        {"unchecked": [("nbd:x", "disk network")]},
    ),
    "dir": (
        _disk("dir", "<source dir='/srv'/>"),
        {"unverified": [("a disk of type 'dir'", "disk")]},
    ),
    "vhostuser": (
        _disk("vhostuser", "<source type='unix' path='/run/blk.sock'/>"),
        {"unverified": [("a disk of type 'vhostuser'", "disk")]},
    ),
    "vhostvdpa": (
        _disk("vhostvdpa", "<source dev='/dev/vhost-vdpa-0'/>"),
        {"unverified": [("a disk of type 'vhostvdpa'", "disk")]},
    ),
    "backing-chain": (
        "<disk type='file' device='disk'><source file='/var/top.qcow2'/>"
        "<backingStore type='file'><format type='qcow2'/><source file='/var/base.qcow2'/>"
        "<backingStore type='block'><format type='raw'/><source dev='/dev/sdb'/>"
        "<backingStore/></backingStore></backingStore><target dev='vda' bus='virtio'/></disk>",
        {
            "image_sources": [("/var/top.qcow2", "disk"), ("/var/base.qcow2", "disk")],
            "block_sources": [("/dev/sdb", "disk")],
        },
    ),
    "scsi": (_scsi("scsi_host2", 3, 0, 1), {"scsi_sources": [("scsi_host2", 0, 1, 3)]}),
    "iscsi": (
        "<hostdev mode='subsystem' type='scsi'><source protocol='iscsi' name='iqn.x/1'>"
        "<host name='h' port='3260'/></source></hostdev>",
        {"unchecked": [("iscsi:iqn.x/1", "hostdev")]},
    ),
    "storage": (
        "<hostdev mode='capabilities' type='storage'><source><block>/dev/sdb</block></source>"
        "</hostdev>",
        {"block_sources": [("/dev/sdb", "hostdev storage")]},
    ),
    "misc": (
        "<hostdev mode='capabilities' type='misc'><source><char>/dev/input/event3</char></source>"
        "</hostdev>",
        {"unverified": [("a host device of type 'misc' (capabilities)", "hostdev")]},
    ),
    "mdev": (
        "<hostdev mode='subsystem' type='mdev' model='vfio-pci'><source>"
        "<address uuid='00000000-1111-2222-3333-666666666666'/></source></hostdev>",
        {"unverified": [("a host device of type 'mdev' (subsystem)", "hostdev")]},
    ),
    "share": (_share("/srv"), {"dir_sources": [("/srv", False)]}),
    "share-readonly": (_share("/boot", readonly=True), {"dir_sources": [("/boot", True)]}),
    "filesystem-block": (
        "<filesystem type='block'><source dev='/dev/sdb1'/><target dir='x'/></filesystem>",
        {"block_sources": [("/dev/sdb1", "filesystem")]},
    ),
    "filesystem-file": (
        "<filesystem type='file'><source file='/srv/fs.img'/><target dir='x'/></filesystem>",
        {"image_sources": [("/srv/fs.img", "filesystem")]},
    ),
    "input": ("<input type='tablet' bus='usb'/>", {}),
    "input-evdev": (
        "<input type='evdev'><source dev='/dev/input/event3' grab='all'/></input>",
        {"unchecked": [("input device /dev/input/event3", "input")]},
    ),
    "input-passthrough": (
        "<input type='passthrough' bus='virtio'><source evdev='/dev/input/event3'/></input>",
        {"unchecked": [("input device /dev/input/event3", "input")]},
    ),
    "tpm": ("<tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>", {}),
    "tpm-passthrough": (
        "<tpm model='tpm-crb'><backend type='passthrough'><device path='/dev/tpm1'/></backend>"
        "</tpm>",
        {"unchecked": [("TPM device /dev/tpm1", "tpm")]},
    ),
    # libvirt takes this one when the XML names none
    "tpm-passthrough-default": (
        "<tpm model='tpm-tis'><backend type='passthrough'/></tpm>",
        {"unchecked": [("TPM device /dev/tpm0", "tpm")]},
    ),
}


@pytest.mark.parametrize("name", DEVICES)
def test_bluevm_qemuhook_parse_devices(name):
    devices, expected = DEVICES[name]
    assert _devices(qemuhook.parse_domain(_domain(devices))) == expected


@pytest.mark.parametrize("name", DEVICES)
def test_bluevm_qemuhook_parse_devices_libvirt(name):
    # libvirt's form of the same devices, which is what the hook reads
    devices, expected = DEVICES[name]
    conn = _connect()
    try:
        domain = qemuhook.parse_domain(_libvirt_xml(conn, _domain(devices)))
    finally:
        conn.close()
    assert _devices(domain) == expected


@pytest.mark.parametrize(
    ("devices", "expected"),
    [
        # Without the attributes that libvirt always writes
        ("<hostdev type='pci'><source>%s</source></hostdev>" % _address(RTX), "pci_hostdevs"),
        ("<disk><source file='/a.img'/><target dev='vda'/></disk>", "image_sources"),
        # Names in other forms
        (_file_disk("//dev//sdb"), "block_sources"),
        (_file_disk("/srv/../dev/sdb"), "block_sources"),
        (_file_disk("/dev/../srv/a.img"), "image_sources"),
        # Nothing tells which device it is
        ("<disk type='nvme'><source type='pci' namespace='1'/></disk>", "unverified"),
        ("<disk type='nvme'><target dev='vda'/></disk>", "unverified"),
        (_nvme(NVME).replace("type='pci'", "type='other'"), "unverified"),
        ("<interface type='hostdev'><source/></interface>", "unverified"),
        (
            "<interface type='hostdev'><source><address type='usb' bus='0' device='2'/></source>"
            "</interface>",
            "unverified",
        ),
        ("<hostdev mode='subsystem' type='pci'><source/></hostdev>", "unverified"),
        ("<hostdev mode='subsystem' type='pci'/>", "unverified"),
        # libvirt 12 takes a bus with a port, which only it can resolve
        (
            "<hostdev mode='subsystem' type='usb'><source><address bus='1' port='2'/></source>"
            "</hostdev>",
            "unverified",
        ),
        (
            "<hostdev mode='subsystem' type='usb'><source><vendor id='0x1'/></source></hostdev>",
            "unverified",
        ),
        ("<hostdev mode='subsystem' type='scsi'><source/></hostdev>", "unverified"),
        ("<hostdev mode='subsystem' type='scsi_host'><source/></hostdev>", "unverified"),
        ("<hostdev mode='capabilities' type='storage'><source/></hostdev>", "unverified"),
        ("<hostdev mode='capabilities' type='net'><source/></hostdev>", "unverified"),
        ("<hostdev mode='other' type='pci'><source/></hostdev>", "unverified"),
        # Shared without a path that the hook could check
        ("<filesystem type='ram'><source usage='1'/><target dir='x'/></filesystem>", "unchecked"),
        ("<filesystem type='mount'><source socket='/s'/></filesystem>", "unchecked"),
    ],
)
def test_bluevm_qemuhook_parse_unusual(devices, expected):
    found = _devices(qemuhook.parse_domain(_domain(devices)))
    assert list(found) == [expected]
    assert len(found[expected]) == 1


def test_bluevm_qemuhook_parse_mirror_and_data_file():
    # Other layers below a disk that libvirt gives to the VM too
    devices = (
        "<disk type='file' device='disk'><source file='/srv/a.qcow2'>"
        "<dataStore type='block'><format type='raw'/><source dev='/dev/sdb'/></dataStore></source>"
        "<mirror type='block' job='copy'><source dev='/dev/sdc'/></mirror>"
        "<target dev='vda' bus='virtio'/></disk>"
    )
    domain = qemuhook.parse_domain(_domain(devices))
    assert _devices(domain) == {
        "image_sources": [("/srv/a.qcow2", "disk")],
        "block_sources": [("/dev/sdb", "disk"), ("/dev/sdc", "disk")],
    }


def test_bluevm_qemuhook_parse_overhead():
    # SEC-07: the video and the shared memory come on top of QEMU's own
    devices = (
        "<video><model type='qxl' ram='65536' vram='32768' vram64='1024' vgamem='16384'/></video>"
        "<video><model type='virtio'/></video>"
        "<shmem name='a'><size unit='M'>64</size></shmem>"
        "<shmem name='b'><size>4096</size></shmem>"
    )
    domain = qemuhook.parse_domain(_domain(devices))
    assert domain.video_kib == 65536 + 32768 + 1024 + 16384
    assert domain.shmem_kib == 64 * 1024 + 4
    assert domain.overhead_kib == 512 * 1024 + domain.video_kib + domain.shmem_kib
    assert domain.overhead_kib == qemuhook.overhead_kib(domain)


# Unit: how many bytes, times 3000, in KiB, rounded up
UNITS = {
    None: 3000,
    "": 3000,
    "b": 3,
    "bytes": 3,
    "byte": 3,
    "KB": 2930,
    "k": 3000,
    "K": 3000,
    "KiB": 3000,
    "MB": 2929688,
    "M": 3000 * 1024,
    "MiB": 3000 * 1024,
    "GB": 2929687500,
    "G": 3000 * GIB,
    "GiB": 3000 * GIB,
    "TB": 2929687500000,
    "TiB": 3000 * 1024 * GIB,
    "PiB": 3000 * GIB * GIB,
}


def test_bluevm_qemuhook_to_kib():
    for unit, expected in UNITS.items():
        assert qemuhook.to_kib("3000", unit) == expected, unit
        assert qemuhook.to_kib(3000, unit) == expected, unit
        if unit:
            assert qemuhook.to_kib(" 3000\n", unit.upper()) == expected, unit
    assert qemuhook.to_kib(1, "b") == qemuhook.to_kib(1024, "b") == 1
    assert qemuhook.to_kib(1025, "b") == 2
    assert qemuhook.to_kib(0, "GiB") == 0
    assert qemuhook.to_kib(1, "EiB") == 2**50
    assert qemuhook.to_kib(1, "EB") == 976562500000000
    # Sizes are decimal, unlike the numbers of addresses
    assert qemuhook.to_kib("020", "KiB") == 20
    for value in ("", None, "0x10", "1.5", "-1", "+1", "1 2", "\u0661"):
        with pytest.raises(HookError, match="is not a number") as excinfo:
            qemuhook.to_kib(value, "KiB")
        assert excinfo.value.code == "bad-xml"
    for unit in ("Ki", "zz", "kbit", "kibb"):
        with pytest.raises(HookError, match="unknown unit '%s'" % unit) as excinfo:
            qemuhook.to_kib(1, unit)
        assert excinfo.value.code == "bad-xml"


def test_bluevm_qemuhook_to_kib_libvirt():
    # libvirt's own table, through its test driver
    conn = _connect()
    try:
        for unit in [unit for unit in UNITS if unit] + ["m", "kib", "EB", "EiB"]:
            for value in ("3", "0007", "2999"):
                if qemuhook.to_kib(value, unit) >= 2**53:
                    # More bytes than its 64 bits hold
                    continue
                size = "<memory unit='%s'>%s</memory>" % (unit, value)
                xml = _domain(backing="").replace("<memory unit='KiB'>25165824</memory>", size)
                assert size in xml
                memory = ET.fromstring(_libvirt_xml(conn, xml)).find("memory")
                assert memory.get("unit") == "KiB"
                assert qemuhook.to_kib(value, unit) == int(memory.text), (unit, value)
    finally:
        conn.close()


def test_bluevm_qemuhook_pages_needed():
    assert qemuhook.pages_needed(24 * GIB, 2048) == 12288
    assert qemuhook.pages_needed(16 * GIB, 2048) == 8192
    assert qemuhook.pages_needed(24 * GIB, GIB_PAGE) == 24
    # The last page may be partly used
    assert qemuhook.pages_needed(24 * GIB + 1, 2048) == 12289
    assert qemuhook.pages_needed(2049, 2048) == qemuhook.pages_needed(4096, 2048) == 2
    assert qemuhook.pages_needed(1, 2048) == 1
    assert qemuhook.pages_needed(0, 2048) == 0


@pytest.mark.parametrize(
    ("backing", "uses", "page_kib"),
    [
        ("", False, None),
        ("<locked/>", False, None),
        ("<hugepages/>", True, None),
        ("<hugepages><page size='2048' unit='KiB'/></hugepages>", True, 2048),
        ("<hugepages><page size='1' unit='GiB'/></hugepages>", True, GIB_PAGE),
        ("<hugepages><page size='1048576'/></hugepages>", True, GIB_PAGE),
    ],
)
def test_bluevm_qemuhook_parse_backing(backing, uses, page_kib):
    domain = qemuhook.parse_domain(_domain(backing=backing))
    assert (domain.uses_hugepages, domain.page_kib) == (uses, page_kib)


@pytest.mark.parametrize(
    ("kwargs", "feature"),
    [
        ({"extra": "<maxMemory slots='4' unit='KiB'>33554432</maxMemory>"}, "hot-plug"),
        ({"devices": "<memory model='dimm'><target/></memory>"}, "hot-plug"),
        ({"backing": "<hugepages><page size='2048' nodeset='0'/></hugepages>"}, "for parts"),
        (
            {"backing": "<hugepages><page size='2048'/><page size='1048576'/></hugepages>"},
            "for parts",
        ),
        # Also without huge pages
        ({"extra": "<maxMemory slots='4'>33554432</maxMemory>", "backing": ""}, "hot-plug"),
    ],
)
def test_bluevm_qemuhook_unsupported_memory(host, capsys, kwargs, feature):
    xml = _domain(**kwargs)
    with pytest.raises(HookError, match=feature) as excinfo:
        qemuhook.parse_domain(xml)
    assert excinfo.value.code == "unsupported-memory"
    assert excinfo.value.fields["name"] == "win11"
    assert host.run("prepare", xml) == 1
    assert feature in capsys.readouterr().err
    assert not host.writes()


def _replaced(old, new, devices=""):
    xml = _domain(devices)
    assert old in xml, old
    return xml.replace(old, new)


BAD_XML = {
    "uuid-short": (_replaced(UUID, "1234"), "'1234' is not a UUID"),
    "uuid-path": (_replaced(UUID, "../../etc/passwd"), "is not a UUID"),
    "uuid-newline": (_replaced(UUID, UUID + "&#10;x"), "is not a UUID"),
    "uuid-missing": (_replaced("<uuid>%s</uuid>" % UUID, ""), "'' is not a UUID"),
    "memory-missing": (_replaced("<memory unit='KiB'>25165824</memory>", ""), "no <memory>"),
    "memory-text": (_replaced(">25165824<", ">many<"), "'many' is not a number"),
    "memory-unit": (_replaced("unit='KiB'", "unit='pages'"), "unknown unit 'pages'"),
    "page-size": (_domain(backing="<hugepages><page/></hugepages>"), "is not a number"),
    "pci-domain": (_replaced("0x0000", "0x10000", _pci(RTX)), "PCI domain 0x10000 is out of"),
    "pci-bus": (_replaced("bus='0x01'", "bus='0x100'", _pci(RTX)), "PCI bus 0x100 is out of"),
    "pci-slot": (_replaced("slot='0x00'", "slot='0x20'", _pci(RTX)), "PCI slot 0x20 is out of"),
    "pci-function": (
        _replaced("function='0x0'", "function='0x8'", _pci(RTX)),
        "PCI function 0x8 is out of range",
    ),
    "pci-text": (_replaced("bus='0x01'", "bus='xy'", _pci(RTX)), "PCI bus 'xy' is not a number"),
    "pci-negative": (_replaced("bus='0x01'", "bus='-1'", _pci(RTX)), "is not a number"),
    "usb-text": (_replaced("0x0001", "abc", _usb(1, 2)), "USB id 'abc' is not a number"),
    "scsi-unit": (_replaced("unit='3'", "unit='x'", _scsi("scsi_host0", 3)), "unit 'x' is not"),
    "video": (
        _domain("<video><model type='vga' vram='lots'/></video>"),
        "vram 'lots' is not a number",
    ),
    "shmem": (_domain("<shmem name='a'><size unit='M'/></shmem>"), "is not a number"),
    "syntax": (_domain() + "<", "junk after document|not well-formed|unclosed"),
}


@pytest.mark.parametrize("name", BAD_XML)
def test_bluevm_qemuhook_bad_xml(host, capsys, name):
    xml, match = BAD_XML[name]
    with pytest.raises(HookError, match=match) as excinfo:
        qemuhook.parse_domain(xml)
    assert excinfo.value.code == "bad-xml"
    # A blueVM VM that cannot be checked does not start
    assert host.run("prepare", xml) == 1
    err = capsys.readouterr().err
    assert err.startswith("blueVM hook: The domain XML from libvirt cannot be checked: ")
    assert err.count("\n") == 1
    assert not host.writes()


def test_bluevm_qemuhook_bad_xml_forms():
    for data, match in (
        ("<domain><uuid>x</uuid>", "no element found|unclosed"),
        ("<domainsnapshot/>", "the root element is 'domainsnapshot'"),
        ("<!DOCTYPE domain><domain/>", "document type declaration"),
        ("<!ENTITY a 'b'>", "document type declaration"),
        ("", "no element found"),
        (b"<?xml version='1.0' encoding='nonsense'?><domain/>", "encoding"),
    ):
        with pytest.raises(HookError, match=match) as excinfo:
            qemuhook.parse_domain(data)
        assert excinfo.value.code == "bad-xml"
    # Addresses in every form that libvirt reads are written in one
    address = "<address domain='0' bus='10' slot='0x1F' function='07'/>"
    xml = _domain("<hostdev type='pci'><source>%s</source></hostdev>" % address)
    assert qemuhook.parse_domain(xml).pci_hostdevs == [("0000:0a:1f.7", "hostdev", False)]
    xml = _domain("<hostdev type='pci'><source><address bus='1' slot='0'/></source></hostdev>")
    assert qemuhook.parse_domain(xml).pci_hostdevs == [("0000:01:00.0", "hostdev", False)]
    # An upper-case UUID is the same VM
    upper = "ABCDEF01-1111-2222-3333-444444444444"
    assert qemuhook.parse_domain(_domain(uuid=upper)).uuid == upper.lower()


#############################
# The marker and dispatch   #
#############################


class _Stream(io.RawIOBase):
    """A stdin that gives ``data`` in pieces and knows whether it was read to the end"""

    def __init__(self, data, piece=100000, error=None):
        super().__init__()
        self._stream = io.BytesIO(data)
        self._piece = piece
        self._error = error
        self.ended = False

    def read(self, size=-1):
        assert 0 < size <= 1 << 20, "a read without a limit"
        chunk = self._stream.read(min(size, self._piece))
        if not chunk and self._error:
            raise self._error
        self.ended = not chunk
        return chunk


def _padded(xml, where, size):
    """``xml`` with a comment of ``size`` bytes put before ``where``"""
    assert xml.count(where) == 1
    return xml.replace(where, "<!--%s-->%s" % ("x" * size, where))


FOREIGN = "<metadata><a:vm xmlns:a='urn:other'/></metadata>"
URI_IN_TEXT = "<description>%s</description>" % qemuhook.BLUEVM_XMLNS
TOO_LONG = qemuhook.MAX_XML_BYTES

# id: (XML, find_marker(), whether run_hook() logs something at "started")
MARKERS = {
    "marked": (_domain(), True, True),
    "prefix": (
        _domain(marker=MARKER.replace("bluevm:vm", "x:vm").replace("xmlns:bluevm", "xmlns:x")),
        True,
        True,
    ),
    "no-prefix": (
        _domain(marker="<metadata><vm xmlns='%s'/></metadata>" % qemuhook.BLUEVM_XMLNS),
        True,
        True,
    ),
    "second-in-metadata": (
        _domain(marker=MARKER.replace("<metadata>", "<metadata><b:c xmlns:b='d'/>")),
        True,
        True,
    ),
    "absent": (_domain(marker=""), False, False),
    "foreign": (_domain(marker=FOREIGN), False, False),
    "uri-in-text": (_domain(marker=URI_IN_TEXT), False, False),
    "other-element": (_domain(marker=MARKER.replace(":vm", ":other")), False, False),
    "other-parent": (_domain(marker=MARKER.replace("metadata", "description")), False, False),
    "deeper": (
        _domain(marker=MARKER.replace("metadata>", "metadata><a>", 1).replace("/></", "/></a></")),
        False,
        False,
    ),
    "in-devices": (_domain(MARKER, marker=""), False, False),
    "other-root": (
        _domain().replace("<domain ", "<domainx ").replace("</domain>", "</domainx>"),
        False,
        False,
    ),
    "doctype": ("<!DOCTYPE domain>" + _domain(), None, True),
    "entity": ("<!DOCTYPE d [<!ENTITY a 'b'>]>" + _domain(), None, True),
    "error-before": (_domain().replace("<uuid>", "<uuid"), None, True),
    "error-before-unmarked": (_domain(marker=URI_IN_TEXT).replace("<uuid>", "<uuid"), None, True),
    "error-after": (_domain().replace("</devices>", ""), True, True),
    "error-after-unmarked": (_domain(marker=URI_IN_TEXT).replace("</devices>", ""), None, True),
    "error-after-long": (
        _padded(_domain(), "<metadata>", 300000).replace("</devices>", ""),
        True,
        True,
    ),
    "cut-off": (_domain()[: _domain().index("<memory ")], True, True),
    "cut-off-long": (_padded(_domain(), "<metadata>", 300000)[:-9], True, True),
    "empty": ("", None, False),
}


@pytest.mark.parametrize("name", MARKERS)
def test_bluevm_qemuhook_find_marker(host, name):
    xml, expected, logged = MARKERS[name]
    assert qemuhook.find_marker(xml.encode()) is expected
    # Neither "started" nor "release" ever fails; whoever is not blueVM's is
    # not even logged
    assert host.run("started", xml) == 0
    assert bool(host.log.lines) is logged
    assert not host.writes()


def test_bluevm_qemuhook_marker_unknown(host, capsys):
    # A domain that only may be blueVM's is not blocked
    for name in ("doctype", "entity", "error-before", "error-before-unmarked"):
        host.log.lines.clear()
        assert host.run("prepare", MARKERS[name][0], name="other\n") == 0
        text = "prepare other\\x0a: cannot tell whether other\\x0a is a blueVM domain; not handled"
        assert host.log.lines == [("info", text)]
        # Not even when nothing can be logged
        argv = ["qemu", "other", "prepare", "begin", "-"]
        with fakes.expect_violations("HookTripwire"):
            assert qemuhook.run_hook(argv, io.BytesIO(MARKERS[name][0].encode())) == 0
    assert not host.writes()
    assert capsys.readouterr() == ("", "")


def test_bluevm_qemuhook_marker_stops_early():
    # What follows the marker is not even looked at
    data = _domain().encode()
    end = data.index(b"/></metadata>") + 2
    assert qemuhook.find_marker(data[:end]) is True
    assert qemuhook.find_marker(data[: end - 2]) is None
    assert qemuhook.find_marker(data[:end] + b"\xff\xfe<<<" * 100000) is True


@pytest.mark.parametrize("name", ["error-after", "error-after-long", "cut-off", "cut-off-long"])
def test_bluevm_qemuhook_error_after_marker(host, capsys, name):
    xml = MARKERS[name][0]
    assert host.run("prepare", xml) == 1
    assert capsys.readouterr().err.startswith("blueVM hook: The domain XML from libvirt cannot")
    assert host.errors()[-1].endswith("(bad-xml)")
    # libvirt goes on whatever these say, and a failed one would only log
    for operation in ("started", "release"):
        host.log.lines.clear()
        assert host.run(operation, xml) == 0
        assert host.errors()[-1].endswith("(bad-xml)")
    assert capsys.readouterr() == ("", "")


def test_bluevm_qemuhook_xml_changed_meanwhile(host):
    # What "prepare" refuses does not keep the pages of a VM that has them
    changed = _domain("<disk type='nvme'/>", extra="<maxMemory>1</maxMemory>")
    assert host.run("prepare", _domain()) == 0
    assert host.run("started", changed) == 0
    assert host.ledgers() == {UUID: "running"}
    assert host.run("release", changed) == 0
    assert host.pool() == (0, 0, 0)
    assert not host.ledgers()
    assert not host.errors()
    assert host.run("prepare", changed) == 1


def test_bluevm_qemuhook_oversize(host, capsys):
    # The marker before the limit, the rest after it
    marked = _padded(_domain(backing=""), "<os>", TOO_LONG)
    for operation, status in (("prepare", 1), ("started", 0), ("release", 0)):
        host.log.lines.clear()
        assert host.run(operation, marked) == status
        assert "longer than 8388608 bytes" in host.errors()[0]
        assert ("longer than 8388608 bytes" in capsys.readouterr().err) is bool(status)
    # The marker after the limit, or none: a VM that may be anybody's
    late = _padded(_domain(), "<metadata>", TOO_LONG)
    unmarked = _padded(_domain(marker=""), "<os>", TOO_LONG)
    in_text = _padded(_domain(marker=URI_IN_TEXT), "<os>", TOO_LONG)
    for xml in (late, unmarked, in_text):
        host.log.lines.clear()
        assert host.run("prepare", xml) == 0
        assert not host.errors()
    assert capsys.readouterr() == ("", "")
    assert not host.writes()


def test_bluevm_qemuhook_size_limit(host):
    # Exactly as long as allowed is allowed, one byte more is not
    xml = _domain(backing="")
    padding = TOO_LONG - len(_padded(xml, "<os>", 0))
    assert host.run("prepare", _padded(xml, "<os>", padding)) == 0
    assert host.run("prepare", _padded(xml, "<os>", padding + 1)) == 1


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("size", [0, 3 * TOO_LONG])
def test_bluevm_qemuhook_reads_all(host, operation, size):
    # libvirt never sees a broken pipe, whatever the hook does with the XML
    stream = _Stream(_padded(_domain(marker=""), "<os>", size).encode())
    argv = ["qemu", "win11", *operation, "-"]
    assert qemuhook.run_hook(argv, stream, io=host.io, ledger=host.ledger, log=host.log) == 0
    assert stream.ended


def test_bluevm_qemuhook_stdin_fails(host, capsys):
    # The part that came is no complete domain
    argv = ["qemu", "win11", "prepare", "begin", "-"]
    for error in (OSError(errno.EIO, "read error"), ValueError("closed")):
        stream = _Stream(_domain().encode(), error=error)
        assert qemuhook.run_hook(argv, stream, io=host.io, ledger=host.ledger, log=host.log) == 1
        assert "it is not complete" in capsys.readouterr().err
    assert qemuhook.run_hook(argv, None, io=host.io, ledger=host.ledger, log=host.log) == 0
    assert not host.writes()


@pytest.fixture(name="spies")
def _spies_fixture(monkeypatch):
    """The production objects that run_hook() makes, by name; none works"""
    made = []

    def spy(name):
        def make(*args, **kwargs):
            made.append((name, args, kwargs))
            raise AssertionError("%s was constructed" % name)

        return make

    for name in ("PoolIO", "Ledger", "SyslogLog"):
        monkeypatch.setattr(qemuhook, name, spy(name))
    return made


UNHANDLED = [pair for pair in OPERATIONS if pair not in qemuhook.HANDLED] + [
    # Never seen, or not the one that counts
    ("prepare", "end"),
    ("started", "end"),
    ("release", "begin"),
    ("release", ""),
    ("shutdown", "end"),
    ("", ""),
    ("--self-test", "begin"),
]


@pytest.mark.parametrize("operation", UNHANDLED)
def test_bluevm_qemuhook_unhandled(host, capsys, spies, operation):
    # A failing "reconnect" would kill the running VM (T-18)
    argv = ["qemu", "win11", *operation, "-"]
    for xml in (_golden("profile-default"), "<domain>%s" % qemuhook.BLUEVM_XMLNS, ""):
        stdin = io.BytesIO(xml.encode())
        assert qemuhook.run_hook(argv, stdin) == 0
        stdin = io.BytesIO(xml.encode())
        assert qemuhook.run_hook(argv, stdin, io=host.io, ledger=host.ledger, log=host.log) == 0
    assert not spies
    assert not host.io.calls
    assert not host.writes()
    assert not host.log.lines
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("operation", sorted(qemuhook.HANDLED))
def test_bluevm_qemuhook_unmarked(host, capsys, spies, operation):
    # The VMs of others cost nothing but reading their XML
    argv = ["qemu", "win11", *operation, "-"]
    for name in ("absent", "foreign", "uri-in-text", "other-element", "in-devices", "empty"):
        xml = MARKERS[name][0].encode()
        assert qemuhook.run_hook(argv, io.BytesIO(xml)) == 0
        stdin = io.BytesIO(xml)
        assert qemuhook.run_hook(argv, stdin, io=host.io, ledger=host.ledger, log=host.log) == 0
    # Not even a device that the guard refuses matters
    xml = _domain(_pci(IGPU), marker="").encode()
    assert qemuhook.run_hook(argv, io.BytesIO(xml)) == 0
    assert not spies
    assert not host.io.calls
    assert not host.log.lines
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["qemu"],
        ["qemu", "win11"],
        ["qemu", "win11", "prepare"],
        ["qemu", "--self-test", "x"],
        ["qemu", "win11", "--self-test"],
    ],
)
def test_bluevm_qemuhook_short_argv(capsys, spies, argv):
    assert qemuhook.run_hook(argv, io.BytesIO(_domain().encode())) == 0
    assert not spies
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("marked", [True, False])
def test_bluevm_qemuhook_no_stdout(host, capfd, marked):
    # What a hook prints at "migrate" and "restore" becomes the XML of the
    # VM: nothing here ever writes to fd 1, successful or not
    default = _golden("profile-default")
    if not marked:
        default = default.replace("bluevm:vm", "bluevm:other")
    refused = _domain(_pci(IGPU), marker=MARKER if marked else "")
    for xml, status in ((default, 0), (refused, 1), ("<domain", 0)):
        for operation, sub in OPERATIONS:
            argv = ["qemu", "win11", operation, sub, "-"]
            stdin = io.BytesIO(xml.encode())
            code = qemuhook.run_hook(argv, stdin, io=host.io, ledger=host.ledger, log=host.log)
            assert code == (status if marked and operation == "prepare" else 0)
    out, err = capfd.readouterr()
    assert out == ""
    assert err.count("blueVM hook: ") == err.count("\n") == (1 if marked else 0)
    assert bool(host.log.lines) is marked


def test_bluevm_qemuhook_logs_each_operation(host):
    # "journalctl -t bluevm-hook" shows every prepare that ran (H-10)
    for operation, expected in (
        (
            "prepare",
            "prepare win11: got 12288 huge pages of 2048 KiB (24.0 GiB); added 12288 to the pool",
        ),
        ("started", "started win11: started with 12288 huge pages of 2048 KiB"),
        ("release", "release win11: gave back 12288 huge pages of 2048 KiB"),
    ):
        host.log.lines.clear()
        assert host.run(operation) == 0
        assert host.log.lines == [("info", expected)]
    # Without huge pages, and when there is nothing to release
    for operation, expected in (
        ("prepare", "prepare win11: the VM uses no huge pages"),
        ("started", "started win11: started without huge pages of blueVM"),
        ("release", "release win11: no huge pages to give back"),
    ):
        host.log.lines.clear()
        assert host.run(operation, _domain(backing="")) == 0
        assert host.log.lines == [("info", expected)]
    assert not host.errors()


def test_bluevm_qemuhook_logs_refusal(host, capsys):
    xml = _domain(_pci(IGPU) + _pci(NVME) + _disk("volume", "<source pool='p' volume='v\u202e'/>"))
    assert host.run("prepare", xml, name="a\x1bb") == 1
    levels = [level for level, _text in host.log.lines]
    assert levels == ["info", "error", "error"]
    texts = [text for _level, text in host.log.lines]
    assert texts[0] == "prepare a\\x1bb: not checked: volume v\\u202e of pool p (disk volume)"
    assert texts[1].endswith("and give the VM only an NVIDIA card. (boot-vga)")
    assert texts[2].endswith("(host-storage)")
    # The client gets the first reason, in one line
    err = capsys.readouterr().err
    assert err == "blueVM hook: %s\n" % texts[1][len("prepare a\\x1bb: ") : -len(" (boot-vga)")]


class _BrokenLog:
    def info(self, text):
        raise OSError(errno.EPIPE, "no syslog", text)

    error = info


def test_bluevm_qemuhook_log_fails(host):
    # A log that cannot be written changes nothing
    log = _BrokenLog()
    assert host.run("prepare", log=log) == 0
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.run("started", log=log) == 0
    assert host.run("release", log=log) == 0
    assert host.pool() == (0, 0, 0)
    assert host.run("prepare", _domain(_pci(IGPU)), log=log) == 1


def test_bluevm_qemuhook_internal_error(host, capsys, monkeypatch):
    def broken(*_args):
        raise KeyError("some\nbug")

    monkeypatch.setattr(qemuhook, "guard_domain", broken)
    monkeypatch.setattr(host.ledger, "read", broken)
    assert host.run("prepare") == 1
    assert capsys.readouterr().err == "blueVM hook: Internal error: KeyError: 'some\\nbug'\n"
    # A VM that already runs, or that is gone, is not hurt
    assert host.run("started") == 0
    assert host.run("release") == 0
    assert [text.split(":")[0] for text in host.errors()] == [
        "prepare win11",
        "started win11",
        "release win11",
    ]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("operation", ["prepare", "started", "release"])
def test_bluevm_qemuhook_tripwire_recorded(host, capsys, operation):
    # run_hook() turns the tripwire of a production default into an exit
    # status, but the violation list still has it (R2-tests-NF-C)
    argv = ["qemu", "win11", operation, dict(OPERATIONS)[operation], "-"]
    status = 1 if operation == "prepare" else 0
    for missing in ("log", "io", "ledger"):
        seams = {"io": host.io, "ledger": host.ledger, "log": host.log}
        del seams[missing]
        with fakes.expect_violations("HookTripwire"):
            stdin = io.BytesIO(_golden("profile-default").encode())
            assert qemuhook.run_hook(argv, stdin, **seams) == status
        assert not host.writes()
    err = capsys.readouterr().err
    assert err.count("blueVM hook: Internal error: HookTripwire: ") == 3 * status


def test_bluevm_qemuhook_main(monkeypatch, capsys):
    # main() is all that libvirt starts: run_hook() on the real streams,
    # with the real stdout out of reach
    seen = []

    def run_hook(argv, stdin):
        print("a mistake")
        seen.append((argv, stdin))
        return 7

    stdin = types.SimpleNamespace(buffer=io.BytesIO(b"xml"))
    monkeypatch.setattr(qemuhook, "run_hook", run_hook)
    monkeypatch.setattr(sys, "argv", ["qemu", "win11", "started", "begin", "-"])
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    assert qemuhook.main() == 7
    assert sys.stdout is sys.stderr
    monkeypatch.setattr(sys, "stdin", None)
    assert qemuhook.main() == 7
    assert seen == [(sys.argv, stdin.buffer), (sys.argv, None)]
    assert capsys.readouterr() == ("", "a mistake\n" * 2)


#######################
# Memory of the host  #
#######################


def test_bluevm_qemuhook_meminfo(host):
    text = (
        "MemTotal:       32768 kB\nHugePages_Total:       5\nOdd line\x0cMemFree: 1 kB\n"
        "X: -1 kB\nMemAvailable: 9 kB"
    )
    expected = {"MemTotal": 32768, "HugePages_Total": 5, "MemAvailable": 9}
    assert qemuhook.parse_meminfo(text) == expected
    assert qemuhook.parse_meminfo(None) == qemuhook.parse_meminfo("") == {}
    for reader in (host.io, host.env.hostfs):
        values = qemuhook.read_meminfo(reader)
        assert (values["MemTotal"], values["MemAvailable"]) == (32 * GIB, 28 * GIB)
    # A host that says nothing about its memory gets no VM with huge pages
    for text in ("", "MemTotal: 32768 kB\n", "MemAvailable: 32768 kB\n"):
        host.builder.write("/proc/meminfo", text)
        with pytest.raises(OSError, match="no value for Mem"):
            qemuhook.read_meminfo(host.io)
        assert host.run("prepare") == 1
    assert not host.io.writes


def test_bluevm_qemuhook_pools(host):
    host.builder.hugepage_pool(GIB_PAGE, 8, 5, 3, 2, 1)
    host.builder.mkdir("/sys/kernel/mm/hugepages/other")
    for reader in (host.io, host.env.hostfs):
        pools = qemuhook.read_pools(reader)
        assert sorted(pools) == [SIZE, GIB_PAGE]
        pool = pools[GIB_PAGE]
        values = (pool.nr, pool.free, pool.resv, pool.surplus, pool.overcommit)
        assert values == (8, 5, 3, 2, 1)
        assert (pool.persistent, pool.available) == (6, 2)
    assert repr(pool) == "<Pool nr=8 free=5 resv=3 surplus=2 overcommit=1>"
    host.builder.write("/sys/kernel/mm/hugepages/hugepages-2048kB/free_hugepages", "many\n")
    with pytest.raises(OSError, match="no number"):
        qemuhook.read_pools(host.io)


def test_bluevm_qemuhook_hugetlbfs_mounts(host):
    host.builder.mounts(
        [
            ("proc", "/proc", "proc", "rw"),
            ("hugetlbfs", "/dev/hugepages", "hugetlbfs", "rw,seclabel,relatime,pagesize=2M"),
            ("none", "/mnt/huge\\0401g", "hugetlbfs", "rw,pagesize=1024M,size=1G"),
            ("none", "/mnt/default", "hugetlbfs", "rw,relatime"),
            ("none", "/mnt/k", "hugetlbfs", "pagesize=64K,mode=1777"),
            ("none", "/mnt/g", "hugetlbfs", "pagesize=16G"),
            ("tmpfs", "/tmp", "tmpfs", "rw,pagesize=4M"),
            ("none", "/mnt/no", "hugetlbfs", "rw,xpagesize=4M"),
        ]
    )
    for reader in (host.io, host.env.hostfs):
        assert qemuhook.hugetlbfs_mounts(reader) == [
            ("/dev/hugepages", 2048),
            ("/mnt/huge 1g", GIB_PAGE),
            ("/mnt/default", None),
            ("/mnt/k", 64),
            ("/mnt/g", 16 * GIB_PAGE),
            ("/mnt/no", None),
        ]
    assert host.io.hugetlbfs_mounted(GIB_PAGE)
    assert not host.io.hugetlbfs_mounted(4096)
    # A mount without a size has the default one
    host.builder.mounts([("none", "/mnt/default", "hugetlbfs", "rw")])
    assert host.io.hugetlbfs_mounted(2048)
    assert not host.io.hugetlbfs_mounted(GIB_PAGE)
    host.builder.mounts([("tmpfs", "/tmp", "tmpfs", "rw")])
    assert not host.io.hugetlbfs_mounted(2048)


def _meminfo(total, available):
    return {"MemTotal": total, "MemAvailable": available}


def test_bluevm_qemuhook_capacity():
    pool = Pool(nr=1000, free=700, resv=100, surplus=0, overcommit=0)
    mem = _meminfo(32 * GIB, 28 * GIB)
    result = qemuhook.capacity(mem, pool, 1000, SIZE, 512 * 1024, pending=50)
    assert result == {
        # Of the 700 free pages 100 are reserved; another VM waits for 50
        "shortfall": 450,
        "host_left_kib": 32 * GIB - 1000 * SIZE - 512 * 1024,
        "available_after_kib": 28 * GIB - 450 * SIZE - 512 * 1024,
        "refusal": None,
        "below_recommended": False,
    }
    assert qemuhook.capacity(mem, pool, 600, SIZE, 0)["shortfall"] == 0
    assert qemuhook.capacity(mem, pool, 601, SIZE, 0)["shortfall"] == 1


def test_bluevm_qemuhook_capacity_boundaries():
    empty = Pool(0, 0, 0, 0, 0)
    pages, over = 1000, 4096
    need = pages * SIZE + over

    def result(total=100 * GIB, available=100 * GIB, pool=empty):
        numbers = qemuhook.capacity(_meminfo(total, available), pool, pages, SIZE, over)
        return numbers["refusal"], numbers["below_recommended"]

    # Exactly the floor is enough, one KiB less is not
    assert result(total=4 * GIB + need) == (None, True)
    assert result(total=4 * GIB + need - 1) == ("host-too-small", True)
    assert result(total=6 * GIB + need) == (None, False)
    assert result(total=6 * GIB + need - 1) == (None, True)
    assert result(available=2 * GIB + need) == (None, False)
    assert result(available=2 * GIB + need - 1) == ("low-memory", False)
    # Pages that are there already take nothing from the available memory
    full = Pool(pages, pages, 0, 0, 0)
    assert result(available=0, pool=full) == (None, False)
    assert result(total=4 * GIB + need - 1, pool=full) == ("host-too-small", True)


################
# Huge pages   #
################


def test_bluevm_qemuhook_lifecycle(host):
    before = host.available()
    assert host.pool() == (0, 0, 0)
    assert host.run("prepare") == 0
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.available() == before - 24 * GIB
    entry = host.ledger.load(UUID)
    assert entry == {
        "format": 1,
        "kind": "vm",
        "uuid": UUID,
        "page_kib": SIZE,
        "needed": DEFAULT_PAGES,
        "added": DEFAULT_PAGES,
        "persistent_before": 0,
        "target": DEFAULT_PAGES,
        "pool_at_release": None,
        "state": "starting",
        "created": 1000.0,
        "updated": 1000.0,
    }
    # QEMU takes the pages, then libvirt says that it runs
    host.io.set_in_use(SIZE, DEFAULT_PAGES)
    host.env.boottime.set(1010.0)
    assert host.run("started") == 0
    assert host.ledger.load(UUID) == dict(entry, state="running", updated=1010.0)
    # A second one, as after a restart of virtqemud, changes nothing
    assert host.run("started") == 0
    assert host.ledger.load(UUID) == dict(entry, state="running", updated=1010.0)
    host.io.set_in_use(SIZE, 0)
    assert host.run("release") == 0
    assert host.pool() == (0, 0, 0)
    assert host.available() == before
    assert not host.ledgers()
    assert host.io.writes == [("set", SIZE, DEFAULT_PAGES), ("set", SIZE, 0)]
    # libvirt can run it again: nothing is left to give back
    assert host.run("release") == 0
    assert len(host.io.writes) == 2
    assert not host.errors()


def test_bluevm_qemuhook_release_in_use(host):
    # QEMU may still hold pages at "release": they become surplus, and the
    # kernel frees them when it is gone
    host.prepare()
    host.io.set_in_use(SIZE, DEFAULT_PAGES)
    host.started()
    host.io.set_in_use(SIZE, 5000)
    host.log.lines.clear()
    assert host.release() == {"freed": DEFAULT_PAGES, "page_kib": SIZE}
    assert host.pool() == (0, 0, 5000)
    assert not host.ledgers()
    assert host.log.lines == [
        ("info", "5000 pages are still in use; the kernel frees them later"),
        ("info", "gave back 12288 huge pages of 2048 KiB"),
    ]
    host.io.set_in_use(SIZE, 0)
    assert host.pool() == (0, 0, 0)


def test_bluevm_qemuhook_overcommit(host):
    # Somebody allowed surplus pages, and QEMU takes more than its own: only
    # what the hook added goes back
    host.set_pool(0, overcommit=40)
    assert host.prepare()["added"] == DEFAULT_PAGES
    host.io.set_in_use(SIZE, DEFAULT_PAGES + 10)
    host.started()
    assert host.pool() == (DEFAULT_PAGES, 0, 10)
    assert host.release()["freed"] == DEFAULT_PAGES
    assert host.pool() == (0, 0, DEFAULT_PAGES + 10)
    host.io.set_in_use(SIZE, 0)
    assert host.pool() == (0, 0, 0)


def test_bluevm_qemuhook_surplus_pages(host):
    # A VM that starts while pages of the last one are still in use: those
    # turn into persistent pages, but it needs fresh ones
    host.set_pool(5000, free=0, surplus=5000)
    assert host.pool() == (0, 0, 5000)
    assert host.prepare() == {
        "added": 5000 + DEFAULT_PAGES,
        "needed": DEFAULT_PAGES,
        "page_kib": SIZE,
    }
    assert host.pool() == (5000 + DEFAULT_PAGES, DEFAULT_PAGES, 0)
    # The VM did not get all that came to the pool
    text = "got 12288 huge pages of 2048 KiB (24.0 GiB); added 17288 to the pool"
    assert host.log.lines == [("info", text)]
    host.io.set_in_use(SIZE, DEFAULT_PAGES)
    assert host.pool() == (5000 + DEFAULT_PAGES, 5000, 0)
    host.io.set_in_use(SIZE, 0)
    host.release()
    assert host.pool() == (0, 0, 0)


@pytest.mark.parametrize("ran_out", [False, True])
@pytest.mark.parametrize(
    ("operation", "wanted", "code"),
    [("prepare", DEFAULT_PAGES - 100, "alloc-"), ("alloc", 3000, "manual-alloc-")],
)
def test_bluevm_qemuhook_surplus_pages_fail(host, monkeypatch, operation, wanted, code, ran_out):
    # The numbers of a failure count fresh pages only: neither the surplus
    # pages that turn persistent, nor the free ones that were there before
    host.set_pool(5100, free=100, surplus=5000)
    host.io.contiguous_pages = 2000
    host.io.after_compact_pages = 900
    if ran_out:
        _memory_taken(host, monkeypatch, 2900 * SIZE)
    calls = {"prepare": host.prepare, "alloc": functools.partial(host.alloc, wanted)}
    with pytest.raises(HookError) as excinfo:
        calls[operation]()
    assert excinfo.value.code == code + ("no-memory" if ran_out else "failed")
    assert (excinfo.value.fields["wanted"], excinfo.value.fields["got"]) == (wanted, 2900)
    # The kernel only counts: the 100 pages are free again when the others are
    assert host.pool() == (100, 0, 4900)
    assert not host.ledgers()
    host.io.set_in_use(SIZE, 0)
    assert host.pool() == (100, 100, 0)


def _memory_taken(host, monkeypatch, left):
    """Another program takes all but ``left`` KiB when the kernel starts to make pages"""
    real = host.io.set_persistent

    def set_persistent(page_kib, count):
        if not host.io.writes:
            host.builder.meminfo(32 * GIB, left)
        real(page_kib, count)

    monkeypatch.setattr(host.io, "set_persistent", set_persistent)


def test_bluevm_qemuhook_existing_pages(host):
    # Free pages that are there already are used, and stay
    host.set_pool(1000)
    assert host.prepare()["added"] == DEFAULT_PAGES - 1000
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    host.release()
    assert host.pool() == (1000, 1000, 0)
    # Reserved pages are not free, although nobody uses them yet
    host.set_pool(1000, resv=400)
    assert host.prepare()["added"] == DEFAULT_PAGES - 600
    host.release()
    assert host.pool() == (1000, 1000, 0)


def test_bluevm_qemuhook_manual_pages(host):
    # "hugepages alloc" right after boot: the VM adds nothing
    host.alloc(DEFAULT_PAGES)
    manual = host.ledger.load(MANUAL)
    host.io.writes.clear()
    assert host.run("prepare") == 0
    assert host.ledger.load(UUID)["added"] == 0
    assert host.ledger.load(UUID)["state"] == "starting"
    text = "prepare win11: got 12288 huge pages of 2048 KiB (24.0 GiB); added 0 to the pool"
    assert host.log.lines[-1] == ("info", text)
    assert host.run("started") == 0
    assert host.run("release") == 0
    assert not host.io.writes
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.ledger.load(MANUAL) == manual
    assert host.free() == {"freed": DEFAULT_PAGES, "page_kib": SIZE}
    assert host.pool() == (0, 0, 0)
    assert not host.ledgers()


def test_bluevm_qemuhook_compaction(host):
    # One compaction and one more try, never drop_caches
    host.io.contiguous_pages = 10000
    host.io.after_compact_pages = 3000
    assert host.run("prepare") == 0
    assert host.io.writes == [
        ("set", SIZE, DEFAULT_PAGES),
        ("compact",),
        ("set", SIZE, DEFAULT_PAGES),
    ]
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    assert host.ledgers() == {UUID: "starting"}
    # What was enough at once needs none
    host.release()
    host.io.writes.clear()
    host.prepare()
    assert host.io.writes == [("set", SIZE, DEFAULT_PAGES)]


@pytest.mark.parametrize("foreign", [0, 1000])
def test_bluevm_qemuhook_fragmented(host, capsys, foreign):
    # Still too few after the retry: everything is as before. The log has the
    # numbers, which would make the message too long.
    host.set_pool(foreign)
    before = host.available()
    host.io.contiguous_pages = 10000
    host.io.after_compact_pages = 1000
    assert host.run("prepare") == 1
    wanted = DEFAULT_PAGES - foreign
    assert host.io.writes == [
        ("set", SIZE, DEFAULT_PAGES),
        ("compact",),
        ("set", SIZE, DEFAULT_PAGES),
        ("set", SIZE, foreign),
    ]
    assert host.pool() == (foreign, foreign, 0)
    assert host.available() == before
    assert not host.ledgers()
    err = capsys.readouterr().err
    assert err.startswith(
        "blueVM hook: The free memory is too fragmented to start VM 'win11-nvidia'. Close "
        "applications, or "
    )
    text = "prepare win11: got only 11000 of %d huge pages of 2048 KiB"
    assert host.log.lines[-2] == ("info", text % wanted)
    # libvirt runs "release" after a failed "prepare": it frees nothing
    assert host.run("release") == 0
    assert len(host.io.writes) == 4
    assert host.log.lines[-1] == ("info", "release win11: no huge pages to give back")


@pytest.mark.parametrize(("less", "ran_out"), [(0, False), (1, True), (5 * GIB, True)])
def test_bluevm_qemuhook_memory_runs_out(host, monkeypatch, capsys, less, ran_out):
    # There was enough memory at the check. With ``less`` KiB than all pages
    # need, a memory that is not fragmented would not help either.
    _memory_taken(host, monkeypatch, DEFAULT_PAGES * SIZE - less)
    host.io.contiguous_pages = 10000
    host.io.after_compact_pages = 1000
    assert host.run("prepare") == 1
    got = min(11000, (DEFAULT_PAGES * SIZE - less) // SIZE)
    text = "The free memory is too fragmented to start VM 'win11-nvidia'. "
    if ran_out:
        text = "The memory ran out while VM 'win11-nvidia' was starting. "
    assert capsys.readouterr().err.startswith("blueVM hook: " + text)
    text = "prepare win11: got only %d of 12288 huge pages of 2048 KiB" % got
    assert host.log.lines[-2] == ("info", text)
    assert host.errors()[-1].endswith("(alloc-no-memory)" if ran_out else "(alloc-failed)")
    assert host.pool() == (0, 0, 0)
    assert not host.ledgers()


def test_bluevm_qemuhook_memory_unreadable(host, monkeypatch):
    # The hook looks at the memory once more after a failed try. When it
    # cannot, the pages go back all the same.
    set_persistent, meminfo = host.io.set_persistent, host.io.meminfo

    def broken():
        raise OSError(errno.EIO, "Input/output error", "/proc/meminfo")

    def then_broken(page_kib, count):
        monkeypatch.setattr(host.io, "meminfo", meminfo)
        set_persistent(page_kib, count)
        monkeypatch.setattr(host.io, "meminfo", broken)

    monkeypatch.setattr(host.io, "set_persistent", then_broken)
    host.io.contiguous_pages = 10
    with pytest.raises(HookError) as excinfo:
        host.prepare()
    assert excinfo.value.code == "pool-write-failed"
    assert "/proc/meminfo" in excinfo.value.message()
    assert host.pool() == (0, 0, 0)
    assert not host.ledgers()


def _taken_meanwhile(host, monkeypatch, pages, reserved=0):
    """
    Somebody takes ``pages`` of the pool, and reserves ``reserved`` more,
    while the kernel makes new ones
    """
    real = host.io.set_persistent

    def set_persistent(page_kib, count):
        real(page_kib, count)
        if count:
            host.io.set_in_use(page_kib, pages, reserved=reserved)

    monkeypatch.setattr(host.io, "set_persistent", set_persistent)


@pytest.mark.parametrize(("pages", "reserved"), [(10, 0), (0, 10)])
def test_bluevm_qemuhook_pages_taken_meanwhile(host, monkeypatch, pages, reserved):
    # The pool grew as asked, but somebody else took pages at that moment.
    # Reserved ones still count as free, and yet they are gone too.
    _taken_meanwhile(host, monkeypatch, pages, reserved)
    with pytest.raises(HookError) as excinfo:
        host.prepare()
    assert excinfo.value.code == "alloc-failed"
    fields = excinfo.value.fields
    assert (fields["wanted"], fields["got"]) == (DEFAULT_PAGES, DEFAULT_PAGES - 10)
    assert not host.ledgers()
    # Their 10 pages stay until they are done with them
    assert host.pool() == (0, reserved, 10)


@pytest.mark.parametrize(
    ("pages", "in_use", "got"),
    [(0, 0, 0), (DEFAULT_PAGES + 500, 600, DEFAULT_PAGES - 1100)],
)
def test_bluevm_qemuhook_pool_set_meanwhile(host, monkeypatch, pages, in_use, got):
    # Somebody else sets the pool, lower or higher, while the kernel makes the
    # pages: the text never says less than none, nor that all of them came
    host.set_pool(1000)
    real = host.io.set_persistent

    def set_persistent(page_kib, count):
        real(page_kib, count)
        if count == DEFAULT_PAGES:
            real(page_kib, pages)
            host.io.set_in_use(page_kib, in_use)

    monkeypatch.setattr(host.io, "set_persistent", set_persistent)
    with pytest.raises(HookError) as excinfo:
        host.prepare()
    assert excinfo.value.code == "alloc-failed"
    fields = excinfo.value.fields
    assert (fields["wanted"], fields["got"]) == (DEFAULT_PAGES - 1000, got)
    assert host.pool() == (1000, 1000 - in_use, 0)
    assert not host.ledgers()


@pytest.mark.parametrize("number", [errno.EACCES, errno.EPERM, errno.EINVAL])
def test_bluevm_qemuhook_pool_write_refused(host, capsys, number):
    # As with an SELinux denial: nothing changed, and the text says where
    # to look
    host.set_pool(7)
    host.io.raise_on_set = number
    assert host.run("prepare") == 1
    assert host.pool() == (7, 7, 0)
    assert not host.ledgers()
    err = capsys.readouterr().err
    assert "Cannot change the number of huge pages of 2048 KiB: [Errno %d]" % number in err
    assert "ausearch -m avc -ts recent" in err
    assert host.errors()[-1].endswith("(pool-write-failed)")
    assert host.run("release") == 0
    assert host.pool() == (7, 7, 0)


def test_bluevm_qemuhook_release_refused(host, capsys):
    # The ledger stays, with the pages that are still to be given back
    host.set_pool(7)
    host.prepare()
    host.started()
    host.io.raise_on_set = errno.EACCES
    host.log.lines.clear()
    assert host.run("release") == 0
    assert capsys.readouterr() == ("", "")
    assert len(host.errors()) == 1
    assert host.errors()[0].endswith("shows the denial. (pool-write-failed)")
    assert host.ledgers() == {UUID: "running"}
    assert host.ledger.load(UUID)["added"] == DEFAULT_PAGES - 7
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    with pytest.raises(HookError) as excinfo:
        host.stale(UUID)
    assert excinfo.value.code == "pool-write-failed"
    assert host.ledgers() == {UUID: "running"}
    host.io.raise_on_set = None
    assert host.stale(UUID) == [{"key": UUID, "freed": DEFAULT_PAGES - 7, "kept": None}]
    assert host.pool() == (7, 7, 0)
    assert not host.ledgers()


def test_bluevm_qemuhook_releases_refused(big):
    # SELinux denies more than one, and the pool changes before they can be
    # repeated: each ledger still knows its own pages
    big.set_pool(7)
    big.prepare(16)
    big.io.set_in_use(SIZE, INSTALL_PAGES)
    big.started()
    big.prepare(8, OTHER)
    big.io.set_in_use(SIZE, 0)
    big.io.raise_on_set = errno.EACCES
    for uuid in (UUID, OTHER):
        with pytest.raises(HookError) as excinfo:
            big.release(uuid)
        assert excinfo.value.code == "pool-write-failed"
    assert big.ledgers() == {UUID: "running", OTHER: "running"}
    big.io.raise_on_set = None
    big.alloc(100)
    big.io.raise_on_set = errno.EACCES
    with pytest.raises(HookError):
        big.free()
    assert big.ledgers()[MANUAL] == "allocated"
    big.io.raise_on_set = None
    assert [result["freed"] for result in big.stale(UUID, OTHER)] == [INSTALL_PAGES - 7, 4096]
    assert big.pool() == (107, 107, 0)
    assert big.free()["freed"] == 100
    assert big.pool() == (7, 7, 0)
    assert not big.errors()


def test_bluevm_qemuhook_retry_refused(host):
    # The second write fails: the pages of the first one go back
    host.io.contiguous_pages = 5000
    answers = iter([None, errno.EIO, None])
    host.io.raise_on_set = lambda _page_kib, _count: next(answers)
    with pytest.raises(HookError) as excinfo:
        host.prepare()
    assert excinfo.value.code == "pool-write-failed"
    assert host.pool() == (0, 0, 0)
    assert not host.ledgers()


def test_bluevm_qemuhook_restore_incomplete(host, capsys):
    # Not even giving back works: the ledger stays, and the "release" that
    # libvirt runs after the failed "prepare" tries again
    host.set_pool(7)
    host.io.contiguous_pages = 5000
    host.io.raise_on_set = lambda _page_kib, count: errno.EIO if count == 7 else None
    assert host.run("prepare") == 1
    err = capsys.readouterr().err
    assert "5000 huge pages of 2048 KiB could not be given back" in err
    assert "[Errno %d]" % errno.EIO in err
    assert host.ledgers() == {UUID: "allocating"}
    assert host.pool() == (5007, 5007, 0)
    host.io.raise_on_set = None
    assert host.run("release") == 0
    assert host.pool() == (7, 7, 0)
    assert not host.ledgers()


def test_bluevm_qemuhook_low_memory(host, capsys):
    # 24 GiB, 544 MiB for QEMU and Looking Glass, 2 GiB for the host
    floor = 26 * GIB + 544 * 1024
    host.builder.meminfo(32 * GIB, floor - 1)
    assert host.run("prepare") == 1
    err = capsys.readouterr().err
    # The sum, so nobody has to add: what is missing is the difference
    assert err.startswith(
        "blueVM hook: VM 'win11-nvidia' needs 26.6 GiB of free memory to start; 26.5 GiB are free. "
        "Close applications, or "
    )
    assert host.log.lines[-2] == (
        "info",
        "prepare win11: needs 12288 more huge pages of 2048 KiB, 544 MiB for QEMU and 2.0 GiB for "
        "the host",
    )
    assert host.errors()[-1].endswith("(low-memory)")
    assert not host.io.writes
    assert not host.ledgers()
    host.builder.meminfo(32 * GIB, floor)
    assert host.run("prepare") == 0


@pytest.mark.parametrize("mib", [24576, 24578, 25036, 25088])
def test_bluevm_qemuhook_low_memory_sizes(host, mib):
    # One KiB too little: the text never says that what is there is enough
    need = (mib + 2560) * 1024
    host.builder.meminfo(64 * GIB, need - 1)
    with pytest.raises(HookError) as excinfo:
        host.prepare(mib / 1024)
    match = re.search("needs ([0-9.]+) GiB .*; ([0-9.]+) GiB are free", str(excinfo.value))
    needed, available = (float(size) * GIB for size in match.groups())
    assert need - 1 - GIB / 10 < available < need <= needed < need + GIB / 10
    host.builder.meminfo(64 * GIB, need)
    assert host.prepare(mib / 1024)


@pytest.mark.parametrize("code", ["low-memory", "alloc-failed", "alloc-no-memory"])
@pytest.mark.parametrize(
    ("gib", "page_kib", "default", "options"),
    [
        # What this VM needs, in whole GiB: more would be lost to the desktop
        (24, None, SIZE, "--gib 24"),
        (16, SIZE, SIZE, "--gib 16"),
        (15 + 2 / 1024, None, SIZE, "--gib 16"),
        # Pages of the default size are no use to a VM with others
        (16, GIB_PAGE, SIZE, "--gib 16 --page-size 1G"),
        (16, SIZE, GIB_PAGE, "--gib 16 --page-size 2M"),
        (16, None, GIB_PAGE, "--gib 16"),
        # x86 has no such pages, and "alloc" says which ones it knows
        (16, 64, SIZE, "--gib 16 --page-size 64K"),
    ],
)
def test_bluevm_qemuhook_reserve(host, monkeypatch, capsys, code, gib, page_kib, default, options):
    size = page_kib or default
    available = 28 * GIB if code != "low-memory" else 17 * GIB
    host.builder.meminfo(32 * GIB, available, hugepagesize_kib=default)
    host.builder.hugepage_pool(size)
    host.builder.mounts([("none", "/mnt", "hugetlbfs", "rw,pagesize=%dK" % size)])
    host.io.contiguous_pages = 1
    if code == "alloc-no-memory":
        _memory_taken(host, monkeypatch, GIB)
    backing = "<hugepages/>"
    if page_kib is not None:
        backing = "<hugepages><page size='%d' unit='KiB'/></hugepages>" % page_kib
    assert host.run("prepare", _domain(memory_gib=gib, backing=backing)) == 1
    assert host.errors()[-1].endswith("(%s)" % code)
    # First what helps at once (gui-15)
    advice = (
        " Close applications, or reserve the memory right after the computer started: run 'sudo "
        "bluevm-host hugepages alloc %s'.\n"
    )
    assert capsys.readouterr().err.endswith(advice % options)


def test_bluevm_qemuhook_host_too_small(host, capsys):
    floor = 28 * GIB + 544 * 1024
    host.builder.meminfo(floor - 1, 28 * GIB)
    assert host.run("prepare") == 1
    assert capsys.readouterr().err == (
        "blueVM hook: VM 'win11-nvidia' is too big for this computer: it needs 24.0 GiB of memory "
        "and about 544 MiB for QEMU, and the host must keep 4.0 GiB of its 28.5 GiB. Lower the "
        "memory of the VM in its details (both values).\n"
    )
    assert host.errors()[-1].endswith("(host-too-small)")
    # Not even the lock was needed for that
    assert not host.writes()
    host.builder.meminfo(floor, 28 * GIB)
    assert host.run("prepare") == 0


@pytest.mark.parametrize(
    ("mib", "video_kib"),
    [(24640, 0), (24576, 576 * 1024), (24576, 500)],
    ids=["vm", "qemu-gib", "qemu-mib"],
)
def test_bluevm_qemuhook_host_too_small_sizes(host, mib, video_kib):
    # One KiB too little: the numbers never seem to fit, whatever each of them
    # is rounded from
    devices = "<video><model type='vga' vram='%d'/></video>" % video_kib
    floor = (mib + 512) * 1024 + video_kib + 4 * GIB
    host.builder.meminfo(floor - 1, floor - 1)
    with pytest.raises(HookError) as excinfo:
        host.prepare(mib / 1024, devices=devices)
    sizes = re.findall("([0-9.]+) ([GM])iB", str(excinfo.value))
    units = {"G": GIB, "M": 1024}
    *needed, total = [fractions.Fraction(size) * units[unit] for size, unit in sizes]
    assert (len(needed), needed[-1]) == (3, 4 * GIB)
    assert floor - 1 - GIB / 10 < total < floor <= sum(needed) < floor + GIB / 5
    host.builder.meminfo(floor, floor)
    assert host.prepare(mib / 1024, devices=devices)


def test_bluevm_qemuhook_error_numbers(host):
    # The fields have more than the message
    host.builder.meminfo(32 * GIB, 20 * GIB)
    host.set_pool(288)
    with pytest.raises(HookError) as excinfo:
        host.prepare()
    fields = excinfo.value.fields
    assert (fields["pages"], fields["shortfall"]) == (12000, 12000)
    assert fields["available_after_kib"] == 20 * GIB - 12000 * SIZE - 512 * 1024
    # 23.4 GiB of pages, 512 MiB for QEMU and the floor
    assert (fields["need"], fields["available"], fields["floor"]) == (
        "26.0 GiB",
        "20.0 GiB",
        "2.0 GiB",
    )


def test_bluevm_qemuhook_page_sizes(host, capsys):
    one_gib = "<hugepages><page size='1' unit='GiB'/></hugepages>"
    assert host.run("prepare", _domain(backing=one_gib)) == 1
    err = capsys.readouterr().err
    assert "This host has no huge pages of 1048576 KiB; it has the sizes 2048 (KiB)" in err
    host.builder.hugepage_pool(GIB_PAGE)
    assert host.run("prepare", _domain(backing=one_gib)) == 1
    err = capsys.readouterr().err
    assert "No hugetlbfs for huge pages of 1048576 KiB is mounted." in err
    assert "pagesize=1048576K" in err
    assert not host.writes()
    host.builder.mounts([("none", "/dev/hugepages1G", "hugetlbfs", "rw,pagesize=1024M")])
    assert host.run("prepare", _domain(backing=one_gib)) == 0
    assert host.pool(GIB_PAGE) == (24, 24, 0)
    assert host.pool() == (0, 0, 0)
    assert host.ledger.load(UUID)["page_kib"] == GIB_PAGE
    assert host.run("release") == 0
    assert host.pool(GIB_PAGE) == (0, 0, 0)
    # The default size needs no mount of its own: libvirt has one
    assert host.run("prepare") == 0


def test_bluevm_qemuhook_no_huge_pages(host, capsys):
    # A kernel without huge pages, which says so in two places
    one_gib = _domain(backing="<hugepages><page size='1' unit='GiB'/></hugepages>")
    text = "blueVM hook: VM '%s' needs huge pages, but the kernel that runs now does not support"
    host.builder.write("/proc/meminfo", "MemTotal: 33554432 kB\nMemAvailable: 29360128 kB\n")
    assert host.run("prepare") == 1
    assert capsys.readouterr().err.startswith(text % "win11-nvidia")
    host.builder.remove("/sys/kernel/mm/hugepages")
    for xml, name in ((None, "win11-nvidia"), (one_gib, "win11")):
        assert host.run("prepare", xml) == 1
        assert capsys.readouterr().err.startswith(text % name)
        assert host.errors()[-1].endswith("(no-huge-pages)")
    assert host.run("prepare", _domain(backing="")) == 0


##################
# Several VMs    #
##################


@pytest.fixture(name="big")
def _big_fixture(tmp_path):
    """A host with the memory for more than one VM"""
    host = Host(tmp_path)
    host.builder.meminfo(128 * GIB, 120 * GIB)
    return host


def test_bluevm_qemuhook_two_vms(big):
    # Between "prepare" and "started" the pages of a VM look free: the next
    # one must not count on them
    big.prepare(16)
    assert big.pool() == (INSTALL_PAGES, INSTALL_PAGES, 0)
    assert big.prepare(8, OTHER)["added"] == 4096
    assert big.pool() == (12288, 12288, 0)
    big.release(OTHER)
    assert big.pool() == (8192, 8192, 0)
    big.release()
    assert big.pool() == (0, 0, 0)


def test_bluevm_qemuhook_two_vms_reserved(big):
    # The QEMU of the first VM has mapped its pages but not touched them: the
    # kernel and the ledger both keep them, so the next VM adds too many,
    # never too few, and gives all of those back
    big.prepare(16)
    big.io.set_in_use(SIZE, 0, reserved=INSTALL_PAGES)
    assert big.prepare(8, OTHER)["added"] == INSTALL_PAGES + 4096
    big.io.set_in_use(SIZE, 1000, reserved=INSTALL_PAGES - 1000)
    big.started()
    big.release(OTHER)
    assert big.pool() == (INSTALL_PAGES, INSTALL_PAGES - 1000, 0)
    # Once it runs they count only once
    assert big.prepare(8, OTHER)["added"] == 4096
    big.release(OTHER)
    # Pages that a QEMU only reserved stay with it like those in use
    big.release()
    assert big.pool() == (0, INSTALL_PAGES - 1000, INSTALL_PAGES)
    big.io.set_in_use(SIZE, 0, reserved=0)
    assert big.pool() == (0, 0, 0)


def test_bluevm_qemuhook_two_vms_together(big, monkeypatch):
    # QEMU of the first VM takes its pages while the kernel makes those of
    # the second one, which then has all that it needs
    big.prepare(16)
    with monkeypatch.context() as patch:
        _taken_meanwhile(big, patch, INSTALL_PAGES)
        assert big.prepare(8, OTHER)["added"] == 4096
    assert big.pool() == (INSTALL_PAGES + 4096, 4096, 0)
    big.started()
    big.release(OTHER)
    big.io.set_in_use(SIZE, 0)
    big.release()
    # With one page more taken it has not
    big.prepare(16)
    with monkeypatch.context() as patch:
        _taken_meanwhile(big, patch, INSTALL_PAGES + 1)
        with pytest.raises(HookError) as excinfo:
            big.prepare(8, OTHER)
    assert excinfo.value.code == "alloc-failed"
    assert excinfo.value.fields["got"] == 4095
    assert big.ledgers() == {UUID: "starting"}
    assert big.pool() == (INSTALL_PAGES, 0, 1)


def test_bluevm_qemuhook_pending_states(big):
    big.prepare(16)
    entry = big.ledger.load(UUID)
    assert big.ledger.pending_need(SIZE) == INSTALL_PAGES
    # Not for the VM itself, nor for pages of another size
    assert big.ledger.pending_need(SIZE, exclude=UUID) == 0
    assert big.ledger.pending_need(SIZE, exclude=OTHER) == INSTALL_PAGES
    assert big.ledger.pending_need(GIB_PAGE) == 0
    big.ledger.save(dict(entry, state="allocating"))
    assert big.ledger.pending_need(SIZE) == INSTALL_PAGES
    # A VM that runs has its pages, and one that never got there is dead
    for state in ("running", "releasing"):
        big.ledger.save(dict(entry, state=state, pool_at_release=1))
        assert big.ledger.pending_need(SIZE) == 0
    big.ledger.save(entry)
    big.env.boottime.set(entry["created"] + 899)
    assert big.ledger.pending_need(SIZE) == INSTALL_PAGES
    big.env.boottime.set(entry["created"] + 900)
    assert big.ledger.pending_need(SIZE) == 0
    # Pages reserved by hand are there for any VM
    big.alloc(5)
    assert big.ledger.pending_need(SIZE) == 0
    big.ledger.save(dict(big.ledger.load(MANUAL), state="allocating"))
    assert big.ledger.pending_need(SIZE) == 0


def test_bluevm_qemuhook_waiting(big):
    # Those that a release leaves pages to: only a "prepare" that is over
    for gib, uuid in ((16, OTHER), (8, UUID), (4, THIRD)):
        big.prepare(gib, uuid)
        big.env.boottime.set(big.env.boottime() + 5)
    first, second, third = [big.ledger.load(uuid) for uuid in (UUID, OTHER, THIRD)]
    # By name, whoever came first or last
    assert big.ledger.waiting(SIZE) == [first, second, third]
    assert big.ledger.waiting(SIZE, exclude=UUID) == [second, third]
    assert big.ledger.waiting(GIB_PAGE) == []
    for state in ("allocating", "running", "releasing"):
        big.ledger.save(dict(first, state=state, pool_at_release=1))
        assert big.ledger.waiting(SIZE) == [second, third]
    big.alloc(5)
    big.env.boottime.set(second["created"] + 899)
    assert big.ledger.waiting(SIZE) == [second, third]
    big.env.boottime.set(second["created"] + 900)
    assert big.ledger.waiting(SIZE) == [third]


@pytest.mark.parametrize("case", ["running", "stale", "other-size"])
def test_bluevm_qemuhook_two_vms_not_pending(big, case):
    # The same pages are free, but no other VM waits for them
    if case == "other-size":
        big.builder.hugepage_pool(GIB_PAGE)
        big.builder.mounts([("none", "/dev/hugepages1G", "hugetlbfs", "pagesize=1024M")])
        big.set_pool(INSTALL_PAGES)
        big.prepare(16, backing="<hugepages><page size='1' unit='G'/></hugepages>")
        assert big.pool(GIB_PAGE) == (16, 16, 0)
    else:
        big.prepare(16)
    if case == "running":
        big.started()
    if case == "stale":
        big.env.boottime.set(big.env.boottime() + 900)
    assert big.pool() == (INSTALL_PAGES, INSTALL_PAGES, 0)
    assert big.prepare(8, OTHER)["added"] == 0


def test_bluevm_qemuhook_prepare_after_lost_release(host):
    # libvirt never said "release", for example because the hook was away:
    # the next start of the same VM first gives its pages back
    host.prepare()
    host.started()
    host.env.boottime.set(5000.0)
    host.log.lines.clear()
    # 28 GiB less 24 GiB would not be enough for a second set of pages
    assert host.prepare()["added"] == DEFAULT_PAGES
    assert host.io.writes == [("set", SIZE, DEFAULT_PAGES), ("set", SIZE, 0)] + [
        ("set", SIZE, DEFAULT_PAGES)
    ]
    entry = host.ledger.load(UUID)
    assert (entry["state"], entry["created"]) == ("starting", 5000.0)
    assert host.log.lines[0] == (
        "info",
        "an earlier run was never released; gave back 12288 pages",
    )
    host.release()
    assert host.pool() == (0, 0, 0)


def test_bluevm_qemuhook_prepare_other_size(big):
    # The earlier run had pages of another size: those are what it gives back
    big.builder.hugepage_pool(GIB_PAGE)
    big.builder.mounts([("none", "/dev/hugepages1G", "hugetlbfs", "pagesize=1024M")])
    big.prepare(16)
    big.prepare(16, backing="<hugepages><page size='1' unit='G'/></hugepages>")
    assert big.pool() == (0, 0, 0)
    assert big.pool(GIB_PAGE) == (16, 16, 0)
    big.release()
    assert big.pool(GIB_PAGE) == (0, 0, 0)


#######################
# The state machines  #
#######################


def _entry(uuid=UUID, **kwargs):
    """A ledger entry of a VM that added 100 pages to an empty pool"""
    entry = {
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
    entry.update(kwargs)
    return entry


def _manual_entry(**kwargs):
    entry = _entry(kind="manual", state="allocated")
    del entry["uuid"]
    return dict(entry, **kwargs)


@pytest.mark.parametrize("state", ["allocating", "running", "releasing"])
def test_bluevm_qemuhook_started_states(host, state):
    # Only what was "starting" is "running" now: the other states say how
    # an interrupted operation ends
    host.ledger.save(_entry(state=state, pool_at_release=100))
    entry = host.ledger.load(UUID)
    host.env.boottime.set(2000.0)
    host.started()
    assert host.ledger.load(UUID) == entry


@pytest.mark.parametrize(
    ("pool", "expected"),
    [
        # Before the write: none of the 100 pages came
        (50, 50),
        # In the middle of it
        (51, 50),
        (110, 50),
        # Done
        (150, 50),
        # Somebody else added pages meanwhile, or took some away
        (170, 70),
        (30, 30),
        (0, 0),
    ],
)
def test_bluevm_qemuhook_release_allocating(host, pool, expected):
    # An interrupted reservation: at most what came since is given back
    host.set_pool(pool)
    host.ledger.save(_entry(state="allocating", persistent_before=50, target=150))
    freed = host.release()["freed"]
    assert freed == pool - expected
    assert host.pool() == (expected, expected, 0)
    assert not host.ledgers()
    assert host.io.writes == ([("set", SIZE, expected)] if freed else [])


@pytest.mark.parametrize("state", ["starting", "running"])
@pytest.mark.parametrize(("pool", "expected"), [(150, 50), (170, 70), (100, 0), (60, 0), (0, 0)])
def test_bluevm_qemuhook_release_states(host, state, pool, expected):
    host.set_pool(pool)
    host.ledger.save(_entry(state=state, persistent_before=50, target=150))
    assert host.release()["freed"] == pool - expected
    assert host.pool() == (expected, expected, 0)
    assert not host.ledgers()


@pytest.mark.parametrize(
    ("pool", "expected", "changed"),
    [
        # The write had happened
        (50, 50, False),
        (30, 30, False),
        # It had not
        (150, 50, False),
        # Somebody changed the pool since: whose pages these are, nobody knows
        (149, 149, True),
        (151, 151, True),
        (51, 51, True),
    ],
)
def test_bluevm_qemuhook_release_releasing(host, pool, expected, changed):
    host.set_pool(pool)
    host.ledger.save(_entry(state="releasing", pool_at_release=150, target=50))
    assert host.release()["freed"] == pool - expected
    assert host.pool() == (expected, expected, 0)
    assert not host.ledgers()
    text = "release: the pool changed since an interrupted release; not freeing any pages"
    assert [line for _level, line in host.log.lines if "pool changed" in line] == (
        [text[len("release: ") :]] if changed else []
    )
    assert bool(host.errors()) is changed


@pytest.mark.parametrize("state", ["running", "starting"])
def test_bluevm_qemuhook_release_protects_others(big, state):
    # Somebody lowered the pool by hand: another VM's pages still stay
    big.set_pool(150)
    big.ledger.save(_entry(OTHER, needed=120, added=120, state=state))
    big.ledger.save(_entry())
    assert big.release()["freed"] == 30
    assert big.pool() == (120, 120, 0)
    assert big.ledgers() == {OTHER: state}
    # And with fewer than those, nothing goes at all
    big.set_pool(110)
    big.ledger.save(_entry())
    assert big.release()["freed"] == 0
    assert big.pool() == (110, 110, 0)
    # Nor in the second half of an interrupted release
    big.set_pool(150)
    big.ledger.save(_entry(state="releasing", pool_at_release=150, target=50))
    assert big.release()["freed"] == 30
    assert big.pool() == (120, 120, 0)


def test_bluevm_qemuhook_protected_pages(big):
    big.ledger.save(_entry())
    big.ledger.save(_entry(OTHER, added=7, page_kib=GIB_PAGE))
    big.ledger.save(_manual_entry(added=20))
    assert big.ledger.protected_pages(SIZE) == 120
    assert big.ledger.protected_pages(SIZE, exclude=UUID) == 20
    assert big.ledger.protected_pages(SIZE, exclude=MANUAL) == 100
    assert big.ledger.protected_pages(GIB_PAGE) == 7
    assert big.ledger.protected_pages(64) == 0


@pytest.mark.parametrize("foreign", [0, 1000])
def test_bluevm_qemuhook_same_size(big, foreign):
    # T-NF-04: the release of a VM is cut off after its write, and then the
    # same number of pages is reserved by hand. The pool is as large as when
    # that release began, but none of the pages are the VM's any more.
    big.set_pool(foreign)
    big.prepare()
    big.started()
    assert _interrupted(big, big.release, 2, "before")
    assert big.pool() == (foreign, foreign, 0)
    left = big.ledger.load(UUID)
    assert (left["state"], left["pool_at_release"]) == ("releasing", DEFAULT_PAGES)
    # So "alloc" finishes that release before it changes anything
    big.log.lines.clear()
    big.alloc(DEFAULT_PAGES - foreign)
    text = "finished an interrupted operation of %s; gave back 0 huge pages of 2048 KiB"
    assert big.log.lines == [
        ("info", text % UUID),
        ("info", "reserved %d huge pages of 2048 KiB" % (DEFAULT_PAGES - foreign)),
    ]
    assert big.ledgers() == {MANUAL: "allocated"}
    manual = big.ledger.load(MANUAL)
    big.io.writes.clear()
    results = qemuhook.release_stale(big.io, big.ledger, [left], big.log)
    assert results == [{"key": UUID, "freed": 0, "kept": "changed"}]
    assert big.prepare()["added"] == 0
    big.release()
    assert not big.io.writes
    assert big.ledger.load(MANUAL) == manual
    assert big.free()["freed"] == DEFAULT_PAGES - foreign
    assert big.pool() == (foreign, foreign, 0)


def test_bluevm_qemuhook_same_size_unfinished(big):
    # The same when "alloc" could not finish the release: the pages that
    # another ledger has added stay
    big.alloc(DEFAULT_PAGES)
    left = _entry(added=DEFAULT_PAGES, state="releasing", pool_at_release=DEFAULT_PAGES, target=0)
    big.ledger.save(left)
    big.io.writes.clear()
    assert big.stale(UUID) == [{"key": UUID, "freed": 0, "kept": None}]
    big.ledger.save(left)
    assert big.prepare()["added"] == 0
    assert not big.io.writes
    assert big.ledgers() == {UUID: "starting", MANUAL: "allocated"}


def _interrupted(host, call, number, how):
    """
    Run ``call`` and end it at its write ``number`` to the pool or a ledger,
    "before" that write, "after" it or "halfway": the kernel makes no more
    new pages when a signal comes. False when it has fewer writes.
    """
    count = itertools.count()

    def wrap(write):
        def interrupt(*args, **kwargs):
            this = next(count)
            if this == number and how == "halfway" and write.__name__ == "set_persistent":
                size, pages = args
                before = host.io.read_pool(size).persistent
                if pages > before:
                    write(size, (before + pages) // 2)
            if this == number and how != "after":
                _crash()
            result = write(*args, **kwargs)
            if this == number:
                _crash()
            return result

        return interrupt

    with pytest.MonkeyPatch.context() as patch:
        for name in ("set_persistent", "compact"):
            patch.setattr(host.io, name, wrap(getattr(host.io, name)))
        for name in ("save", "delete"):
            patch.setattr(host.ledger, name, wrap(getattr(host.ledger, name)))
        try:
            call()
        except SimulatedCrash:
            return True
        except HookError:
            pass
    return False


def _fragment(missing, compacted):
    """The kernel finds too few pages for a 24 GiB VM, ``compacted`` more after a compaction"""

    def fragment(host):
        free = host.io.read_pool(SIZE).available
        host.io.contiguous_pages = DEFAULT_PAGES - free - missing
        host.io.after_compact_pages = compacted

    return fragment


def _stale_or_gone(host):
    if host.ledger.load(UUID) is not None:
        host.env.boottime.set(host.env.boottime() + 900)
        assert host.stale(UUID)[0]["kept"] is None


# name: (before the operation, the operation, how its rest is cleaned up,
# the writes it has)
INTERRUPTED = {
    "prepare": (lambda host: None, Host.prepare, Host.release, 3),
    "prepare-again": (
        lambda host: None,
        Host.prepare,
        lambda host: (host.prepare(), host.started(), host.release()),
        3,
    ),
    "prepare-stale": (lambda host: None, Host.prepare, _stale_or_gone, 3),
    "prepare-retry": (_fragment(10, 1000), Host.prepare, Host.release, 5),
    "prepare-fails": (_fragment(10, 5), Host.prepare, Host.release, 6),
    "started": (Host.prepare, Host.started, Host.release, 1),
    "release": (Host.prepare, Host.release, Host.release, 3),
    "release-then-prepare": (
        Host.prepare,
        Host.release,
        lambda host: (host.prepare(), host.release()),
        3,
    ),
    "release-stale": (
        lambda host: (host.prepare(), host.started()),
        lambda host: host.stale(UUID),
        _stale_or_gone,
        3,
    ),
    "alloc": (
        lambda host: None,
        lambda host: host.alloc(DEFAULT_PAGES),
        lambda host: host.free(),
        3,
    ),
    "alloc-fails": (
        _fragment(10, 5),
        lambda host: host.alloc(DEFAULT_PAGES),
        lambda host: host.free(),
        6,
    ),
    "free": (
        lambda host: host.alloc(DEFAULT_PAGES),
        lambda host: host.free(),
        lambda host: host.free(),
        3,
    ),
}


@pytest.mark.parametrize("name", INTERRUPTED)
@pytest.mark.parametrize("other", ["idle", "busy", "restarts"])
def test_bluevm_qemuhook_interrupted(tmp_path, name, other):
    """
    An operation that dies at any of its writes, and what cleans up later:
    the pool ends where it was, so its pages are given back exactly once.
    Another VM and pages of nobody stay, also when that VM stops and starts
    again before the cleanup.
    """
    before, call, cleanup, writes = INTERRUPTED[name]
    host = Host(tmp_path, build=_only_pages)
    host.set_pool(300, free=100)
    start = host.pool(), host.available()

    def start_other():
        host.prepare(16, OTHER)
        host.started(OTHER)
        host.io.set_in_use(SIZE, 200 + (0 if other == "idle" else INSTALL_PAGES))

    def stop_other():
        host.io.set_in_use(SIZE, 200)
        host.release(OTHER)

    for point in [None, *itertools.product(range(writes + 1), ("before", "halfway", "after"))]:
        start_other()
        with_other = host.pool(), host.available(), host.ledger.load(OTHER)
        before(host)
        if point is None:
            # Not interrupted at all: this is what counts as its writes
            host.io.writes.clear()
            host.ledger.writes.clear()
            _interrupted(host, functools.partial(call, host), None, None)
            saved = [item for item in host.ledger.writes if item[0] != "lock"]
            assert len(host.io.writes + saved) == writes
        else:
            done = _interrupted(host, functools.partial(call, host), *point)
            assert done is (point[0] < writes), point
        if other == "restarts":
            stop_other()
            start_other()
        cleanup(host)
        assert host.ledgers() == {OTHER: "running"}, point
        if other != "restarts":
            assert (host.pool(), host.available(), host.ledger.load(OTHER)) == with_other, point
        stop_other()
        assert (host.pool(), host.available()) == start, point
        assert not host.ledgers(), point
        assert not host.errors(), point
        host.io.contiguous_pages = host.io.after_compact_pages = None


def test_bluevm_qemuhook_prepare_interrupted_state(big, monkeypatch):
    # The ledger is written before the pool, so what is left tells what to do
    monkeypatch.setattr(big.io, "set_persistent", _crash)
    big.set_pool(300)
    with pytest.raises(SimulatedCrash):
        big.prepare()
    entry = big.ledger.load(UUID)
    assert entry["state"] == "allocating"
    assert (entry["persistent_before"], entry["target"]) == (300, DEFAULT_PAGES)
    assert entry["added"] == DEFAULT_PAGES - 300


def test_bluevm_qemuhook_release_interrupted_state(big, monkeypatch):
    big.set_pool(300)
    big.prepare()
    monkeypatch.setattr(big.io, "set_persistent", _crash)
    with pytest.raises(SimulatedCrash):
        big.release()
    entry = big.ledger.load(UUID)
    assert entry["state"] == "releasing"
    assert (entry["pool_at_release"], entry["target"]) == (DEFAULT_PAGES, 300)


def test_bluevm_qemuhook_interrupted_then_release(big):
    # A "prepare" that dies before its pages come has none that the release
    # of another VM must leave in the pool
    big.prepare(16)
    big.io.set_in_use(SIZE, INSTALL_PAGES)
    big.started()
    assert _interrupted(big, functools.partial(big.prepare, 8, OTHER), 1, "before")
    assert big.ledgers() == {UUID: "running", OTHER: "allocating"}
    big.io.set_in_use(SIZE, 0)
    big.log.lines.clear()
    assert big.release() == {"freed": INSTALL_PAGES, "page_kib": SIZE}
    assert big.pool() == (0, 0, 0)
    # The "release" that libvirt runs after that "prepare" comes last
    assert big.release(OTHER) == {"freed": 0}
    text = "finished an interrupted operation of %s; gave back 0 huge pages of 2048 KiB"
    assert big.log.lines == [
        ("info", text % OTHER),
        ("info", "gave back 8192 huge pages of 2048 KiB"),
        ("info", "no huge pages to give back"),
    ]


@pytest.mark.parametrize("foreign", [0, 1000])
def test_bluevm_qemuhook_interrupted_then_prepare_again(big, foreign):
    # A VM with a ledger that was never released starts again after the
    # "prepare" of another one died: that one is finished first, whatever
    # this VM has of its own
    big.set_pool(foreign)
    big.prepare(16)
    big.started()
    assert _interrupted(big, functools.partial(big.prepare, 24, OTHER), 1, "before")
    assert big.prepare(16)["added"] == INSTALL_PAGES - foreign
    assert big.ledgers() == {UUID: "starting"}
    big.release()
    assert big.pool() == (foreign, foreign, 0)


def test_bluevm_qemuhook_interrupted_then_prepare(big):
    # The pages that another VM adds after it are not its own, and neither
    # are those that were there before both
    big.set_pool(500)
    assert _interrupted(big, functools.partial(big.prepare, 2), 1, "before")
    assert big.prepare(2, OTHER)["added"] == 524
    assert big.release() == {"freed": 0}
    assert big.pool() == (1024, 1024, 0)
    assert big.release(OTHER)["freed"] == 524
    assert big.pool() == (500, 500, 0)


def test_bluevm_qemuhook_finish_all(big):
    # A crash leaves one such ledger, because the next operation begins with
    # it. If there are more, all of them are finished, each in its own pool.
    big.builder.hugepage_pool(GIB_PAGE, 5, 5)
    big.set_pool(170)
    big.ledger.save(_entry(OTHER, added=20, state="releasing", pool_at_release=170, target=150))
    third = _entry(THIRD, added=9, state="allocating", persistent_before=3, target=12)
    big.ledger.save(dict(third, page_kib=GIB_PAGE))
    big.ledger.save(_manual_entry(added=50, state="allocating", persistent_before=100, target=150))
    assert big.prepare(2)["added"] == 924
    assert big.pool() == (1024, 1024, 0)
    assert big.pool(GIB_PAGE) == (3, 3, 0)
    assert big.ledgers() == {UUID: "starting"}
    text = "finished an interrupted operation of %s; gave back %d huge pages of %d KiB"
    assert [line for _level, line in big.log.lines] == [
        text % (OTHER, 20, SIZE),
        text % (THIRD, 2, GIB_PAGE),
        text % (MANUAL, 50, SIZE),
        "got 1024 huge pages of 2048 KiB (2.0 GiB); added 924 to the pool",
    ]


def _start_other(host):
    host.prepare(8, OTHER)
    host.io.set_in_use(SIZE, 4096)
    host.started(OTHER)
    host.io.set_in_use(SIZE, 0)


# name: (what comes before the interruption, the operation after it, its result)
FOLLOWING = {
    "prepare": (
        lambda host: None,
        lambda host: host.prepare(8, OTHER),
        # The pages of the other VM are still there, and look free
        {"added": 0, "needed": 4096, "page_kib": SIZE},
    ),
    "release": (
        _start_other,
        lambda host: host.release(OTHER),
        {"freed": 4096, "page_kib": SIZE},
    ),
    "alloc": (lambda host: None, lambda host: host.alloc(50), {"added": 50, "page_kib": SIZE}),
    "free": (lambda host: host.alloc(50), Host.free, {"freed": 50, "page_kib": SIZE}),
    "stale": (
        _start_other,
        lambda host: host.stale(OTHER),
        [{"key": OTHER, "freed": 4096, "kept": None}],
    ),
}


@pytest.mark.parametrize("name", FOLLOWING)
def test_bluevm_qemuhook_finish_refused(big, name):
    # What cannot be finished is logged and stops nobody. Its ledger then
    # says how many pages came, so that a later release finds them.
    before, call, result = FOLLOWING[name]
    before(big)
    assert _interrupted(big, functools.partial(big.prepare, 24), 1, "halfway")
    pages = big.ledger.load(UUID)["added"] // 2
    answers = iter([errno.EACCES])
    big.io.raise_on_set = lambda _page_kib, _count: next(answers, None)
    assert call(big) == result
    assert len(big.errors()) == 1
    text = "cannot finish an interrupted operation of %s: Cannot change the number of huge pages"
    assert big.errors()[0].startswith(text % UUID)
    entry = big.ledger.load(UUID)
    assert (entry["state"], entry["added"]) == ("running", pages)
    big.release(OTHER)
    assert big.stale(UUID) == [{"key": UUID, "freed": pages, "kept": None}]
    big.free()
    assert big.pool() == (0, 0, 0)
    assert not big.ledgers()
    assert len(big.errors()) == 1


def test_bluevm_qemuhook_finish_fails(big, monkeypatch):
    # The same for an error that nobody expects
    assert _interrupted(big, functools.partial(big.prepare, 16), 2, "before")
    protected_pages = big.ledger.protected_pages
    answers = iter([OSError(errno.EIO, "bad\nluck")])

    def fail_once(*args, **kwargs):
        for error in answers:
            raise error
        return protected_pages(*args, **kwargs)

    monkeypatch.setattr(big.ledger, "protected_pages", fail_once)
    assert big.prepare(8, OTHER)["added"] == 4096
    text = "cannot finish an interrupted operation of %s: OSError: [Errno 5] bad\\x0aluck"
    assert big.errors() == [text % UUID]
    assert big.ledgers() == {UUID: "allocating", OTHER: "starting"}
    assert big.release()["freed"] == INSTALL_PAGES
    assert big.pool() == (4096, 4096, 0)


def test_bluevm_qemuhook_stale_interrupted(big):
    # Whoever holds the lock knows that they are over, so their age does not
    # matter, and neither does whether the caller has seen them
    interrupt = functools.partial(big.prepare, 8)
    assert _interrupted(big, interrupt, 2, "before")
    assert big.stale(UUID) == [{"key": UUID, "freed": 4096, "kept": None}]
    assert _interrupted(big, interrupt, 2, "before")
    assert big.stale() == []
    assert big.pool() == (0, 0, 0)
    assert not big.ledgers()
    # A failure is one of the command only for what it was asked to release
    big.io.raise_on_set = lambda _page_kib, count: None if count else errno.EACCES
    assert _interrupted(big, interrupt, 2, "before")
    with pytest.raises(HookError) as excinfo:
        big.stale(UUID)
    assert excinfo.value.code == "pool-write-failed"
    big.ledger.save(dict(big.ledger.load(UUID), state="allocating"))
    assert big.stale() == []
    assert big.ledgers() == {UUID: "running"}
    assert len(big.errors()) == 2


############################################
# One VM stops while another one starts    #
############################################


def _ran(host, gib, uuid=UUID):
    """A VM that ran and is gone; libvirt will say "release" in a moment"""
    host.prepare(gib, uuid)
    host.io.set_in_use(SIZE, gib * GIB // SIZE)
    host.started(uuid)
    host.io.set_in_use(SIZE, 0)


@pytest.mark.parametrize("foreign", [0, 1000])
@pytest.mark.parametrize("gib", [4, 8, 12])
def test_bluevm_qemuhook_handover(big, foreign, gib):
    # The second VM counted the free pages of the first one. They stay for
    # it, and its own release gives them back; what it does not need goes.
    big.set_pool(foreign)
    _ran(big, 8)
    needed = gib * GIB // SIZE
    added = max(0, needed - 4096)
    assert big.prepare(gib, OTHER)["added"] == added
    before = big.ledger.load(OTHER)
    now = big.env.boottime() + 60
    big.env.boottime.set(now)
    big.log.lines.clear()
    left = min(needed, 4096) - foreign
    assert big.release() == {"freed": 4096 - foreign - left, "page_kib": SIZE}
    assert big.log.lines == [
        ("info", "left %d huge pages to %s, which is starting" % (left, OTHER)),
        ("info", "gave back %d huge pages of 2048 KiB" % (4096 - foreign - left)),
    ]
    assert big.ledger.load(OTHER) == dict(before, added=added + left, updated=now)
    assert big.ledgers() == {OTHER: "starting"}
    # Its QEMU finds them at the first try
    assert big.pool() == (needed, needed, 0)
    big.io.set_in_use(SIZE, needed)
    big.started(OTHER)
    assert big.ledger.load(OTHER)["added"] == added + left
    big.io.set_in_use(SIZE, 0)
    assert big.release(OTHER)["freed"] == needed - foreign
    assert big.pool() == (foreign, foreign, 0)
    assert not big.ledgers()


@pytest.mark.parametrize("stops", [UUID, OTHER, THIRD])
def test_bluevm_qemuhook_handover_two(big, stops):
    # Two VMs start meanwhile. With 1000 pages of nobody there are fewer than
    # both of them lack: the first one by name gets all of its pages, although
    # it started last.
    big.set_pool(1000)
    _ran(big, 8, stops)
    first, second = sorted({UUID, OTHER, THIRD} - {stops})
    assert big.prepare(4, second)["added"] == 0
    big.env.boottime.set(big.env.boottime() + 5)
    assert big.prepare(8, first)["added"] == 2048
    big.log.lines.clear()
    assert big.release(stops)["freed"] == 0
    assert big.log.lines[:2] == [
        ("info", "left 2048 huge pages to %s, which is starting" % first),
        ("info", "left 1048 huge pages to %s, which is starting" % second),
    ]
    assert big.ledger.load(first)["added"] == 4096
    assert big.ledger.load(second)["added"] == 3096 - 2048
    assert big.pool() == (6144, 6144, 0)
    big.io.set_in_use(SIZE, 6144)
    for uuid in (first, second):
        big.started(uuid)
    big.io.set_in_use(SIZE, 0)
    # The last one that stops leaves nothing behind
    assert big.release(second)["freed"] == 1048
    assert big.release(first)["freed"] == 4096
    assert big.pool() == (1000, 1000, 0)
    assert not big.ledgers()


@pytest.mark.parametrize(
    ("pages", "waiting", "added"),
    [
        # (needed, added) of the two VMs that wait, by name, and what they have then
        (0, [(500, 500), (400, 400)], [500, 400]),
        (100, [(500, 0), (400, 0)], [100, 0]),
        (600, [(500, 0), (400, 0)], [500, 100]),
        (600, [(500, 450), (400, 100)], [500 + 250, 400]),
        # What nobody lacks goes to the first one too
        (600, [(500, 500), (400, 400)], [500 + 600, 400]),
        # One that has more than it needs keeps all of it
        (100, [(500, 800), (400, 100)], [800, 200]),
        (400, [(500, 800), (400, 100)], [800 + 100, 400]),
    ],
)
def test_bluevm_qemuhook_handover_shares(big, pages, waiting, added):
    # All of the pages are in use, so none can go
    big.set_pool(pages + sum(each for _needed, each in waiting), free=0)
    big.ledger.save(_entry(added=pages))
    for uuid, (needed, each) in zip((OTHER, THIRD), waiting):
        big.ledger.save(_entry(uuid, needed=needed, added=each, state="starting"))
    saved = len(big.ledger.writes)
    assert big.release()["freed"] == 0
    assert [big.ledger.load(uuid)["added"] for uuid in (OTHER, THIRD)] == added
    # Only the ledgers that get some are written, and all of them after the
    # first one, which must not have these pages any more
    changed = [uuid for uuid, old, new in zip((OTHER, THIRD), waiting, added) if old[1] != new]
    writes = [("save", UUID), *(("save", uuid) for uuid in changed)] if pages else []
    assert big.ledger.writes[saved + 1 :] == [*writes, ("delete", UUID)]
    assert not big.io.writes


@pytest.mark.parametrize("reserved", [False, True])
def test_bluevm_qemuhook_handover_in_use(big, reserved):
    # QEMU may still hold pages at "release". They are no pages for the VMs
    # that start: the kernel would take the free ones for them. So the first
    # of those VMs keeps them until it stops, more than it needs.
    big.prepare(8, THIRD)
    big.io.set_in_use(SIZE, 0 if reserved else 4096, reserved=4096 if reserved else 0)
    big.started(THIRD)
    big.prepare(4, UUID)
    big.prepare(4, OTHER)
    assert big.pool()[0] == 4096 + 2 * 2048
    big.log.lines.clear()
    assert big.release(THIRD)["freed"] == 0
    assert big.log.lines == [
        ("info", "left 4096 huge pages to %s, which is starting" % UUID),
        ("info", "gave back 0 huge pages of 2048 KiB"),
    ]
    assert [big.ledger.load(uuid)["added"] for uuid in (UUID, OTHER)] == [2048 + 4096, 2048]
    assert big.io.read_pool(SIZE).available == 4096
    big.io.set_in_use(SIZE, 4096, reserved=0)
    big.started()
    big.started(OTHER)
    big.io.set_in_use(SIZE, 2048)
    assert big.release()["freed"] == 6144
    assert big.pool() == (2048, 0, 0)
    big.io.set_in_use(SIZE, 0)
    big.release(OTHER)
    assert big.pool() == (0, 0, 0)


def test_bluevm_qemuhook_handover_surplus(big):
    # Surplus pages are in use or reserved, but a host with two memory nodes
    # can have some beside free pages. If they counted as free, the release
    # would take pages from the VM that starts.
    _ran(big, 12)
    big.set_pool(6144 + 2048, free=4096, surplus=2048)
    assert big.prepare(8, OTHER)["added"] == 0
    assert big.release()["freed"] == 0
    assert big.ledger.load(OTHER)["added"] == 6144
    assert big.pool() == (6144, 4096, 2048)


def test_bluevm_qemuhook_handover_not_started_yet(big):
    # QEMU has its pages, but "started" has not come: the hook cannot tell
    # that from a VM that waits, and leaves too many pages, never too few
    _ran(big, 12)
    big.prepare(8, OTHER)
    big.io.set_in_use(SIZE, 4096)
    assert big.release()["freed"] == 0
    assert big.ledger.load(OTHER)["added"] == 6144
    big.started(OTHER)
    big.io.set_in_use(SIZE, 0)
    assert big.release(OTHER)["freed"] == 6144
    assert big.pool() == (0, 0, 0)


@pytest.mark.parametrize("case", ["running", "stale", "other-size", "dead"])
def test_bluevm_qemuhook_handover_nobody(big, monkeypatch, case):
    # Another VM has a ledger too, but it does not wait for these pages
    size = {"page_kib": GIB_PAGE} if case == "other-size" else {}
    _ran(big, 8)
    big.builder.hugepage_pool(GIB_PAGE)
    big.set_pool(4096 + 2048)
    dead = {"state": "allocating", "persistent_before": 4096, "target": 6144}
    changes = {"running": {"state": "running"}, "dead": dead}.get(case, {"state": "starting"})
    big.ledger.save(_entry(OTHER, needed=6144, added=2048, **dict(size, **changes)))
    if case == "stale":
        big.env.boottime.set(900.0 + 900)
    if case == "dead":
        # Its "prepare" died. This release cannot finish it, and that must
        # not turn it into a VM that waits.
        protected_pages = big.ledger.protected_pages
        answers = iter([OSError(errno.EIO, "bad luck")])
        monkeypatch.setattr(
            big.ledger,
            "protected_pages",
            lambda *args, **kwargs: _raise_next(answers) or protected_pages(*args, **kwargs),
        )
    before = big.ledger.load(OTHER)
    assert big.release()["freed"] == 4096
    assert big.pool() == (2048, 2048, 0)
    assert big.ledger.load(OTHER) == before
    assert len(big.errors()) == (case == "dead")


def _raise_next(errors):
    for error in errors:
        raise error


def test_bluevm_qemuhook_handover_unfinished(big):
    # What an operation that died has added goes back whole, even if another
    # VM has not said yet that it runs: nobody can have counted these pages
    big.prepare(4, OTHER)
    big.io.set_in_use(SIZE, 2048)
    assert _interrupted(big, functools.partial(big.prepare, 8), 2, "before")
    assert big.pool() == (8192, 6144, 0)
    assert big.release()["freed"] == 6144
    assert big.ledger.load(OTHER)["added"] == 2048
    big.started(OTHER)
    big.io.set_in_use(SIZE, 0)
    assert big.release(OTHER)["freed"] == 2048
    # A release that died has left the pages already that others need
    _ran(big, 8)
    big.prepare(4, OTHER)
    assert big.ledger.load(OTHER)["added"] == 0
    assert _interrupted(big, big.release, 2, "before")
    assert big.ledger.load(OTHER)["added"] == 2048
    big.io.set_in_use(SIZE, 2048)
    assert big.stale(UUID) == [{"key": UUID, "freed": 2048, "kept": None}]
    assert big.ledger.load(OTHER)["added"] == 2048
    assert big.pool() == (2048, 0, 0)


def test_bluevm_qemuhook_handover_refused(big):
    # The pool cannot be lowered: what the other VM got is not in the first
    # ledger any more, and the rest goes with the next release
    _ran(big, 8)
    big.prepare(4, OTHER)
    big.io.raise_on_set = errno.EACCES
    with pytest.raises(HookError) as excinfo:
        big.release()
    assert excinfo.value.code == "pool-write-failed"
    assert big.ledgers() == {UUID: "running", OTHER: "starting"}
    assert [big.ledger.load(uuid)["added"] for uuid in (UUID, OTHER)] == [2048, 2048]
    assert big.pool() == (4096, 4096, 0)
    big.io.raise_on_set = None
    assert big.release()["freed"] == 2048
    assert big.pool() == (2048, 2048, 0)
    assert big.release(OTHER)["freed"] == 2048
    assert big.pool() == (0, 0, 0)


def test_bluevm_qemuhook_handover_chain(big):
    # The VM that got the pages does not start after all, and a third one has
    # counted them meanwhile; the first one starts again without a "release"
    _ran(big, 8)
    big.prepare(8, OTHER)
    assert big.release()["freed"] == 0
    assert big.prepare(4, THIRD)["added"] == 2048
    big.env.boottime.set(big.env.boottime() + 850)
    assert big.prepare(8)["added"] == 4096
    # Too late for these two, but not for the first one
    big.env.boottime.set(big.env.boottime() + 100)
    assert big.release(OTHER)["freed"] == 4096
    assert big.release(THIRD)["freed"] == 2048
    assert big.pool() == (4096, 4096, 0)
    big.io.set_in_use(SIZE, 4096)
    big.started()
    # Its ledger stays until it starts again, just when another one does
    big.io.set_in_use(SIZE, 0)
    assert big.prepare(8, OTHER)["added"] == 0
    big.log.lines.clear()
    assert big.prepare(8)["added"] == 4096
    assert big.log.lines[:2] == [
        ("info", "left 4096 huge pages to %s, which is starting" % OTHER),
        ("info", "an earlier run was never released; gave back 0 pages"),
    ]
    assert big.pool() == (8192, 8192, 0)
    for uuid in (UUID, OTHER):
        assert big.release(uuid)["freed"] == 4096
    assert big.pool() == (0, 0, 0)


@pytest.mark.parametrize("waiting", [1, 2])
@pytest.mark.parametrize("then", ["started", "prepare", "alloc"])
def test_bluevm_qemuhook_handover_interrupted(tmp_path, waiting, then):
    """
    The release dies at any of its writes, and then the other VMs run, the
    first one starts again, or somebody reserves pages. Every QEMU finds its
    pages, and in the end each page goes back once, but those that were on
    their way from one ledger to another: they are in none and stay.
    """
    host = Host(tmp_path, build=_only_pages)
    uuids = (OTHER, THIRD)[:waiting]
    # 300 of the pages belong to nobody
    shares = [1024, 1024 - 300][-waiting:]
    spare = 3072 - waiting * 1024
    # Those that get the shares, and this ledger before, the pool, and the end
    writes = waiting + 3
    for number, how in itertools.product(range(writes + 1), ("before", "halfway", "after")):
        host.set_pool(300)
        host.builder.meminfo(128 * GIB, 120 * GIB)
        _ran(host, 6)
        for uuid in uuids:
            assert host.prepare(2, uuid)["added"] == 0
        done = _interrupted(host, host.release, number, how)
        assert done is (number < writes)
        written = number + (how == "after") if done else writes
        lost = sum(shares[written - 1 :]) if written else 0
        assert host.pool()[0] == 3072 - (spare if written >= writes - 1 else 0)
        counted = sum(item.entry["added"] for item in host.ledger.files())
        if written == writes - 1:
            # Its pages are gone, only its ledger is still there
            counted -= spare
        assert counted == host.pool()[0] - 300 - lost, (number, how)
        # The rest of its life
        if then == "prepare":
            host.prepare(2)
        if then == "alloc":
            host.alloc(10)
        assert host.io.read_pool(SIZE).available >= waiting * 1024
        host.io.set_in_use(SIZE, waiting * 1024)
        for uuid in uuids:
            host.started(uuid)
        host.io.set_in_use(SIZE, 0)
        for uuid in (*uuids, UUID):
            host.release(uuid)
        host.free()
        assert host.pool() == (300 + lost, 300 + lost, 0), (number, how)
        assert host.available() == 120 * GIB - lost * SIZE
        assert not host.ledgers()
        assert not host.errors()


######################################
# Whatever happens, in every order   #
######################################

UNFINISHED = {"allocating", "releasing"}

# {where a VM is: {what can happen to it: where it is then}}. It "waits" from
# "prepare" until QEMU "has" its pages. When it has "ended", libvirt says
# "release" sooner or later, or never, or while a QEMU that is gone still has
# its pages ("ending").
LIFE = {
    "off": {"prepare": "waits"},
    "waits": {"QEMU starts": "has", "QEMU does not start": "ended"},
    "has": {"started": "runs", "started, but no lock": "runs", "QEMU ends": "ended"},
    "runs": {"QEMU ends": "ended", "QEMU ends slowly": "ending"},
    "ended": {"release": "off", "prepare": "waits"},
    "ending": {"release": "released"},
    "released": {"QEMU is gone": "off"},
}


class _Lives:
    """
    What can happen on ``host`` to the VMs ``needs`` ({UUID: GiB}), which
    start at most ``starts`` times each, while ``manual`` pages are reserved
    and given back beside them, and somebody changes the pool by hand
    ``changes`` times. After each event the pool must hold what the ledgers
    say, and every QEMU must find its pages at the first try.
    """

    def __init__(self, host, needs, starts=math.inf, manual=0, changes=0):
        self.host, self.needs, self.manual, self.changes = host, needs, manual, changes
        self.starts = dict.fromkeys(needs, starts)
        self.phases = dict.fromkeys(needs, "off")
        pool = host.io.read_pool(SIZE)
        # The pages in no ledger, and how many of them somebody uses
        self.nobodys, self.in_use = pool.nr, pool.nr - pool.free
        # Somebody took pages out of the pool by hand
        self.lowered = False
        # How often a release left pages to another VM
        self.left = 0

    def vms(self, *phases):
        return [uuid for uuid, phase in self.phases.items() if phase in phases]

    def events(self):
        """(name, VM or None, the call) of all that can happen now"""
        calls = {
            "prepare": self._prepare,
            "QEMU starts": self._qemu_starts,
            "started": self.host.started,
            "release": self.host.release,
        }
        for uuid, phase in self.phases.items():
            for name in LIFE[phase]:
                if name != "prepare" or self.starts[uuid]:
                    yield name, uuid, functools.partial(calls.get(name, str), uuid)
        states = self.host.ledgers()
        gone = [uuid for uuid in self.vms("off", "ended", "ending", "released") if uuid in states]
        yield "free --stale", None, functools.partial(self.host.stale, *gone)
        if MANUAL in states:
            yield "free", None, self.host.free
        elif self.manual:
            yield "alloc", None, functools.partial(self.host.alloc, self.manual)
        # In the middle of an operation nobody can tell whose the pages are
        if self.changes and not UNFINISHED.intersection(states.values()):
            for pages in (512, -512, -100000):
                yield "by hand", None, functools.partial(self._change, pages)

    def _prepare(self, uuid):
        self.starts[uuid] -= 1
        self.host.prepare(self.needs[uuid], uuid)

    def _qemu_starts(self, uuid):
        if self.host.io.read_pool(SIZE).available < self.needs[uuid] * GIB // SIZE:
            assert self.lowered, "QEMU does not find its pages"
            raise HookError("internal", error="Cannot allocate memory")

    def _change(self, pages):
        """Somebody adds ``pages`` or takes some; nothing refuses or interrupts that"""
        before = self.host.pool()[0]
        self.host.io.raise_on_set = None
        type(self.host.io).set_persistent(self.host.io, SIZE, max(0, before + pages))
        self.nobodys += self.host.pool()[0] - before
        self.lowered = self.lowered or pages < 0
        self.changes -= 1

    def happen(self, name, uuid, call, number=None, how=None):
        """
        Let one of events() happen. A hook dies at its write ``number``, see
        _interrupted(). Returns the code of its error, "died" or None.
        """
        errors, pages = [], self.host.pool()[0]

        def run():
            try:
                call()
            except HookError as e:
                errors.append(e.code)

        if _interrupted(self.host, run, number, how):
            errors.append("died")
        if uuid:
            # libvirt ends a start whose hook fails, but does not look at "release"
            failed = errors and name != "release"
            self.phases[uuid] = "ended" if failed else LIFE[self.phases[uuid]][name]
        self._use_pages()
        self._check(0 if name == "by hand" else pages)
        return errors[0] if errors else None

    def _use_pages(self):
        def pages(*phases):
            return sum(self.needs[uuid] for uuid in self.vms(*phases)) * GIB // SIZE

        # A QEMU that has just started has not touched its pages yet
        in_use, reserved = self.in_use + pages("runs", "ending", "released"), pages("has")
        pool = self.host.io.read_pool(SIZE)
        if (pool.nr - pool.free, pool.resv) != (in_use, reserved):
            self.host.io.set_in_use(SIZE, in_use, reserved=reserved)

    def _check(self, before):
        """
        Count the pages in no ledger: nothing that blueVM does changes their
        number. ``before`` it, the pool had so many pages.
        """
        lines, self.host.log.lines = self.host.log.lines, []
        assert all(level == "info" or "Cannot change the number" in text for level, text in lines)
        self.left += any(text.startswith("left ") for _level, text in lines)
        entries = {item.key: item.entry for item in self.host.ledger.files()}
        states = {key: entry["state"] for key, entry in entries.items()}
        for uuid in self.vms("waits", "has", "runs"):
            assert states[uuid] in ("starting", "running")
        cut_off = [entry["added"] for entry in entries.values() if entry["state"] in UNFINISHED]
        assert len(cut_off) <= 1
        pages, added = self.host.pool()[0], sum(entry["added"] for entry in entries.values())
        # What the others have stays, also when somebody took pages by hand
        assert pages >= min(before, added - sum(cut_off)), "pages of another VM went"
        nobodys = pages - added
        if nobodys > self.nobodys and not {"starting", "releasing"}.issubset(states.values()):
            # Only a release that dies while it hands pages over leaves some.
            # After somebody took pages by hand there can be fewer than none,
            # and each release bears a part of what is missing.
            assert nobodys <= 0, "the pool has pages that nobody gives back"
        # What an operation that was cut off has added or given back so far,
        # only the next one tells
        assert nobodys >= self.nobodys - sum(cut_off), "pages were given back twice"
        self.nobodys = max(self.nobodys, nobodys)

    def check_end(self):
        """All that blueVM added is gone, and only that"""
        assert not self.host.ledgers()
        pages = max(self.nobodys, self.in_use)
        assert self.host.pool() == (self.nobodys, pages - self.in_use, pages - self.nobodys)


def _random_life(host, rng):
    """A life of three VMs of any size; returns how often a release left pages to one of them"""
    nobodys, in_use = rng.choice(((0, 0), (300, 200)))
    host.set_pool(nobodys, free=nobodys - in_use)
    host.builder.meminfo(128 * GIB, 120 * GIB)
    lives = _Lives(host, dict.fromkeys((UUID, OTHER, THIRD), 1), changes=rng.choice((0, 0, 1)))

    def step(trouble, *names):
        """
        One of events(), or of those with ``names``; False when there is none.
        With the probability ``trouble`` SELinux refuses the writes to the
        pool, and with the same one the hook dies at one of its writes.
        """
        for uuid in lives.vms("off", "ended"):
            lives.needs[uuid] = rng.choice((1, 2, 3))
        lives.manual = rng.choice((300, 700))
        events = [event for event in lives.events() if not names or event[0] in names]
        # Mostly something that happens to a VM
        events = [event for event in events if event[1] or rng.random() < 0.3] or events
        if events:
            host.io.raise_on_set = errno.EACCES if rng.random() < trouble else None
            number = rng.randrange(5) if rng.random() < trouble else None
            lives.happen(*rng.choice(events), number, rng.choice(("before", "halfway", "after")))
        return bool(events)

    def wait():
        """So long that no "prepare" counts any more"""
        host.env.boottime.set(host.env.boottime() + 1000)

    for _ in range(12):
        step(0.1)
        if not lives.vms("waits", "has") and rng.random() < 0.1:
            wait()
    # Every VM stops, and at the latest when all goes well every page goes
    for trouble in (0.1, 0):
        while step(trouble, "QEMU does not start", "QEMU ends", "release", "QEMU is gone"):
            pass
        wait()
        for name in rng.sample(("free", "free --stale"), 2):
            step(trouble, name)
    lives.check_end()
    return lives.left


@pytest.mark.parametrize("seed", range(12))
def test_bluevm_qemuhook_random_life(tmp_path, seed):
    host = Host(tmp_path, build=_only_pages)
    rng = random.Random(seed)
    assert sum(_random_life(host, rng) for _ in range(25)) > 0


class _MemoryKernel(fakes.SimKernel):
    """SimKernel with one pool, whose counters are in memory and not in files"""

    counters = (0, 0, 0, 0, 0)

    def read_pool(self, page_kib):
        return Pool(*self.counters)

    def meminfo(self):
        return {"MemTotal": 128 * GIB, "MemAvailable": 100 * GIB, "Hugepagesize": SIZE}

    def page_sizes(self):
        return [SIZE]

    def _write_number(self, hostpath, number):
        pass

    def _store(self, page_kib, pool, added):
        self.counters = tuple(getattr(pool, name) for name in pool.__slots__)


class _MemoryLedger(qemuhook.Ledger):
    """A Ledger whose files are in memory"""

    def __init__(self, root):
        super().__init__(root, boottime=lambda: self.now)
        self.now = 1000.0
        self.entries = {}

    def lock(self, timeout, check_cancel=None):
        return contextlib.nullcontext()

    def read(self, key):
        items = self.entries.get(key)
        return items and qemuhook.LedgerFile(key, "valid", entry=dict(items))

    def files(self):
        return [self.read(key) for key in sorted(self.entries)]

    def save(self, entry):
        # Without the numbers that count only until the operation is over
        over = {"persistent_before": 0, "target": 0, "pool_at_release": None}
        entry = dict(entry, **({} if entry["state"] in UNFINISHED else over))
        self.entries[qemuhook.entry_key(entry)] = tuple(sorted(entry.items()))

    def delete(self, key):
        self.entries.pop(key, None)


class _MemoryHost(Host):
    """A Host in memory, for thousands of lives"""

    def __init__(self, tmp_path, nobodys, in_use):  # pylint: disable=super-init-not-called
        self.io, self.ledger = _MemoryKernel(tmp_path), _MemoryLedger(tmp_path)
        self.io.counters = (nobodys, nobodys - in_use, 0, 0, 0)
        self.log = fakes.ListLog()


class _EveryOrder(_Lives):
    """
    Everything that can happen to VMs with ``gib`` of memory, in every order,
    on a host with ``nobodys`` pages, of which somebody uses ``in_use``.
    ``faults`` times a hook or a command dies at any of its writes, or the
    kernel refuses its writes to the pool or finds too few pages. ``ran`` is a
    VM that has just stopped when this begins.
    """

    # More states than any search below has, so that a wrong one ends too
    MAX_STATES = 25000

    def __init__(self, tmp_path, gib, starts=1, nobodys=0, in_use=0, faults=0, ran=None, **kwargs):
        needs = dict(zip((UUID, OTHER, THIRD), gib))
        super().__init__(_MemoryHost(tmp_path, nobodys, in_use), needs, starts, **kwargs)
        self.faults = faults
        for name in ("prepare", "QEMU starts", "started", "QEMU ends") if ran else ():
            self.happen(*next(event for event in self.events() if event[:2] == (name, ran)))
        self.event = None

    def _state(self):
        """All that counts for what comes next"""
        return (
            self.host.io.counters,
            tuple(sorted(self.host.ledger.entries.items())),
            tuple(self.phases.values()),
            tuple(self.starts.values()),
            (self.nobodys, self.lowered, self.changes, self.faults),
        )

    def _load(self, state):
        self.host.io.counters, ledgers, phases, starts, numbers = state
        self.host.ledger.entries = dict(ledgers)
        self.phases = dict(zip(self.needs, phases))
        self.starts = dict(zip(self.needs, starts))
        self.nobodys, self.lowered, self.changes, self.faults = numbers
        self.host.io.writes.clear()
        self.host.io.raise_on_set = self.host.io.contiguous_pages = None

    def _follow(self, state):
        """Every state that can come right after ``state``"""
        self._load(state)
        for event in list(self.events()):
            faults = [None]
            if state[-1][-1]:
                # To die "after" a write is to die "before" the next one
                points = itertools.product(range(20), ("before", "halfway"))
                faults = [None, "refused", "few pages", *points]
            for fault in faults:
                self._load(state)
                self.event = (*event[:2], fault)
                if fault == "refused":
                    self.host.io.raise_on_set = errno.EACCES
                if fault == "few pages":
                    self.host.io.contiguous_pages = 1
                point = fault if isinstance(fault, tuple) else (None, None)
                error = self.happen(*event, *point)
                if fault == point and error != "died":
                    # It has no more writes
                    break
                if fault is None:
                    assert error is None or event[0] in ("free", "QEMU starts"), error
                    good = self._state()
                elif self._state() == good:
                    continue
                else:
                    self.faults -= 1
                yield self._state()

    def _end(self, state):
        """When all VMs are off, "free" and "free --stale" give back what is left"""
        self._load(state)
        if len(self.vms("off")) < len(self.phases):
            return
        self.event = "the end"
        self.host.ledger.now += 1000
        for event in [event for event in self.events() if event[0].startswith("free")]:
            self.happen(*event)
        self.host.ledger.now -= 1000
        self.check_end()

    def search(self):
        """Go through all of it; returns how many different states there are"""
        queue = collections.deque([self._state()])
        # {state: (the one before it, what happened)}, on a shortest path to it
        found = {queue[0]: None}
        while queue:
            state = queue.popleft()
            try:
                self._end(state)
                for new in self._follow(state):
                    if new not in found:
                        found[new] = (state, self.event)
                        queue.append(new)
                assert len(found) < self.MAX_STATES, "this has no end"
            except AssertionError as e:
                events = [self.event]
                while found[state]:
                    state, event = found[state]
                    events.insert(0, event)
                raise AssertionError("after %s" % events) from e
        return len(found)


# name: what _EveryOrder gets
EVERY_ORDER = {
    "two": {"gib": (2, 1), "starts": 2, "nobodys": 768, "in_use": 256},
    "two-faults": {"gib": (2, 1), "nobodys": 256, "faults": 2},
    "two-manual": {"gib": (2, 1), "manual": 512, "faults": 1, "ran": UUID},
    "two-by-hand": {"gib": (2, 1), "nobodys": 768, "in_use": 256, "changes": 1},
    "two-by-hand-faults": {"gib": (2, 1), "nobodys": 256, "changes": 1, "faults": 1, "ran": UUID},
    "three": {"gib": (2, 1, 1)},
    "three-faults": {"gib": (1, 2, 1), "faults": 1, "ran": OTHER},
    "three-manual": {"gib": (2, 1, 2), "manual": 512, "ran": UUID},
    "three-by-hand": {"gib": (2, 1, 2), "changes": 1, "ran": UUID},
}


@pytest.mark.parametrize("name", EVERY_ORDER)
def test_bluevm_qemuhook_every_order(tmp_path, name):
    lives = _EveryOrder(tmp_path, **EVERY_ORDER[name])
    assert lives.search() > 500
    # It was about VMs that start while another one stops
    assert lives.left > 50


########################
# Pages kept by hand   #
########################


def test_bluevm_qemuhook_alloc_free(big):
    big.set_pool(100)
    assert big.alloc(1000) == {"added": 1000, "page_kib": SIZE}
    # The caller asked for 1000 more, whatever was there
    assert big.pool() == (1100, 1100, 0)
    entry = big.ledger.load(MANUAL)
    assert "uuid" not in entry
    assert (entry["kind"], entry["state"], entry["needed"]) == ("manual", "allocated", 1000)
    assert (entry["persistent_before"], entry["target"]) == (100, 1100)
    assert big.log.lines == [("info", "reserved 1000 huge pages of 2048 KiB")]
    assert big.free() == {"freed": 1000, "page_kib": SIZE}
    assert big.pool() == (100, 100, 0)
    assert not big.ledgers()
    # Nothing reserved, nothing to give back
    assert big.free() == {"freed": 0}
    assert big.pool() == (100, 100, 0)


def test_bluevm_qemuhook_alloc_exists(big):
    big.alloc(1000)
    with pytest.raises(HookError) as excinfo:
        big.alloc(500)
    assert excinfo.value.code == "manual-exists"
    assert excinfo.value.message().startswith("1000 huge pages of 2048 KiB are already reserved")
    assert big.pool() == (1000, 1000, 0)
    # One reservation for each page size
    big.builder.hugepage_pool(GIB_PAGE)
    big.alloc(2, GIB_PAGE)
    assert big.ledgers() == {MANUAL: "allocated", "manual-1048576": "allocated"}
    assert big.free(GIB_PAGE)["freed"] == 2
    assert big.pool() == (1000, 1000, 0)
    for pages in (0, -1):
        with pytest.raises(ValueError, match="no pages to reserve"):
            big.alloc(pages)


def test_bluevm_qemuhook_alloc_fails(big):
    big.set_pool(100)
    big.io.contiguous_pages = 600
    with pytest.raises(HookError) as excinfo:
        big.alloc(1000)
    assert excinfo.value.code == "manual-alloc-failed"
    assert excinfo.value.message().startswith("Could only reserve 600 of 1000 huge pages")
    assert "The free memory is too fragmented" in excinfo.value.message()
    assert big.pool() == (100, 100, 0)
    assert not big.ledgers()
    # The caller looked at the memory a while ago, and now it is not enough
    big.io.contiguous_pages = None
    big.builder.meminfo(128 * GIB, 1000 * SIZE - 1)
    with pytest.raises(HookError) as excinfo:
        big.alloc(1000)
    assert excinfo.value.code == "manual-alloc-no-memory"
    assert excinfo.value.message().startswith("Could only reserve 999 of 1000 huge pages")
    assert "The memory ran out" in excinfo.value.message()
    assert big.pool() == (100, 100, 0)
    assert big.available() == 1000 * SIZE - 1
    assert not big.ledgers()
    big.io.raise_on_set = errno.EACCES
    with pytest.raises(HookError) as excinfo:
        big.alloc(1000)
    assert excinfo.value.code == "pool-write-failed"
    assert not big.ledgers()


def test_bluevm_qemuhook_alloc_signal(big):
    # Ctrl-C while the kernel makes the pages: it stops and reports success.
    # The second try gets the rest, unless a signal comes then too.
    big.set_pool(100)
    big.io.signal_after = [13]
    assert big.alloc(700) == {"added": 700, "page_kib": SIZE}
    assert big.io.writes == [("set", SIZE, 800), ("compact",), ("set", SIZE, 800)]
    big.free()
    big.io.signal_after = [13, 22]
    with pytest.raises(HookError) as excinfo:
        big.alloc(700)
    assert excinfo.value.code == "manual-alloc-failed"
    assert excinfo.value.fields["got"] == 35
    assert big.pool() == (100, 100, 0)
    assert not big.ledgers()


def test_bluevm_qemuhook_alloc_interrupted(big, monkeypatch):
    # T-05: it dies between the write and its "allocated" ledger
    big.set_pool(100)
    save = big.ledger.save
    with monkeypatch.context() as patch:
        patch.setattr(
            big.ledger, "save", lambda e: save(e) if e["state"] == "allocating" else _crash()
        )
        with pytest.raises(SimulatedCrash):
            big.alloc(1000)
    assert big.ledgers() == {MANUAL: "allocating"}
    assert big.pool() == (1100, 1100, 0)
    # Still reserved for the next "alloc", and "free" returns just those
    with pytest.raises(HookError) as excinfo:
        big.alloc(1000)
    assert excinfo.value.code == "manual-exists"
    assert big.free()["freed"] == 1000
    assert big.pool() == (100, 100, 0)


def test_bluevm_qemuhook_free_keeps_vm_pages(big):
    # The VM took what was reserved and added the rest
    big.alloc(INSTALL_PAGES)
    assert big.prepare()["added"] == 4096
    big.io.set_in_use(SIZE, DEFAULT_PAGES)
    big.started()
    assert big.free()["freed"] == INSTALL_PAGES
    # Its pages all stay with it, those of the reservation as surplus
    assert big.pool() == (4096, 0, INSTALL_PAGES)
    big.io.set_in_use(SIZE, 0)
    assert big.pool() == (4096, 4096, 0)
    big.release()
    assert big.pool() == (0, 0, 0)


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ({"state": "starting"}, True),
        # Its "prepare" died, so it does not start any more
        ({"state": "allocating"}, False),
        ({"state": "running"}, False),
        ({"state": "starting", "created": 100.0}, False),
        ({"state": "starting", "page_kib": GIB_PAGE}, False),
    ],
)
def test_bluevm_qemuhook_free_while_starting(big, change, refused):
    # A VM that starts may count on the reserved pages
    big.alloc(1000)
    big.ledger.save(_entry(OTHER, added=0, **dict({"created": 101.0}, **change)))
    big.env.boottime.set(1000.0)
    if refused:
        with pytest.raises(HookError) as excinfo:
            big.free()
        assert excinfo.value.code == "vm-starting"
        assert big.pool() == (1000, 1000, 0)
        assert big.ledgers()[MANUAL] == "allocated"
    else:
        assert big.free()["freed"] == 1000


def test_bluevm_qemuhook_free_other_size(big):
    # Only the pages that a starting VM may count on have to stay
    big.builder.hugepage_pool(GIB_PAGE)
    big.alloc(1000)
    big.alloc(2, GIB_PAGE)
    big.ledger.save(_entry(OTHER, added=0, state="starting", page_kib=GIB_PAGE))
    with pytest.raises(HookError) as excinfo:
        big.free(GIB_PAGE)
    assert excinfo.value.fields == {"size": GIB_PAGE}
    assert big.pool(GIB_PAGE) == (2, 2, 0)
    assert big.free()["freed"] == 1000


def test_bluevm_qemuhook_release_stale(big):
    for number, uuid in enumerate((UUID, OTHER), start=1):
        big.prepare(8, uuid)
        big.io.set_in_use(SIZE, number * 4096)
        big.started(uuid)
    assert big.prepare(8, THIRD)["added"] == 4096
    big.alloc(100)
    candidates = [big.ledger.load(key) for key in (UUID, OTHER, THIRD, MANUAL)]
    # Two of them stopped. One starts again after the caller looked.
    big.io.set_in_use(SIZE, 0)
    big.release(OTHER)
    big.env.boottime.set(1500.0)
    # It adds none: the pages of the first one are free
    assert big.prepare(8, OTHER)["added"] == 0
    results = qemuhook.release_stale(big.io, big.ledger, candidates, big.log)
    assert results == [
        # So they stay until the VMs that start have theirs
        {"key": UUID, "freed": 0, "kept": "starting"},
        {"key": OTHER, "freed": 0, "kept": "changed"},
        {"key": THIRD, "freed": 0, "kept": "starting"},
        # The pages reserved by hand are the business of "free"
        {"key": MANUAL, "freed": 0, "kept": "changed"},
    ]
    states = {OTHER: "running", THIRD: "starting", MANUAL: "allocated"}
    big.io.set_in_use(SIZE, 4096)
    big.started(OTHER)
    assert big.stale(UUID)[0]["kept"] == "starting"
    assert big.ledgers() == dict(states, **{UUID: "running"})
    # 900 s after its "prepare" the third one will not start any more
    big.env.boottime.set(1900.0)
    assert big.stale(UUID, THIRD) == [
        {"key": UUID, "freed": 4096, "kept": None},
        {"key": THIRD, "freed": 4096, "kept": None},
    ]
    assert big.log.lines[-1] == ("info", "%s: gave back 4096 huge pages" % THIRD)
    big.io.set_in_use(SIZE, 0)
    # One that is gone meanwhile
    results = qemuhook.release_stale(big.io, big.ledger, candidates[:1], big.log)
    assert results == [{"key": UUID, "freed": 0, "kept": "changed"}]
    assert not qemuhook.release_stale(big.io, big.ledger, [], big.log)
    big.release(OTHER)
    big.free()
    assert big.pool() == (0, 0, 0)


#############
# The lock  #
#############


class _OtherHolder:
    """Another process that holds the ledger lock until close()"""

    def __init__(self, host):
        path = host.local(qemuhook.LOCK_PATH)
        self._fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close(self):
        os.close(self._fd)


def test_bluevm_qemuhook_lock_excludes(host):
    with host.ledger.lock(1):
        with pytest.raises(BlockingIOError):
            _OtherHolder(host)
    other = _OtherHolder(host)
    with pytest.raises(HookError):
        with host.ledger.lock(1):
            raise AssertionError("two holders")
    other.close()
    # Two hooks at the same time
    second = fakes.ENV_SEAMS["ledger"](host.env)
    with host.ledger.lock(1):
        with pytest.raises(HookError) as excinfo:
            with second.lock(1):
                raise AssertionError("two hooks")
    assert excinfo.value.code == "lock-timeout"
    with second.lock(1):
        pass
    # An exception lets it go too
    with pytest.raises(KeyError):
        with host.ledger.lock(1):
            raise KeyError("x")
    _OtherHolder(host).close()


def test_bluevm_qemuhook_lock_timeout(host, capsys):
    host.prepare()
    held = _OtherHolder(host)
    before = host.ledger.load(UUID)
    slept = host.env.monotonic.slept
    # "prepare" gives up after 20 s, before a virtqemud that stops gives up
    # on the hook (30 s)
    assert host.run("prepare") == 1
    err = capsys.readouterr().err
    assert "Another huge page operation of blueVM did not finish within 20 s" in err
    assert set(slept) == {0.1}
    assert 20 <= sum(slept) < 20.2
    # libvirt holds the lock of the VM during "started": only a little then
    slept.clear()
    assert host.run("started") == 0
    assert 5 <= sum(slept) < 5.2
    assert host.errors()[-1].startswith("started win11: Another huge page operation of blueVM did")
    assert host.errors()[-1].endswith("within 5 s. Try again. (lock-timeout)")
    # "release" keeps the ledger for "hugepages free --stale"
    slept.clear()
    assert host.run("release") == 0
    assert 20 <= sum(slept) < 20.2
    assert host.errors()[-1].endswith("(lock-timeout)")
    assert host.ledger.load(UUID) == before
    assert host.pool() == (DEFAULT_PAGES, DEFAULT_PAGES, 0)
    for call in (lambda: host.alloc(1), host.free, lambda: host.stale(UUID)):
        with pytest.raises(HookError) as excinfo:
            call()
        assert excinfo.value.code == "lock-timeout"
        assert excinfo.value.fields == {"seconds": 20}
    held.close()
    assert host.run("release") == 0
    assert host.pool() == (0, 0, 0)


def test_bluevm_qemuhook_lock_waits(host, monkeypatch):
    # The other holder finishes meanwhile
    held = _OtherHolder(host)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            held.close()

    monkeypatch.setattr(host.ledger, "_sleep", sleep)
    assert host.prepare()["added"] == DEFAULT_PAGES
    assert sleeps == [0.1, 0.1, 0.1]


def test_bluevm_qemuhook_lock_file(host, monkeypatch):
    local = host.local(qemuhook.LOCK_PATH)
    real = os.open

    def checked_open(path, flags, *args, **kwargs):
        # An open that waits for the other end would hold up libvirt for ever
        if path == local and os.path.lexists(local) and stat.S_ISFIFO(os.lstat(local).st_mode):
            assert flags & os.O_NONBLOCK
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked_open)
    for make in (
        lambda: os.symlink(host.local("/run/other"), local),
        lambda: os.symlink(host.local("/etc/os-release"), local),
        lambda: os.mkdir(local, 0o755),
        lambda: os.mkfifo(local, 0o600),
    ):
        make()
        with pytest.raises((OSError, HookError)):
            host.prepare()
        assert not os.path.exists(host.local("/run/other"))
        host.builder.remove(qemuhook.LOCK_PATH)
    assert not host.io.writes
    host.prepare()


@pytest.mark.parametrize("mode", [0o400, 0o644, 0o666, 0o4600])
def test_bluevm_qemuhook_lock_file_mode(host, monkeypatch, mode):
    # Who may open the file can hold the lock, so a wrong mode is put right,
    # or the start is refused
    host.builder.write(qemuhook.LOCK_PATH, "", mode=mode)
    host.prepare()
    assert _mode(host, qemuhook.LOCK_PATH) == 0o600
    host.release()
    host.builder.write(qemuhook.LOCK_PATH, "", mode=mode)
    host.io.writes.clear()
    _refuse_changes(monkeypatch, host.local(qemuhook.LOCK_PATH))
    assert host.run("prepare") == 1
    assert host.errors()[-1].endswith("PermissionError: [Errno 13] Permission denied (internal)")
    assert not host.io.writes


def _refuse_changes(monkeypatch, local):
    """Like SELinux for a file that the hook may only read and lock"""
    real_open, real_fchmod = os.open, os.fchmod

    def refusing_open(path, flags, *args, **kwargs):
        if path == local and flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return real_open(path, flags, *args, **kwargs)

    def refusing_fchmod(fd, mode):
        if os.path.samestat(os.fstat(fd), os.lstat(local)):
            raise PermissionError(errno.EACCES, "Permission denied")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "open", refusing_open)
    monkeypatch.setattr(os, "fchmod", refusing_fchmod)


def test_bluevm_qemuhook_lock_file_label(host, monkeypatch):
    # When bluevm-host made the lock file, its SELinux type is not that of
    # the hook's own files: the hook may read and lock it, but not change it
    host.alloc(5)
    host.free()
    local = host.local(qemuhook.LOCK_PATH)
    before = os.stat(local)
    _refuse_changes(monkeypatch, local)
    for operation in ("prepare", "started", "release"):
        assert host.run(operation) == 0
    assert not host.errors()
    assert host.pool() == (0, 0, 0)
    assert os.stat(local) == before
    # It is a real lock all the same
    held = _OtherHolder(host)
    assert host.run("prepare") == 1
    assert host.errors()[-1].endswith("(lock-timeout)")
    held.close()


class _WatchingLog(fakes.ListLog):
    """
    A log that nobody may write to while the ledger lock is held. It keeps
    what did in ``under_lock``: the hook ignores whatever a log raises.
    """

    def __init__(self, ledger):
        super().__init__()
        self._ledger = ledger
        self.under_lock = []

    def _watch(self, text):
        if self._ledger.held:
            self.under_lock.append(text)

    def info(self, text):
        self._watch(text)
        super().info(text)

    def error(self, text):
        self._watch(text)
        super().error(text)


def test_bluevm_qemuhook_lock_covers(big, monkeypatch):
    # libvirt holds the lock of a VM while its hook waits for this one, so
    # what happens under it must be complete, short, and call nobody. The
    # functions get the log itself here, as from bluevm-host: run_hook()
    # would keep the lines until its end.
    calls = []

    def watch(target, name):
        real = getattr(target, name)

        def call(*args, **kwargs):
            calls.append((name, big.ledger.held))
            return real(*args, **kwargs)

        monkeypatch.setattr(target, name, call)

    for name in ("read_pool", "set_persistent", "compact"):
        watch(big.io, name)
    names = ("load", "files", "pending_need", "waiting", "protected_pages", "save", "delete")
    for name in names:
        watch(big.ledger, name)
    big.log = _WatchingLog(big.ledger)
    # A file that each operation complains about, and pages in use
    big.builder.write(qemuhook.LEDGER_DIR + "/odd.json", "x", mode=0o600)

    def used(expected):
        assert all(held for _name, held in calls), calls
        assert {name for name, _held in calls} >= set(expected), calls
        assert not big.ledger.held
        assert big.log.lines
        assert not big.log.under_lock
        calls.clear()
        big.log.lines.clear()

    everything = ("read_pool", "set_persistent", "save", "delete", "load", "files")
    big.io.contiguous_pages = 12000
    big.io.after_compact_pages = 12000
    big.prepare()
    used(("read_pool", "pending_need", "set_persistent", "compact", "save", "load"))
    # Once more, over the ledger of the run before
    big.prepare()
    used((*everything, "pending_need", "protected_pages"))
    big.started()
    used(("load", "save"))
    big.io.set_in_use(SIZE, 100)
    # A VM that starts gets what the first one leaves
    big.prepare(8, OTHER)
    calls.clear()
    big.release()
    used((*everything, "waiting", "protected_pages"))
    big.release(OTHER)
    used(everything)
    big.alloc(10)
    used(("read_pool", "set_persistent", "save", "load"))
    big.free()
    used((*everything, "pending_need", "protected_pages"))
    big.prepare(8)
    candidates = [big.ledger.load(UUID)]
    big.env.boottime.set(5000.0)
    calls.clear()
    qemuhook.release_stale(big.io, big.ledger, candidates, big.log)
    used((*everything, "pending_need", "protected_pages"))
    # Refused under the lock
    big.builder.meminfo(128 * GIB, GIB)
    with pytest.raises(HookError):
        big.prepare()
    used(("read_pool", "pending_need"))


def test_bluevm_qemuhook_no_lock_without_pages(host):
    # The other blueVM VMs never wait for a VM that takes its pages
    held = _OtherHolder(host)
    for operation in ("prepare", "started", "release"):
        assert host.run(operation, _domain(backing="")) == 0
    assert host.release() == {"freed": 0}
    assert not host.ledger.writes
    assert not host.env.monotonic.slept
    held.close()


################
# The ledgers  #
################


def _mode(host, hostpath):
    return stat.S_IMODE(os.lstat(host.local(hostpath)).st_mode)


def _ledger_path(key=UUID):
    return "%s/%s.json" % (qemuhook.LEDGER_DIR, key)


@pytest.mark.parametrize("umask", [0o077, 0o002, 0o000, 0o277])
@pytest.mark.parametrize("made", ["nothing", "wrong", "tmpfiles"])
def test_bluevm_qemuhook_ledger_modes(host, umask, made):
    # Whoever made them first, with whatever umask (T-09)
    if made == "nothing":
        host.builder.remove("/run/bluevm")
    if made == "wrong":
        host.builder.mkdir("/run/bluevm", 0o700)
        host.builder.mkdir(qemuhook.LEDGER_DIR, 0o755)
        host.builder.write(qemuhook.LOCK_PATH, "", mode=0o666)
    old = os.umask(umask)
    try:
        host.prepare()
        host.started()
    finally:
        os.umask(old)
    assert _mode(host, "/run/bluevm") == 0o755
    assert _mode(host, qemuhook.LEDGER_DIR) == 0o700
    assert _mode(host, qemuhook.LOCK_PATH) == 0o600
    assert _mode(host, _ledger_path()) == 0o600
    assert os.listdir(host.local(qemuhook.LEDGER_DIR)) == [UUID + ".json"]


def test_bluevm_qemuhook_ledger_content(host):
    # SEC-23: who may read /run learns no VM name, and neither does root
    assert host.run("prepare") == 0
    with open(host.local(_ledger_path()), encoding="utf-8") as f:
        text = f.read()
    assert text.index("\n") == len(text) - 1
    entry = json.loads(text)
    assert entry == host.ledger.load(UUID)
    assert "name" not in entry
    assert "win11" not in text


def test_bluevm_qemuhook_ledger_dirs_mode(host, monkeypatch, capsys):
    # A file system that takes no modes
    host.builder.mkdir(qemuhook.LEDGER_DIR, 0o755)
    monkeypatch.setattr(os, "fchmod", lambda _fd, _mode: None)
    assert host.run("prepare") == 1
    text = "/run/bluevm/hugepages is no directory of the root user with mode 0700"
    assert text in capsys.readouterr().err
    assert not host.io.writes


def test_bluevm_qemuhook_ledger_dirs_refused(host, tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    for hostpath in (qemuhook.LEDGER_DIR, "/run/bluevm"):
        host.builder.remove(hostpath)
        os.symlink(str(outside), host.local(hostpath))
        assert host.run("prepare") == 1
        assert "%s is no directory of the root user" % hostpath in capsys.readouterr().err
        host.builder.remove(hostpath)
    host.builder.write("/run/bluevm", "a file")
    assert host.run("prepare") == 1
    host.builder.remove("/run/bluevm")
    assert not list(outside.iterdir())
    # Of another user (nobody runs chown here: the trusted user varies)
    host.builder.mkdir(qemuhook.LEDGER_DIR, 0o700)
    host.ledger.trusted_uid = os.getuid() + 1
    assert host.run("prepare") == 1
    assert "/run/bluevm is no directory of the root user" in capsys.readouterr().err
    assert not host.io.writes
    assert not os.path.exists(host.local(qemuhook.LOCK_PATH))


def test_bluevm_qemuhook_ledger_lock_owner(host, monkeypatch):
    # The lock file of another user: who owns it could keep it for ever
    monkeypatch.setattr(host.ledger, "ensure_dirs", lambda: None)
    host.builder.write(qemuhook.LOCK_PATH, "", mode=0o644)
    host.ledger.trusted_uid = os.getuid() + 1
    with pytest.raises(HookError, match="hugepages.lock is no file of the root user"):
        host.prepare()
    assert not host.io.writes
    assert _mode(host, qemuhook.LOCK_PATH) == 0o644


# name: the content of a file that is no ledger of UUID
CORRUPT = {
    "empty": b"",
    "binary": b"\xff\xfe\x00",
    "cut-off": json.dumps(_entry()).encode()[:-5],
    "list": b"[]",
    "text": b'"x"',
    "deep": b"[" * 60000,
    "no-fields": b'{"format": 1}',
    "no-format": json.dumps(_entry(format=None)).encode(),
    "old-format": json.dumps(_entry(format=0)).encode(),
    "text-format": json.dumps(_entry(format="2")).encode(),
    "true-format": json.dumps(_entry(format=True)).encode(),
    "negative": json.dumps(_entry(added=-1)).encode(),
    "true": json.dumps(_entry(added=True)).encode(),
    "float": json.dumps(_entry(target=1.5)).encode(),
    "null": json.dumps(_entry(needed=None)).encode(),
    "no-target": json.dumps({k: v for k, v in _entry().items() if k != "target"}).encode(),
    "no-page": json.dumps(_entry(page_kib=0)).encode(),
    "nan": json.dumps(_entry(created=float("nan"))).encode(),
    "infinity": json.dumps(_entry(created=float("inf"))).encode(),
    "time-text": json.dumps(_entry(updated="now")).encode(),
    "time-negative": json.dumps(_entry(updated=-1)).encode(),
    "kind": json.dumps(_entry(kind="other")).encode(),
    "state": json.dumps(_entry(state="allocated")).encode(),
    "releasing": json.dumps(_entry(state="releasing")).encode(),
    "other-vm": json.dumps(_entry(OTHER)).encode(),
    "no-uuid": json.dumps({k: v for k, v in _entry().items() if k != "uuid"}).encode(),
    "manual": json.dumps(_manual_entry()).encode(),
    "manual-state": json.dumps(_manual_entry(state="running")).encode(),
    "too-large": json.dumps(_entry(more="x" * 70000)).encode(),
}


@pytest.mark.parametrize("name", CORRUPT)
def test_bluevm_qemuhook_ledger_corrupt(big, name):
    # Never counted, never deleted or replaced, but logged and shown
    data = CORRUPT[name]
    big.builder.write(_ledger_path(), data, mode=0o600)
    found = big.ledger.read(UUID)
    assert (found.status, found.entry) == ("corrupt", None)
    assert found.reason
    assert [item.status for item in big.ledger.files()] == ["corrupt"]
    assert big.ledger.pending_need(SIZE) == big.ledger.protected_pages(SIZE) == 0
    assert big.ledger.load(UUID) is None
    # Another VM starts and stops as always
    big.prepare(uuid=OTHER)
    big.release(OTHER)
    big.alloc(100)
    big.free()
    assert big.pool() == (0, 0, 0)
    text = "ignoring the corrupt ledger %s.json: %s" % (UUID, found.reason)
    assert big.errors() == [text] * 4
    # This one does not: its pages could not be recorded
    big.io.writes.clear()
    with pytest.raises(HookError, match="is corrupt .* and is not replaced; remove it by hand"):
        big.prepare()
    assert big.release() == {"freed": 0}
    big.started()
    assert not big.io.writes
    with open(big.local(_ledger_path()), "rb") as f:
        assert f.read() == data
    # The next start works once somebody removed it
    big.builder.remove(_ledger_path())
    big.prepare()


def test_bluevm_qemuhook_ledger_foreign(big, capsys):
    # From a newer hook: not counted, and never touched (SEC-20)
    entry = _entry(format=2, state="starting", needed=5, added=5, created=1000.0)
    entry["more"] = {"a": 1}
    data = json.dumps(entry)
    big.builder.write(_ledger_path(), data, mode=0o600)
    found = big.ledger.read(UUID)
    assert (found.status, found.entry) == ("foreign", None)
    assert found.reason == "ledger format 2"
    assert big.ledger.pending_need(SIZE) == big.ledger.protected_pages(SIZE) == 0
    big.prepare(uuid=OTHER)
    big.release(OTHER)
    assert big.errors() == ["ignoring the foreign ledger %s.json: ledger format 2" % UUID] * 2
    assert big.run("release") == 0
    assert big.run("prepare") == 1
    assert "is foreign (ledger format 2) and is not replaced" in capsys.readouterr().err
    with open(big.local(_ledger_path()), encoding="utf-8") as f:
        assert f.read() == data
    # The format alone counts, so its other fields may be anything
    big.builder.write(_ledger_path(), '{"format": 3}', mode=0o600)
    assert big.ledger.read(UUID).status == "foreign"
    assert not [item for item in big.io.writes if item[0] == "set" and item[2] not in (0, 12288)]


def test_bluevm_qemuhook_ledger_file_kinds(host, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_entry()), encoding="utf-8")
    local = host.local(_ledger_path())
    for make, reason in (
        (lambda: os.symlink(str(outside), local), "Too many levels|symbolic"),
        (lambda: os.mkdir(local, 0o700), "no regular file of the root user"),
        (lambda: os.mkfifo(local, 0o600), "no regular file of the root user"),
        (lambda: host.builder.write(_ledger_path(), json.dumps(_entry()), 0o620), "can write"),
        (lambda: host.builder.write(_ledger_path(), json.dumps(_entry()), 0o602), "can write"),
    ):
        make()
        found = host.ledger.read(UUID)
        assert found.status == "corrupt"
        assert re.search(reason, found.reason), found.reason
        host.builder.remove(_ledger_path())
    host.builder.write(_ledger_path(), json.dumps(_entry()), 0o600)
    assert host.ledger.read(UUID).status == "valid"
    host.ledger.trusted_uid = os.getuid() + 1
    assert host.ledger.read(UUID).reason == "no regular file of the root user"


def test_bluevm_qemuhook_ledger_not_readable(host, monkeypatch):
    # Not even the kernel lets another user look: that is no corrupt ledger
    host.ledger.save(_entry())
    real = os.open

    def refuse(path, *args, **kwargs):
        if path.endswith(".json"):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refuse)
    for call in (host.ledger.files, lambda: host.ledger.read(UUID)):
        with pytest.raises(PermissionError):
            call()


def test_bluevm_qemuhook_ledger_gone_meanwhile(host, monkeypatch):
    # "hugepages status" takes no lock, so a VM can stop while it reads
    host.ledger.save(_entry())
    host.ledger.save(_entry(OTHER))
    real = host.ledger.read

    def read(key):
        host.builder.remove(_ledger_path(OTHER))
        return real(key)

    monkeypatch.setattr(host.ledger, "read", read)
    assert host.ledgers() == {UUID: "running"}


def test_bluevm_qemuhook_ledger_names(host):
    # Files that are no ledgers by their name, and names that are no keys
    upper = UUID.replace("1111", "ABCD")
    for name in ("%s.json" % UUID, "%s.json" % MANUAL, "x.json", "%s.json" % upper):
        host.builder.write("%s/%s" % (qemuhook.LEDGER_DIR, name), "{", mode=0o600)
    for name in (".tmp-%s.json-12" % UUID, "README", "a.json.bak"):
        host.builder.write("%s/%s" % (qemuhook.LEDGER_DIR, name), "{", mode=0o600)
    keys = [item.key for item in host.ledger.files()]
    assert keys == sorted([UUID, MANUAL, "x", upper])
    for key in ("../../etc/x", "", UUID + "\n", upper, "manual-0", "manual-02048", "manual-"):
        assert host.ledger.read(key).reason == "not the name of a ledger", key
    host.builder.remove(qemuhook.LEDGER_DIR)
    assert host.ledger.files() == []
    assert host.ledger.read(UUID) is None


def test_bluevm_qemuhook_ledger_save_order(host, monkeypatch):
    # Complete on disk before the old one is replaced
    events = []

    def watch(name):
        real = getattr(os, name)

        def call(*args):
            kind = None
            if name == "fsync":
                kind = "dir" if stat.S_ISDIR(os.fstat(args[0]).st_mode) else "file"
            events.append((name, kind))
            return real(*args)

        monkeypatch.setattr(os, name, call)

    host.ledger.save(_entry())
    for name in ("fsync", "rename", "unlink"):
        watch(name)
    # Left by a process that died, with the same process id
    left = "%s/.tmp-%s.json-%d" % (qemuhook.LEDGER_DIR, UUID, os.getpid())
    host.builder.write(left, "rubbish", mode=0o644)
    host.ledger.save(_entry(added=5))
    assert events[1:] == [("fsync", "file"), ("rename", None), ("fsync", "dir")]
    assert host.ledger.load(UUID)["added"] == 5
    assert _mode(host, _ledger_path()) == 0o600
    events.clear()
    host.ledger.delete(UUID)
    assert events == [("unlink", None), ("fsync", "dir")]
    host.ledger.delete(UUID)


def test_bluevm_qemuhook_ledger_save_fails(host, monkeypatch):
    # The old ledger stays when the new one cannot be written
    host.ledger.save(_entry())

    def rename(source, _target):
        raise OSError(errno.ENOSPC, "no space", source)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        with pytest.raises(OSError, match="no space"):
            host.ledger.save(_entry(added=5))
    assert os.listdir(host.local(qemuhook.LEDGER_DIR)) == [UUID + ".json"]
    assert host.ledger.load(UUID)["added"] == 100
    # A mistake in blueVM's own code is no file either
    for entry in (_entry(state="allocated"), _entry(added=-1), _entry(format=2)):
        with pytest.raises(ValueError, match="^ledger entry"):
            host.ledger.save(entry)
    with pytest.raises(HookError, match="not the name of a ledger"):
        host.ledger.save(_entry("../../x"))
    assert host.ledger.load(UUID)["added"] == 100


def test_bluevm_qemuhook_save_fails_before_pool(host, monkeypatch, capsys):
    # Without a ledger the pool is not touched, and the VM does not start
    def save(_entry):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(host.ledger, "save", save)
    assert host.run("prepare") == 1
    assert "Internal error: OSError: [Errno 28]" in capsys.readouterr().err
    assert not host.io.writes


def test_bluevm_qemuhook_unprivileged(tmp_path):
    # Another user than root: refused at the first look, nothing recorded
    # as a violation, and nothing made in /run
    host = Host(tmp_path, euid=1000)
    before = fakes.tree_snapshot(host.env.root)
    for call in (
        host.ledger.files,
        lambda: host.ledger.read(UUID),
        lambda: host.ledger.load(MANUAL),
        lambda: host.ledger.save(_entry()),
        lambda: host.ledger.delete(UUID),
        lambda: host.ledger.lock(1).__enter__(),  # pylint: disable=unnecessary-dunder-call
        host.free,
        lambda: host.alloc(5),
        lambda: host.io.set_persistent(SIZE, 5),
    ):
        with pytest.raises(PermissionError):
            call()
    assert not host.io.compact()
    assert fakes.tree_snapshot(host.env.root) == before
    host.builder.remove("/run/bluevm")
    with pytest.raises(PermissionError):
        host.alloc(5)
    assert not os.path.exists(host.local("/run/bluevm"))


def test_bluevm_qemuhook_boottime():
    # Suspended time counts, as for the times in the ledgers
    # pylint: disable=protected-access
    before = qemuhook.time.clock_gettime(qemuhook.time.CLOCK_BOOTTIME)
    now = qemuhook._boottime()
    assert before <= now <= qemuhook.time.clock_gettime(qemuhook.time.CLOCK_BOOTTIME)


######################
# The host inventory #
######################

NVME_BRIDGE = "0000:00:02.1"
USB_BRIDGE = "0000:00:02.2"
# A second controller for disks that tests add
SATA = "0000:05:00.0"
USB_PATH = "/sys/devices/pci0000:00/%s/%s/usb1" % (USB_BRIDGE, USB)
KEYBOARD = {
    "vendor": 0xFFFE,
    "product": 0x1001,
    "bus": 1,
    "device": 2,
    "path": USB_PATH + "/1-2",
    "what": ["keyboard on USB device fffe:1001"],
}
ROOT_REASONS = ["/", "/home", "/boot", "/boot/efi", "btrfs"]


def _add_disk(host, name="sda", parts=("sda1", "sda2"), devnum="8:0", bdf=SATA):
    """A disk on a second controller, on which the host has nothing yet"""
    if bdf not in host.builder.devpaths:
        host.builder.pci(bdf, 0xFFFE, 0x0004, 0x010601, driver="ahci", group=20)
    return host.builder.block(name, bdf, parts, devnum=devnum)


def _mount(host, line):
    """One more line in /proc/self/mountinfo"""
    text = host.io.read_text("/proc/self/mountinfo")
    host.builder.write("/proc/self/mountinfo", "%s\n%s\n" % (text, line), mode=0o444)


def _mount_dev(host, devnum, mountpoint, source, fstype="ext4"):
    line = "90 60 %s / %s rw,relatime shared:7 master:1 - %s %s rw"
    _mount(host, line % (devnum, mountpoint, fstype, source))


def _inventory(host):
    """host_inventory() through the hook's own reader, after comparing it with HostFS"""
    inventory = qemuhook.host_inventory(host.io)
    assert vars(qemuhook.host_inventory(host.env.hostfs)) == vars(inventory)
    return inventory


def test_bluevm_qemuhook_inventory_reference(host):
    inventory = _inventory(host)
    # zram0 is a disk without hardware, which is no error
    assert vars(inventory) == {
        "storage_names": {
            "nvme0n1p3": ["/", "/home", "btrfs"],
            "nvme0n1p2": ["/boot"],
            "nvme0n1p1": ["/boot/efi"],
            "nvme0n1": ROOT_REASONS,
            "zram0": ["swap"],
        },
        "storage_disks": {"nvme0n1", "zram0"},
        "storage_devnums": {"259:0", "259:1", "259:2", "259:3", "251:0"},
        "storage_pci": {NVME_BRIDGE: ROOT_REASONS, NVME: ROOT_REASONS},
        "storage_usb": [],
        "esp_devnums": {"259:1"},
        "keyboards": [KEYBOARD],
        "input_pci": {USB_BRIDGE: KEYBOARD["what"], USB: KEYBOARD["what"]},
        "errors": [],
    }


@pytest.mark.parametrize("missing", ["input", "protocol"])
def test_bluevm_qemuhook_inventory_keyboard_twice(host, missing):
    # Each of the two ways finds the keyboard alone (S-NF-02)
    if missing == "input":
        host.builder.remove("/sys/class/input")
    else:
        host.builder.write(USB_PATH + "/1-2/1-2:1.0/bInterfaceProtocol", "00\n")
    inventory = _inventory(host)
    assert inventory.keyboards == [KEYBOARD]
    assert sorted(inventory.input_pci) == [USB_BRIDGE, USB]
    host.builder.remove("/sys/class/input")
    host.builder.remove("/sys/bus/usb/devices/1-2")
    assert not _inventory(host).keyboards


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        (KEYBOARD_KEYS, True),
        # On a 32-bit kernel the last word has half as many digits
        ("10000 7 ff9f207a c14057ff febeffdf ffefffff ffffffff fffffffe", True),
        ("fffffffe", True),
        # A mouse with buttons, a power button, media keys
        ("ffff0000 0 0 0 0", False),
        ("10000000000000 0", False),
        ("3e000b00000000 0 0 0", False),
        # One key short at either end of what udev asks for
        ("fffffffc", False),
        ("7ffffffe", False),
        ("", False),
        ("xyz", False),
    ],
)
def test_bluevm_qemuhook_inventory_key_bits(host, keys, expected):
    # The test of udev's input_id for ID_INPUT_KEYBOARD
    host.builder.usb_device(USB, "7", 0xFFFE, 0x1007, [(3, 0, 0, keys or " ")])
    products = [device["product"] for device in _inventory(host).keyboards]
    assert products == ([0x1001, 0x1007] if expected else [0x1001])


@pytest.mark.parametrize(
    ("interface", "expected"),
    [((3, 1, 1), True), ((3, 1, 2), False), ((3, 0, 1), False), ((8, 1, 1), False)],
)
def test_bluevm_qemuhook_inventory_boot_protocol(host, interface, expected):
    # The second interface of a device with more than one
    interfaces = [(0xFF, 0, 0, ""), (*interface, "")]
    host.builder.usb_device(USB, "7", 0xFFFE, 0x1007, interfaces)
    products = [device["product"] for device in _inventory(host).keyboards]
    assert products == ([0x1001, 0x1007] if expected else [0x1001])


def test_bluevm_qemuhook_inventory_devnum_link(host):
    # /sys/dev/block names a device number, and is asked first
    host.builder.write("/sys/class/block/nvme0n1p2/dev", "1:1\n")
    assert "cannot find the disk of /boot" in _inventory(host).errors[0]
    host.builder.symlink("/sys/dev/block/259:2", "/sys/class/block/nvme0n1p2")
    inventory = _inventory(host)
    assert not inventory.errors
    assert inventory.storage_names["nvme0n1p2"] == ["/boot"]


def test_bluevm_qemuhook_inventory_layers(host):
    # LVM on dm-crypt on md on partitions of two disks, one of them mounted
    # through a link in /dev/mapper with a device number of its own
    _add_disk(host)
    _add_disk(host, "sdb", ("sdb1",), "8:16")
    builder = host.builder
    builder.block("md127", None, slaves=("sda1", "sdb1"), devnum="9:127")
    builder.block("dm-0", None, slaves=("md127",), devnum="253:0")
    builder.block("dm-1", None, slaves=("dm-0",), devnum="253:1")
    builder.symlink("/dev/mapper/vg-data", "/dev/dm-1")
    _mount_dev(host, "0:77", "/srv/my\\040data", "/dev/mapper/vg-data", "btrfs")
    inventory = _inventory(host)
    assert not inventory.errors
    for name in ("dm-1", "dm-0", "md127", "sda1", "sdb1", "sda", "sdb"):
        assert inventory.storage_names[name] == ["/srv/my data"], name
    assert "sda2" not in inventory.storage_names
    assert {"dm-1", "dm-0", "md127", "sda", "sdb"} <= inventory.storage_disks
    assert not {"sda1", "sdb1"} & inventory.storage_disks
    assert {"253:1", "253:0", "9:127", "8:1", "8:17", "8:0", "8:16"} <= inventory.storage_devnums
    assert inventory.storage_pci[SATA] == ["/srv/my data"]
    assert not inventory.storage_usb


@pytest.mark.parametrize(("layers", "complete"), [(8, True), (9, False)])
def test_bluevm_qemuhook_inventory_depth(host, layers, complete):
    _add_disk(host, parts=())
    below = "sda"
    for number in range(layers):
        name = "dm-%d" % number
        host.builder.block(name, None, slaves=(below,), devnum="253:%d" % number)
        below = name
    _mount_dev(host, "253:%d" % (layers - 1), "/deep", "/dev/mapper/deep")
    inventory = _inventory(host)
    assert ("sda" in inventory.storage_disks) is complete
    assert inventory.errors == ([] if complete else ["too many layers below the block device dm-0"])


def test_bluevm_qemuhook_inventory_btrfs(host):
    # mountinfo names one disk of a btrfs file system, sysfs all of them
    _add_disk(host)
    assert SATA not in _inventory(host).storage_pci
    host.builder.btrfs(host.builder.ROOT_UUID, ["nvme0n1p3", "sda2"])
    inventory = _inventory(host)
    assert inventory.storage_names["sda2"] == inventory.storage_names["sda"] == ["btrfs"]
    assert inventory.storage_pci[SATA] == ["btrfs"]


def test_bluevm_qemuhook_inventory_swap(host):
    _add_disk(host)
    host.builder.symlink("/dev/disk/by-label/my swap", "/dev/sda1")
    host.builder.swaps(
        [
            ("/dev/zram0", "partition", 8388604),
            ("/dev/disk/by-label/my\\040swap", "partition", 1000),
            # A file is on a mounted file system
            ("/swap/file", "file", 1000),
            ("/dev/sda2", "file", 1000),
        ]
    )
    inventory = _inventory(host)
    assert not inventory.errors
    assert inventory.storage_names["sda1"] == inventory.storage_names["sda"] == ["swap"]
    assert "sda2" not in inventory.storage_names
    host.builder.swaps([("/dev/sdz1", "partition", 1000)])
    assert _inventory(host).errors == ["cannot find the swap device /dev/sdz1"]


@pytest.mark.parametrize("char", list("\x0b\x0c\r\x1c\x1f\x85\xa0\u2028\u2029"), ids=ascii)
def test_bluevm_qemuhook_inventory_odd_names(host, char):
    # The kernel escapes a space, a tab, a line feed and a backslash in a
    # path. Python takes these for the end of a line or for a space too.
    name = "a%sb" % char
    _add_disk(host)
    _mount_dev(host, "8:1", "/mnt/" + name, "/dev/sda1")
    host.builder.symlink("/dev/disk/by-label/" + name, "/dev/sda2")
    host.builder.swaps(
        [("/dev/disk/by-label/" + name, "partition", 1), ("/srv/a%spartition" % char, "file", 1)]
    )
    host.builder.mounts([("none", "/mnt/" + name, "hugetlbfs", "rw,pagesize=1024M")])
    # HostFS reads in text mode, where a carriage return ends a line as well
    inventory = qemuhook.host_inventory(host.io) if char == "\r" else _inventory(host)
    assert not inventory.errors
    assert inventory.storage_names["sda1"] == ["/mnt/" + name]
    assert inventory.storage_names["sda2"] == ["swap"]
    assert qemuhook.hugetlbfs_mounts(host.io) == [("/mnt/" + name, GIB_PAGE)]


def test_bluevm_qemuhook_inventory_usb_disk(host):
    # A file system on a USB disk: the disk and its controller stay
    host.builder.pci("0000:06:00.0", 0xFFFE, 0x0006, 0x0C0330, driver="xhci_hcd", group=21)
    device = host.builder.usb_device("0000:06:00.0", "4", 0xFFFE, 0x2001, [(8, 6, 0x50, "")])
    host.builder.devpaths["usb disk"] = device + "/1-4:1.0/host6/target6:0:0/6:0:0:0"
    host.builder.block("sdc", "usb disk", ("sdc1",), devnum="8:32")
    assert not _inventory(host).storage_usb
    _mount_dev(host, "8:33", "/run/media/disk", "/dev/sdc1")
    inventory = _inventory(host)
    assert inventory.storage_usb == [
        {
            "vendor": 0xFFFE,
            "product": 0x2001,
            "bus": 1,
            "device": 4,
            "path": device,
            "what": ["/run/media/disk"],
        }
    ]
    assert inventory.storage_pci["0000:06:00.0"] == ["/run/media/disk"]
    # Every mount point is a reason
    host.builder.symlink("/dev/disk/by-label/usb", "/dev/sdc1")
    host.builder.swaps([("/dev/disk/by-label/usb", "partition", 1000)])
    assert host.guard(_usb(0xFFFE, 0x2001)) == [
        ("host-storage", "USB device fffe:2001", "/run/media/disk, swap")
    ]


def test_bluevm_qemuhook_inventory_multipath(host):
    # With NVMe multipath the disk is a virtual device of its subsystem,
    # next to links to the controllers
    subsystem = "/sys/devices/virtual/nvme-subsystem/nvme-subsys1"
    builder = host.builder
    builder.pci(SATA, 0xFFFE, 0x0004, 0x010802, driver="nvme", group=20)
    builder.mkdir(builder.devpaths[SATA] + "/nvme/nvme1")
    for name, number in (("nvme1n1", 5), ("nvme1n1/nvme1n1p1", 6)):
        builder.write("%s/%s/dev" % (subsystem, name), "259:%d\n" % number)
        builder.symlink("/sys/class/block/" + name.split("/")[-1], "%s/%s" % (subsystem, name))
    builder.write(subsystem + "/nvme1n1/nvme1n1p1/partition", "1\n")
    _mount_dev(host, "259:6", "/srv", "/dev/nvme1n1p1")
    assert _inventory(host).errors == ["cannot find the controllers of the disk nvme1n1"]
    builder.symlink(subsystem + "/nvme1", builder.devpaths[SATA] + "/nvme/nvme1")
    inventory = _inventory(host)
    assert not inventory.errors
    assert inventory.storage_pci[SATA] == ["/srv"]
    builder.symlink(subsystem + "/nvme2", "/sys/devices/gone")
    inventory = _inventory(host)
    assert inventory.errors == ["cannot find %s/nvme2: FileNotFoundError" % subsystem]
    assert inventory.storage_pci[SATA] == ["/srv"]


def test_bluevm_qemuhook_inventory_mounts(host):
    # Nothing to say about these, whatever their source is
    host.builder.block("loop3", None, devnum="7:3")
    for devnum, fstype, source in (
        ("0:50", "tmpfs", "tmpfs"),
        ("0:51", "nfs4", "server:/export"),
        ("0:52", "fuse.portal", "/dev/fuse"),
        ("0:53", "overlay", "overlay"),
        ("7:3", "squashfs", "/dev/loop3"),
    ):
        _mount_dev(host, devnum, "/mnt/" + fstype, source, fstype)
    _mount(host, "\n90 60 0:54 / /mnt/after rw - tmpfs an-empty-line rw")
    inventory = _inventory(host)
    assert not inventory.errors
    assert inventory.storage_names["loop3"] == ["/mnt/squashfs"]
    assert sorted(inventory.storage_pci) == [NVME_BRIDGE, NVME]
    # The ESP by its other usual mount point, and by neither
    _add_disk(host)
    _mount_dev(host, "8:1", "/efi", "/dev/sda1", "vfat")
    _mount_dev(host, "8:2", "/boot/efi2", "/dev/sda2", "vfat")
    assert _inventory(host).esp_devnums == {"259:1", "8:1"}


@pytest.mark.parametrize(
    ("line", "error"),
    [
        (
            "90 60 8:99 / /data rw - ext4 /dev/sdz1 rw",
            "cannot find the disk of /data (ext4 /dev/sdz1 8:99)",
        ),
        (
            "90 60 0:99 / /data rw - btrfs /dev/mapper/gone rw",
            "cannot find the disk of /data (btrfs /dev/mapper/gone 0:99)",
        ),
        (
            "90 60 0:99 / /da\\012ta rw - zfs tank/data rw",
            "cannot find the disk of /da\\x0ata (zfs tank/data 0:99)",
        ),
        ("90 60 8:1 / /data rw ext4 /dev/sda1 rw", "unknown line in mountinfo: 90 60 8:1 / "),
        ("90 60 8:1 / /data rw - ext4", "unknown line in mountinfo: 90 60 8:1 / /data"),
        ("90", "unknown line in mountinfo: 90"),
    ],
)
def test_bluevm_qemuhook_inventory_errors(host, line, error):
    _mount(host, line)
    inventory = _inventory(host)
    assert len(inventory.errors) == 1
    assert inventory.errors[0].startswith(error)
    # The rest is known all the same
    assert inventory.storage_pci[NVME] == ROOT_REASONS
    assert inventory.keyboards == [KEYBOARD]


def test_bluevm_qemuhook_inventory_unreadable(host):
    host.builder.remove("/proc/self/mountinfo")
    host.builder.remove("/proc/swaps")
    inventory = _inventory(host)
    assert inventory.errors == ["cannot read /proc/self/mountinfo", "cannot read /proc/swaps"]
    # btrfs still names its disk
    assert inventory.storage_pci[NVME] == ["btrfs"]


def test_bluevm_qemuhook_inventory_vanished(host):
    # What goes away in the middle hides nothing that comes after it
    builder = host.builder
    builder.symlink("/sys/fs/btrfs/%s/devices/aaa" % builder.ROOT_UUID, "/sys/devices/gone")
    builder.usb_device(USB, "1", 0xFFFE, 0x1003, [(3, 1, 1, KEYBOARD_KEYS)])
    builder.symlink("/sys/bus/usb/devices/1-1", "/sys/devices/gone")
    inventory = _inventory(host)
    assert inventory.errors == [
        "cannot find /sys/class/block/aaa: FileNotFoundError",
        "cannot find /sys/bus/usb/devices/1-1: FileNotFoundError",
    ]
    assert inventory.storage_names["nvme0n1p3"] == ["/", "/home", "btrfs"]
    assert {device["product"] for device in inventory.keyboards} == {0x1001, 0x1003}


def test_bluevm_qemuhook_inventory_reader_fails(host, monkeypatch):
    # Never an exception: "check" and the guard get what could be read
    real = host.io.listdir

    def listdir(hostpath):
        if hostpath in ("/sys/fs/btrfs", "/sys/class/input"):
            raise ValueError("leaves\nthe root")
        return real(hostpath)

    monkeypatch.setattr(host.io, "listdir", listdir)
    inventory = qemuhook.host_inventory(host.io)
    assert inventory.errors == ["ValueError: leaves\\x0athe root"] * 2
    assert inventory.storage_pci[NVME] == ROOT_REASONS[:-1]


#############
# The guard #
#############


def test_bluevm_qemuhook_guard_passes(host):
    # The GPU on vfio-pci, disk images, and what is only logged
    devices = (
        _pci(RTX)
        + _pci(RTX_AUDIO)
        + _pci(NIC)
        + _file_disk("/var/lib/libvirt/images/win11.qcow2")
        + _disk("volume", "<source pool='default' volume='win.img'/>", "vdb")
        + _disk("network", "<source protocol='nbd' name='x'><host name='h'/></source>", "vdc")
        + _usb(0xFFFE, 0x1002)
        + _share("/srv/share")
        + "<input type='evdev'><source dev='/dev/input/event3'/></input>"
        + DEVICES["tpm-passthrough"][0]
    )
    assert host.guard(devices) == []
    assert host.run("prepare", _domain(devices, backing="")) == 0
    unchecked = [text for _level, text in host.log.lines if "not checked" in text]
    assert unchecked == [
        "prepare win11: not checked: volume win.img of pool default (disk volume)",
        "prepare win11: not checked: nbd:x (disk network)",
        "prepare win11: not checked: input device /dev/input/event3 (input)",
        "prepare win11: not checked: TPM device /dev/tpm1 (tpm)",
    ]
    assert host.guard("") == []


def test_bluevm_qemuhook_guard_boot_vga(host):
    assert host.guard(_pci(IGPU)) == [("boot-vga", IGPU, None)]
    # Also when nothing drives it, and as another kind of device
    host.builder.remove(host.builder.devpaths[IGPU] + "/driver")
    host.builder.remove(host.builder.devpaths[IGPU] + "/drm")
    assert host.guard(_interface(IGPU)) == [("boot-vga", IGPU, None)]


def test_bluevm_qemuhook_guard_boot_vga_nvidia(host, capsys):
    # The firmware can make the card of the VM the boot display, for example
    # after a CMOS reset. Its settings are the way out then: the other card is
    # refused as well.
    def boot_display(bdf):
        for card in (RTX, IGPU):
            path = host.builder.devpaths[card] + "/boot_vga"
            host.builder.write(path, "1\n" if card == bdf else "0\n")

    boot_display(RTX)
    assert host.run("prepare", _domain(_pci(RTX) + _pci(RTX_AUDIO))) == 1
    assert capsys.readouterr().err == (
        "blueVM hook: PCI device %s is the boot display of the host and must stay with the host. "
        "Make the integrated graphics the primary display in the firmware settings, and give the "
        "VM only an NVIDIA card.\n" % RTX
    )
    assert host.guard(_pci(IGPU)) == [("gpu-in-use-other-maker", IGPU, "amdgpu")]
    boot_display(IGPU)
    assert host.guard(_pci(RTX) + _pci(RTX_AUDIO)) == []


@pytest.mark.parametrize("driver", sorted(qemuhook.GPU_DRIVERS))
def test_bluevm_qemuhook_guard_gpu_driver(host, driver):
    host.builder.bind(RTX, driver)
    assert host.guard(_pci(RTX) + _pci(RTX_AUDIO)) == [("gpu-in-use-by-host", RTX, driver)]


def test_bluevm_qemuhook_guard_gpu_nodes(host, capsys):
    # Something shows a picture on it, whatever that is called
    path = host.builder.devpaths[RTX]
    for node in ("renderD129", "card1"):
        host.builder.mkdir("%s/drm/%s" % (path, node))
    host.builder.bind(RTX, "nouveau")
    capsys.readouterr()
    assert host.run("prepare", _domain(_pci(RTX))) == 1
    err = capsys.readouterr().err
    assert "%s is driven by the host driver nouveau (card1, renderD129)." % RTX in err
    assert "such as 'sudo bluevm-host setup-vfio' or a restart" in err
    for driver in ("other", None):
        if driver:
            host.builder.bind(RTX, driver)
        else:
            host.builder.remove(path + "/driver")
        assert host.guard(_pci(RTX)) == [("gpu-in-use-by-host", RTX, driver or "unknown")]
    host.builder.remove(path + "/drm")
    assert host.guard(_pci(RTX)) == []


@pytest.mark.parametrize(
    ("vendor", "driver"), [(0x1002, "amdgpu"), (0x8086, "xe"), (None, "nouveau")]
)
def test_bluevm_qemuhook_guard_gpu_other_maker(host, capsys, vendor, driver):
    # setup-vfio binds only cards of NVIDIA, so nobody is sent there with
    # another one, nor with a card of an unknown maker
    bdf = "0000:0c:00.0"
    path = host.builder.pci(bdf, vendor or 0, 0x0010, 0x030000, driver=driver, drm=("card2",))
    if vendor is None:
        host.builder.remove(path + "/vendor")
    assert host.guard(_pci(bdf)) == [("gpu-in-use-other-maker", bdf, driver)]
    assert capsys.readouterr().err == (
        "blueVM hook: The graphics card is in use by the host: PCI device %s is driven by the host "
        "driver %s (card2). Take it out of the VM: blueVM can prepare only NVIDIA cards, and the "
        "VM starts only with a card on vfio-pci.\n" % (bdf, driver)
    )
    # Somebody else can bind it
    host.builder.remove(path + "/drm")
    host.builder.bind(bdf, "vfio-pci")
    assert host.guard(_pci(bdf)) == []


def test_bluevm_qemuhook_guard_nvme(host):
    what = "/, /home, /boot, /boot/efi, btrfs"
    expected = [("host-storage", "PCI device " + NVME, what)]
    for devices in (_pci(NVME), _pci(NVME, " managed='yes'"), _nvme(NVME), _interface(NVME)):
        assert host.guard(devices) == expected
    # Another NVMe disk is the VM's to have
    host.builder.pci("0000:06:00.0", 0xFFFE, 0x0001, 0x010802, driver="nvme", group=21)
    host.builder.block("nvme1n1", "0000:06:00.0", ("nvme1n1p1",), devnum="259:8")
    assert host.guard(_pci("0000:06:00.0") + _nvme("0000:06:00.0")) == []


def test_bluevm_qemuhook_guard_reasons_text(host):
    # Not every mount point in one line
    for number in range(3):
        _mount_dev(host, "259:4", "/mnt/%d" % number, "/dev/nvme0n1p4")
    what = "/, /home, /boot, /boot/efi, /mnt/0 and 3 more"
    assert host.guard(_pci(NVME)) == [("host-storage", "PCI device " + NVME, what)]


# Paths of the NVMe disk that the host runs from, and the reason for each
DISK_PATHS = {
    "/dev/nvme0n1p3": "/, /home, btrfs",
    "/dev/nvme0n1p2": "/boot",
    "/dev/nvme0n1p1": "the EFI system partition",
    "/dev/nvme0n1": "/, /home, /boot, /boot/efi, btrfs",
    # A Windows partition is no exception: it is one disk (O-19)
    "/dev/nvme0n1p4": "a partition of nvme0n1, which holds /, /home, /boot, /boot/efi, btrfs",
    "/dev/zram0": "swap",
}


@pytest.mark.parametrize("path", DISK_PATHS)
def test_bluevm_qemuhook_guard_block(host, path):
    expected = [("host-storage", path, DISK_PATHS[path])]
    storage = "<hostdev mode='capabilities' type='storage'><source><block>%s</block></source>"
    for devices in (
        _block_disk(path),
        _file_disk(path),
        storage % path + "</hostdev>",
        "<filesystem type='block'><source dev='%s'/><target dir='x'/></filesystem>" % path,
    ):
        assert host.guard(devices) == expected
    # By another name, from /dev or from anywhere
    host.builder.symlink("/dev/disk/by-id/some-disk", path)
    assert host.guard(_block_disk("/dev/disk/by-id/some-disk")) == [
        ("host-storage", "/dev/disk/by-id/some-disk", DISK_PATHS[path])
    ]
    host.builder.symlink("/srv/win11.img", "/dev/disk/by-id/some-disk")
    assert host.guard(_file_disk("/srv/win11.img")) == [
        ("host-storage", "/srv/win11.img", DISK_PATHS[path])
    ]


def test_bluevm_qemuhook_guard_other_disk(host):
    _add_disk(host)
    devices = _block_disk("/dev/sda") + _block_disk("/dev/sda1", "vdb")
    assert host.guard(devices + _pci(SATA)) == []
    # The host mounts one partition of it: now all of it is the host's
    _mount_dev(host, "8:1", "/data", "/dev/sda1")
    assert host.guard(devices + _pci(SATA) + _block_disk("/dev/sda2", "vdc")) == [
        ("host-storage", "PCI device " + SATA, "/data"),
        ("host-storage", "/dev/sda", "/data"),
        ("host-storage", "/dev/sda1", "/data"),
        ("host-storage", "/dev/sda2", "a partition of sda, which holds /data"),
    ]


def test_bluevm_qemuhook_guard_name_with_slash(host):
    # /dev/cciss/c0d0 is "cciss!c0d0" in sysfs
    _add_disk(host, "cciss!c0d0", (), "104:0")
    host.builder.write("/dev/cciss/c0d0", "", mode=0o660)
    device = _block_disk("/dev/cciss/c0d0")
    assert host.guard(device) == []
    _mount_dev(host, "0:50", "/data", "/dev/cciss/c0d0", "btrfs")
    assert host.guard(device) == [("host-storage", "/dev/cciss/c0d0", "/data")]


def test_bluevm_qemuhook_guard_layers(host):
    # Below and above dm-crypt and md, and a member of the btrfs root
    _add_disk(host)
    _add_disk(host, "sdb", ("sdb1", "sdb2"), "8:16")
    _add_disk(host, "sdc", ("sdc1",), "8:32")
    _add_disk(host, "sdd", ("sdd1",), "8:48")
    builder = host.builder
    builder.block("dm-0", None, slaves=("sda1",), devnum="253:0")
    builder.symlink("/dev/mapper/luks-home", "/dev/dm-0")
    builder.block("md0", None, slaves=("sdb1",), devnum="9:0")
    builder.btrfs(builder.ROOT_UUID, ["nvme0n1p3", "sdc1"])
    _mount_dev(host, "253:0", "/crypt", "/dev/mapper/luks-home")
    _mount_dev(host, "9:0", "/raid", "/dev/md0")
    for path, what in (
        ("/dev/mapper/luks-home", "/crypt"),
        ("/dev/dm-0", "/crypt"),
        ("/dev/sda1", "/crypt"),
        ("/dev/sda", "/crypt"),
        ("/dev/md0", "/raid"),
        ("/dev/sdb1", "/raid"),
        ("/dev/sdb2", "a partition of sdb, which holds /raid"),
        ("/dev/sdc1", "btrfs"),
        ("/dev/sdc", "btrfs"),
    ):
        assert host.guard(_block_disk(path)) == [("host-storage", path, what)], path
    assert host.guard(_block_disk("/dev/sdd1")) == []


def test_bluevm_qemuhook_guard_devnum(host):
    # Another node of the same partition, for example in a container's /dev
    devpath = "/sys/devices/virtual/block/copy"
    host.builder.write(devpath + "/dev", "259:3\n")
    host.builder.symlink("/sys/class/block/copy", devpath)
    host.builder.write("/dev/copy", "")
    assert host.guard(_block_disk("/dev/copy")) == [("host-storage", "/dev/copy", "device 259:3")]
    host.builder.write(devpath + "/dev", "259:1\n")
    assert host.guard(_block_disk("/dev/copy")) == [
        ("host-storage", "/dev/copy", "the EFI system partition")
    ]


def _add_scsi(host, address, names=(), block=True):
    device = "/sys/bus/scsi/devices/" + address
    host.builder.mkdir(device + ("/block" if block else ""))
    for name in names:
        host.builder.mkdir("%s/block/%s" % (device, name))


def test_bluevm_qemuhook_guard_scsi(host):
    _add_disk(host)
    _add_scsi(host, "2:0:1:3", ["sda"])
    _add_scsi(host, "0:0:0:0", ["nvme0n1"])
    _add_scsi(host, "3:0:0:0", block=False)
    assert host.guard(_scsi("scsi_host2", 3, 0, 1)) == []
    assert host.guard(_scsi("scsi_host0", 0)) == [
        ("host-storage", "SCSI device scsi_host0:0:0:0", "/, /home, /boot, /boot/efi, btrfs")
    ]
    _mount_dev(host, "8:1", "/data", "/dev/sda1")
    assert host.guard(_scsi("scsi_host2", 3, 0, 1)) == [
        ("host-storage", "SCSI device scsi_host2:0:1:3", "/data")
    ]
    # A tape drive or scanner holds nothing, also when a disk is unknown
    assert host.guard(_scsi("scsi_host3", 0)) == []
    _mount_dev(host, "8:99", "/other", "/dev/sdz1")
    assert host.guard(_scsi("scsi_host3", 0)) == []
    # No such device, a disk without a name, and an adapter by another name
    _add_scsi(host, "4:0:0:0")
    _add_scsi(host, "5:0:0:0", ["sda", "sdb"])
    for adapter, unit in (
        ("scsi_host2", 4),
        ("scsi_host4", 0),
        ("scsi_host5", 0),
        ("fc_host2", 3),
        ("scsi_host", 0),
    ):
        errors = host.guard(_scsi(adapter, unit))
        assert [error[:2] for error in errors] == [
            ("guard-unverified", "SCSI device %s:0:0:%d" % (adapter, unit))
        ]


@pytest.mark.parametrize(
    ("path", "refused"),
    [
        ("/", True),
        ("//", True),
        ("/boot", True),
        ("/boot/", True),
        ("/srv/../boot", True),
        ("/boot/efi", True),
        ("/boot/loader/entries", True),
        ("/efi", True),
        ("/efi/EFI", True),
        ("/bootleg", False),
        ("/srv/boot", False),
        ("/home/user", False),
    ],
)
def test_bluevm_qemuhook_guard_share(host, path, refused):
    # With an advice of its own: a disk image is no way out for a share
    assert host.guard(_share(path)) == ([("host-boot-share", path, None)] if refused else [])
    # Reading it does no harm to the boot
    assert host.guard(_share(path, readonly=True)) == []


def test_bluevm_qemuhook_guard_usb(host):
    keyboard = [("host-input", "USB device fffe:1001", "keyboard on USB device fffe:1001")]
    assert host.guard(_usb(0xFFFE, 0x1001)) == keyboard
    assert host.guard(_usb(0xFFFE, 0x1001, (1, 9))) == keyboard
    by_address = [("host-input", "USB device 2 on bus 1", "keyboard on USB device fffe:1001")]
    assert host.guard(_usb(address=(1, 2))) == by_address
    assert host.guard(_usb(0xFFFE, 0x9999, (1, 2)))[0][0] == "host-input"
    # The mouse, and what is not plugged in
    for devices in (
        _usb(0xFFFE, 0x1002),
        _usb(address=(1, 3)),
        _usb(0xFFFE, 0x1002, (1, 3)),
        _usb(0x1001, 0xFFFE),
        _usb(address=(2, 2)),
        _usb(address=(2, 1)),
    ):
        assert host.guard(devices) == []


def test_bluevm_qemuhook_guard_usb_unreadable(host):
    # A keyboard whose numbers cannot be read matches no hostdev by them
    host.builder.write(USB_PATH + "/1-2/busnum", "\n")
    host.builder.write(USB_PATH + "/1-2/devnum", "\n")
    assert host.guard(_usb(address=(1, 2))) == []
    assert host.guard(_usb(0xFFFE, 0x1001))[0][0] == "host-input"
    host.builder.write(USB_PATH + "/1-2/idVendor", "\n")
    host.builder.write(USB_PATH + "/1-2/idProduct", "\n")
    assert host.guard(_usb(address=(1, 2)) + _usb(0xFFFE, 0x1001)) == []
    assert host.guard(_pci(USB))[0][0] == "host-input"


def test_bluevm_qemuhook_guard_usb_controller(host):
    what = "keyboard on USB device fffe:1001"
    for devices in (_pci(USB), _pci(USB, " managed='yes'")):
        assert host.guard(devices) == [("host-input", "PCI device " + USB, what)]
    # A controller with nothing but a mouse and a disk
    host.builder.pci("0000:06:00.0", 0xFFFE, 0x0006, 0x0C0330, driver="xhci_hcd", group=21)
    host.builder.usb_device("0000:06:00.0", "4", 0xFFFE, 0x1004, [(3, 1, 2, "ff0000 0 0 0 0")])
    host.builder.usb_device("0000:06:00.0", "5", 0xFFFE, 0x1005, [(8, 6, 0x50, "")])
    assert host.guard(_pci("0000:06:00.0")) == []


def _bluetooth(host):
    """A USB Bluetooth adapter on a controller of its own; its USB interface"""
    host.builder.pci("0000:06:00.0", 0xFFFE, 0x0006, 0x0C0330, driver="xhci_hcd", group=21)
    interfaces = [(0xE0, 1, 1, ""), (0xE0, 1, 1, "")]
    device = host.builder.usb_device("0000:06:00.0", "5", 0xFFFE, 0x3001, interfaces)
    host.builder.bluetooth_adapter("hci0", device + "/1-5:1.0")
    return device + "/1-5:1.0"


def test_bluevm_qemuhook_guard_bluetooth_classic(host):
    # hidp makes the input device below the adapter that carries it (S-NF-02)
    interface = _bluetooth(host)
    adapter, controller = _usb(0xFFFE, 0x3001), _pci("0000:06:00.0")
    assert host.guard(adapter + controller) == []
    below = interface + "/bluetooth/hci0/hci0:256/0005:05AC:0255.0005"
    host.builder.input_device(below, KEYBOARD_KEYS, bustype=0x0005)
    what = "Bluetooth keyboard on USB device fffe:3001"
    assert host.guard(controller + adapter) == [
        ("host-input", "PCI device 0000:06:00.0", what),
        ("host-input", "USB device fffe:3001", what),
    ]
    assert [device["what"] for device in _inventory(host).keyboards] == [KEYBOARD["what"], [what]]


def test_bluevm_qemuhook_guard_bluetooth_uhid(host):
    # BlueZ makes the input device of a BLE keyboard through uhid, below no
    # adapter: each adapter may be the one that carries it
    adapter = _bluetooth(host) + "/bluetooth/hci0"
    pci = host.builder.pci("0000:07:00.0", 0xFFFE, 0x0007, 0x0D1100, driver="btintel", group=22)
    host.builder.bluetooth_adapter("hci1", pci)
    # A connection is listed there too, and hci9 is an adapter without hardware
    host.builder.symlink(adapter + "/hci0:64/device", adapter)
    host.builder.symlink("/sys/class/bluetooth/hci0:64", adapter + "/hci0:64")
    host.builder.mkdir("/sys/class/bluetooth/hci9")
    devices = _usb(0xFFFE, 0x3001) + _pci("0000:06:00.0") + _pci("0000:07:00.0")
    assert host.guard(devices) == []
    uhid = "/sys/devices/virtual/misc/uhid/0005:046D:B342.0009"
    host.builder.input_device(uhid, "ffff0000 0 0 0 0", bustype=0x0005)
    assert host.guard(devices) == []
    host.builder.input_device(uhid, KEYBOARD_KEYS, bustype=0x0005)
    on_usb = "Bluetooth keyboard on USB device fffe:3001"
    assert host.guard(devices) == [
        ("host-input", "PCI device 0000:06:00.0", on_usb),
        ("host-input", "PCI device 0000:07:00.0", "Bluetooth keyboard"),
        ("host-input", "USB device fffe:3001", on_usb),
    ]
    assert not _inventory(host).errors


@pytest.mark.parametrize(
    ("parent", "bustype"),
    [
        # uinput, as made by a remote desktop; a uhid keyboard on USB
        ("/sys/devices/virtual", 0x0003),
        ("/sys/devices/virtual", 0x0006),
        ("/sys/devices/virtual/misc/uhid/0003:046D:B342.0009", 0x0003),
        # The keyboard of a laptop
        ("/sys/devices/platform/i8042/serio0", 0x0011),
    ],
)
def test_bluevm_qemuhook_guard_other_keyboards(host, parent, bustype):
    # No device of a VM can take these away
    _bluetooth(host)
    before = vars(_inventory(host))
    host.builder.input_device(parent, KEYBOARD_KEYS, bustype=bustype)
    assert vars(_inventory(host)) == before
    assert host.guard(_usb(0xFFFE, 0x3001) + _pci("0000:06:00.0")) == []


@pytest.mark.parametrize("path", ["/dev/gone", "/dev/null", "/dev/loop", "/dev/../dev/x"])
def test_bluevm_qemuhook_guard_unresolved(host, path):
    host.builder.write("/dev/null", "")
    host.builder.symlink("/dev/loop", "/dev/loop")
    reason = "it is no block device that this host knows"
    assert host.guard(_block_disk(path)) == [("guard-unverified", path, reason)]


def test_bluevm_qemuhook_guard_not_in_dev(host):
    # A file that has the name of a free disk is not that disk
    _add_disk(host)
    host.builder.write("/tmp/sda1", "")
    host.builder.symlink("/dev/disk/by-id/file", "/tmp/sda1")
    assert host.guard(_block_disk("/dev/sda1")) == []
    reason = "it is no block device that this host knows"
    for path in ("/tmp/sda1", "/dev/disk/by-id/file"):
        assert host.guard(_block_disk(path)) == [("guard-unverified", path, reason)]


def test_bluevm_qemuhook_guard_images(host):
    # Files outside /dev always pass, also those that are not there: that
    # is for QEMU to say
    host.builder.write("/srv/real.img", "")
    host.builder.symlink("/srv/link.img", "/srv/real.img")
    host.builder.symlink("/srv/dangling.img", "/srv/gone.img")
    _mount_dev(host, "8:99", "/other", "/dev/sdz1")
    for path in ("/srv/real.img", "/srv/link.img", "/srv/dangling.img", "/srv/none.img"):
        assert host.guard(_file_disk(path)) == []


def test_bluevm_qemuhook_guard_inventory_errors(host):
    # When a disk of the host is unknown, it could be any disk
    _add_disk(host)
    _mount_dev(host, "8:99", "/other", "/dev/sdz1")
    reason = "the disks of the host are not all known (cannot find the disk of /other"
    for devices, source in (
        (_pci(SATA), "PCI device " + SATA),
        (_nvme(SATA), "PCI device " + SATA),
        (_block_disk("/dev/sda1"), "/dev/sda1"),
        # A function that this host does not have
        (_pci("0000:77:00.0"), "PCI device 0000:77:00.0"),
    ):
        errors = host.guard(devices)
        assert [error[:2] for error in errors] == [("guard-unverified", source)]
        assert errors[0][2].startswith(reason)
    # What is known gets its reason, and no storage is no question
    assert host.guard(_pci(NVME))[0][0] == "host-storage"
    assert host.guard(_block_disk("/dev/nvme0n1p4"))[0][0] == "host-storage"
    assert host.guard(_pci(RTX) + _pci(NIC) + _file_disk("/srv/a.img")) == []


@pytest.mark.parametrize("name", ["dir", "vhostuser", "vhostvdpa", "misc", "mdev"])
def test_bluevm_qemuhook_guard_unknown_kinds(host, name):
    # S-NF-01: a kind that nobody checked is refused
    devices, expected = DEVICES[name]
    source = expected["unverified"][0][0]
    reason = "blueVM does not know this kind of device"
    assert host.guard(devices) == [("guard-unverified", source, reason)]
    nvme = "<disk type='nvme' device='disk'><source type='pci' namespace='1'/></disk>"
    assert host.guard(nvme) == [("guard-unverified", "an NVMe disk without a PCI address", reason)]


def test_bluevm_qemuhook_guard_all_reasons(host):
    # Every reason is logged, the pages stay untouched
    devices = _pci(IGPU) + _pci(NVME) + _pci(USB) + _block_disk("/dev/gone") + _usb(0xFFFE, 0x1001)
    codes = [error[0] for error in host.guard(devices)]
    assert codes == ["boot-vga", "host-storage", "host-input", "guard-unverified", "host-input"]
    assert host.run("prepare", _domain(devices)) == 1
    assert len(host.errors()) == 5
    assert not host.writes()


##################################
# The reference PC (ASRock B550) #
##################################


def _b550(builder):
    """
    The PCI tree, drivers and IOMMU groups of the reference PC, from the
    file that describes it to the test driver. Its disks and USB devices
    are made up: Fedora on one NVMe disk, Windows on the other, and the
    keyboard on a USB controller of the CPU.
    """
    nodes = ET.parse(os.path.join(TESTDRIVERDIR, "bluevm-b550.xml")).getroot()
    nodes_of = {"amdgpu": ("card1", "renderD128"), "nouveau": ("card0", "renderD129")}
    for device in nodes.findall("device"):
        pci = device.find("capability[@type='pci']")
        if pci is None:
            continue
        path, driver = device.findtext("path"), device.findtext("driver/name")
        parent, bdf = path.split("/")[-2:]
        group = pci.find("iommuGroup")
        builder.pci(
            bdf,
            int(pci.find("vendor").get("id"), 16),
            int(pci.find("product").get("id"), 16),
            int(pci.findtext("class"), 16),
            driver=driver,
            boot_vga=driver == "amdgpu" if driver in nodes_of else None,
            group=None if group is None else int(group.get("number")),
            drm=nodes_of.get(driver, ()),
            parent=parent if parent in builder.devpaths else None,
        )
        assert builder.devpaths[bdf] == path
    builder.mkdir("/run")
    builder.meminfo(32 * GIB, 28 * GIB)
    builder.hugepage_pool(SIZE)
    builder.block("nvme0n1", "0000:04:00.0", ("nvme0n1p1", "nvme0n1p2"), devnum="259:0")
    builder.block("nvme1n1", "0000:06:00.0", ("nvme1n1p1", "nvme1n1p2"), devnum="259:8")
    builder.mountinfo(
        [
            (60, 1, "0:30", "/root", "/", "btrfs", "/dev/nvme0n1p2", "rw"),
            (61, 60, "259:1", "/", "/boot/efi", "vfat", "/dev/nvme0n1p1", "rw"),
        ]
    )
    builder.swaps([])
    builder.usb_device("0000:07:00.3", "1", 0xFFFE, 0x1001, [(3, 1, 1, KEYBOARD_KEYS)])
    builder.usb_device("0000:02:00.0", "2", 0xFFFE, 0x1002, [(3, 1, 2, "")])


def test_bluevm_qemuhook_b550(tmp_path):
    host = Host(tmp_path, _b550)
    groups = {bdf: number for bdf, number in _groups(host).items() if number is not None}
    # What makes this machine special: almost everything shares two groups
    shared = ("0000:04:00.0", "0000:06:00.0", "0000:02:00.0", "0000:02:00.1", "0000:05:00.0")
    assert {groups[bdf] for bdf in shared} == {1}
    assert {groups[bdf] for bdf in ("0000:07:00.0", "0000:07:00.3", "0000:07:00.4")} == {2}

    inventory = _inventory(host)
    assert not inventory.errors
    disk = ["/", "/boot/efi"]
    # The disk hangs three bridges deep on the chipset
    assert inventory.storage_pci == dict.fromkeys(
        ["0000:00:02.1", "0000:02:00.2", "0000:03:04.0", "0000:04:00.0"], disk
    )
    assert sorted(inventory.input_pci) == ["0000:00:08.1", "0000:07:00.3"]

    def refused():
        codes = {bdf: [error[0] for error in host.guard(_pci(bdf))] for bdf in _groups(host)}
        return {bdf: found for bdf, found in codes.items() if found}

    expected = {
        "0000:01:00.0": ["gpu-in-use-by-host"],
        "0000:07:00.0": ["boot-vga"],
        "0000:07:00.3": ["host-input"],
        "0000:00:08.1": ["host-input"],
        "0000:00:02.1": ["host-storage"],
        "0000:02:00.2": ["host-storage"],
        "0000:03:04.0": ["host-storage"],
        "0000:04:00.0": ["host-storage"],
    }
    # The guard looks at devices, not at IOMMU groups: VFIO itself refuses a
    # start with the network card or the disk of Windows, which share a
    # group with the disk of Fedora
    assert refused() == expected
    # Early binding sets the GPU free
    host.builder.bind("0000:01:00.0", "vfio-pci")
    host.builder.remove(host.builder.devpaths["0000:01:00.0"] + "/drm")
    del expected["0000:01:00.0"]
    assert refused() == expected
    assert host.guard(_nvme("0000:06:00.0") + _block_disk("/dev/nvme1n1p2")) == []
    # Fedora mounts the partition of Windows: its disk is in use too
    _mount_dev(host, "259:10", "/mnt/windows", "/dev/nvme1n1p2", "ntfs3")
    expected.update({"0000:06:00.0": ["host-storage"], "0000:00:02.2": ["host-storage"]})
    assert refused() == expected
    # And with a disk that nobody knows, no disk controller is safe to take
    _mount_dev(host, "8:1", "/data", "/dev/sda1")
    expected["0000:02:00.1"] = ["guard-unverified"]
    assert refused() == expected
    assert host.run("prepare") == 0


def _groups(host):
    """{PCI address: number of its IOMMU group, or None}"""
    found = {}
    for bdf in host.io.listdir("/sys/bus/pci/devices"):
        try:
            path = host.io.resolve("/sys/bus/pci/devices/%s/iommu_group" % bdf)
            found[bdf] = int(os.path.basename(path))
        except OSError:
            found[bdf] = None
    return found


##########
# PoolIO #
##########

POOL = "/sys/kernel/mm/hugepages/hugepages-2048kB/"
COMPACT = "/proc/sys/vm/compact_memory"


def _pool_io(host):
    """The real PoolIO, without the kernel of SimKernel"""
    return qemuhook.PoolIO(host.env.root, trusted_uid=os.getuid())


def test_bluevm_qemuhook_poolio_reads(host):
    pool_io = _pool_io(host)
    host.set_pool(12, free=10, resv=3, surplus=2)
    host.builder.hugepage_pool(GIB_PAGE)
    host.builder.mkdir("/sys/kernel/mm/hugepages/hugepages-xkB")
    assert pool_io.page_sizes() == [SIZE, GIB_PAGE]
    assert pool_io.default_page_kib() == SIZE
    assert pool_io.meminfo()["MemTotal"] == 32 * GIB
    pool = pool_io.read_pool(SIZE)
    assert (pool.nr, pool.free, pool.resv, pool.surplus) == (12, 10, 3, 2)
    with pytest.raises(OSError):
        pool_io.read_pool(64)
    assert pool_io.hugetlbfs_mounted(SIZE)
    # The reader protocol
    paths = ("/etc", "/etc/os-release", "/etc/none", "/etc/os-release/x")
    assert [pool_io.exists(path) for path in paths] == [True, True, False, False]
    assert pool_io.read_text(POOL + "nr_hugepages") == "12"
    assert pool_io.read_text("/none") is None
    assert pool_io.read_text("/none", "x") == "x"
    assert pool_io.read_text("/etc", "x") == "x"
    host.builder.write("/etc/odd", b" \xff a\n\n")
    assert pool_io.read_text("/etc/odd") == "\ufffd a"
    host.builder.write("/etc/long", "y" * 200000)
    assert pool_io.read_text("/etc/long") == "y" * 200000
    host.builder.mkdir("/etc/empty")
    assert pool_io.listdir("/etc/empty") == pool_io.listdir("/none") == []
    assert pool_io.listdir("/etc/odd") == []
    assert pool_io.listdir("/sys/kernel/mm/hugepages")[0] == "hugepages-1048576kB"
    assert pool_io.resolve("/usr/sbin/rpm") == "/usr/bin/rpm"
    assert pool_io.resolve("/") == "/"


def test_bluevm_qemuhook_poolio_pci(host):
    pool_io = _pool_io(host)
    empty = {
        "exists": False,
        "driver": None,
        "boot_vga": None,
        "has_drm": False,
        "drm_nodes": [],
        "pci_class": None,
        "vendor": None,
    }
    assert pool_io.pci_function("0000:77:00.0") == empty
    assert pool_io.pci_function(IGPU) == {
        "exists": True,
        "driver": "amdgpu",
        "boot_vga": 1,
        "has_drm": True,
        "drm_nodes": ["card0", "renderD128"],
        "pci_class": 0x030000,
        "vendor": 0x1002,
    }
    assert pool_io.pci_function(RTX) == dict(
        empty, exists=True, driver="vfio-pci", boot_vga=0, pci_class=0x030000, vendor=0x10DE
    )
    assert pool_io.pci_function(NVME) == dict(
        empty, exists=True, driver="nvme", pci_class=0x010802, vendor=0xFFFE
    )
    # Only the name of the driver counts, also where the link leads nowhere
    host.builder.symlink(host.builder.devpaths[NIC] + "/driver", "/sys/gone/r8169")
    for name in ("class", "vendor"):
        host.builder.write("%s/%s" % (host.builder.devpaths[NIC], name), "?")
    assert pool_io.pci_function(NIC) == dict(empty, exists=True, driver="r8169")


def _record_fds(patch):
    """With the monkeypatch ``patch``, a list of what os.open() opened and nobody closed yet"""
    fds = []
    real_open, real_close = os.open, os.close

    def record_open(*args, **kwargs):
        fds.append(real_open(*args, **kwargs))
        return fds[-1]

    def record_close(fd):
        fds.remove(fd)
        real_close(fd)

    patch.setattr(os, "open", record_open)
    patch.setattr(os, "close", record_close)
    return fds


def _content(host, hostpath):
    with open(host.local(hostpath), "rb") as f:
        return f.read()


def test_bluevm_qemuhook_poolio_set(host):
    pool_io = _pool_io(host)
    before = fakes.tree_snapshot(host.env.root)
    pool_io.set_persistent(SIZE, 12288)
    assert _content(host, POOL + "nr_hugepages") == b"12288\n"
    after = fakes.tree_snapshot(host.env.root)
    changed = [name for name, value in after.items() if value != before.get(name)]
    assert changed == [POOL + "nr_hugepages"]
    # Another size has its own file, and none is made for one that is missing
    with pytest.raises(FileNotFoundError):
        pool_io.set_persistent(GIB_PAGE, 1)
    assert fakes.tree_snapshot(host.env.root) == after
    host.builder.hugepage_pool(GIB_PAGE)
    pool_io.set_persistent(GIB_PAGE, 24)
    assert _content(host, "/sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages") == b"24\n"
    # A file of another user is no file of the kernel
    pool_io = qemuhook.PoolIO(host.env.root, trusted_uid=os.getuid() + 1)
    with pytest.raises(PermissionError, match="not a file of the kernel"):
        pool_io.set_persistent(SIZE, 5)
    assert _content(host, POOL + "nr_hugepages") == b"12288\n"


def test_bluevm_qemuhook_poolio_set_error(host, monkeypatch):
    # The error of the write itself is raised, not lost in a buffer
    class Failing(io.RawIOBase):
        def writable(self):
            return True

        def write(self, _data):
            raise OSError(errno.EINVAL, "Invalid argument")

    opened = []

    def failing_open(_fd, mode, **kwargs):
        opened.append((mode, kwargs))
        return Failing() if kwargs["buffering"] == 0 else io.BufferedWriter(Failing())

    pool_io = _pool_io(host)
    monkeypatch.setattr(qemuhook, "open", failing_open, raising=False)
    fds = _record_fds(monkeypatch)
    with pytest.raises(OSError, match="Invalid argument"):
        pool_io.set_persistent(SIZE, 5)
    assert opened == [("wb", {"buffering": 0, "closefd": False})]
    assert not fds


def test_bluevm_qemuhook_closes_files(host, monkeypatch):
    # bluevm-host runs the same code more than once in one process
    fds = _record_fds(monkeypatch)
    host.builder.write(_ledger_path(OTHER), "{", mode=0o600)
    host.guard(_pci(IGPU) + _block_disk("/dev/sda"))
    for operation in ("prepare", "started", "release"):
        assert host.run(operation) == 0
    held = _OtherHolder(host)
    with pytest.raises(HookError):
        host.alloc(1)
    assert len(fds) == 1
    held.close()
    assert not fds


def test_bluevm_qemuhook_poolio_compact(host):
    pool_io = _pool_io(host)
    nodes = ["/sys/devices/system/node/node%d/compact" % number for number in (0, 1)]
    before = fakes.tree_snapshot(host.env.root)
    # Neither file: the caller goes on without a compaction
    assert not pool_io.compact()
    assert fakes.tree_snapshot(host.env.root) == before
    for path in nodes:
        host.builder.write(path, "")
    host.builder.write("/sys/devices/system/node/possible", "0-1\n")
    host.builder.write("/sys/devices/system/node/node0x/compact", "")
    assert pool_io.compact()
    assert [_content(host, path) for path in nodes] == [b"1\n", b"1\n"]
    assert _content(host, "/sys/devices/system/node/node0x/compact") == b""
    # The file for all nodes at once is enough, and never drop_caches
    for path in (*nodes, COMPACT, "/proc/sys/vm/drop_caches"):
        host.builder.write(path, "")
    assert pool_io.compact()
    assert _content(host, COMPACT) == b"1\n"
    assert [_content(host, path) for path in nodes] == [b"", b""]
    assert _content(host, "/proc/sys/vm/drop_caches") == b""
    # One node is better than none
    host.builder.remove(COMPACT)
    host.builder.remove(nodes[0])
    assert pool_io.compact()
    assert _content(host, nodes[1]) == b"1\n"


def _record_paths(patch):
    """
    With the monkeypatch context ``patch``, record the paths that go to the
    os functions, and fail on os.path.realpath() and on endless lookups
    """
    calls = []

    def recorder(name):
        real = getattr(os, name)

        def record(*args, **kwargs):
            path = args[0] if args else "."
            if not isinstance(path, int):
                calls.append(os.fspath(path))
                assert len(calls) < 20000, "endless lookup"
            return real(*args, **kwargs)

        return record

    def realpath(path, *_args, **_kwargs):
        raise AssertionError("os.path.realpath(%r) was called" % (path,))

    for name in ("open", "stat", "lstat", "readlink", "listdir", "scandir", "mkdir", "unlink"):
        patch.setattr(os, name, recorder(name))
    patch.setattr(os.path, "realpath", realpath)
    real_open = open

    def recording_open(path, *args, **kwargs):
        if not isinstance(path, int):
            calls.append(path)
        return real_open(path, *args, **kwargs)

    patch.setattr(qemuhook, "open", recording_open, raising=False)
    return calls


# The target of a link at ``where`` in a hand-built tree; ``outside`` is a
# second tree next to its root, with the same files
LINKS = {
    "absolute": lambda outside, where: outside + where,
    "absolute-host": lambda outside, where: where,
    "escaping": lambda outside, where: "../" * 40 + outside.lstrip("/") + where,
    "sibling": lambda outside, where: "../" * where.count("/") + "outside" + where,
    "looping": lambda outside, where: os.path.basename(where),
}


@pytest.mark.parametrize("kind", LINKS)
@pytest.mark.parametrize(
    "where",
    [
        "/sys",
        "/proc",
        "/sys/kernel",
        "/sys/bus/pci/devices",
        "/sys/kernel/mm/hugepages/hugepages-2048kB",
        "/sys/devices/system/node/node0",
    ],
)
def test_bluevm_qemuhook_poolio_confined(tmp_path, kind, where):
    # T-10: no method looks at, reads or writes anything outside the root,
    # wherever a symlink of a fake tree leads
    base = tmp_path / "base"
    outside = base / "outside"
    trees = {}
    for top in (base / "root", outside):
        builder = fakes.SysfsBuilder(str(top))
        builder.pci("0000:01:00.0", 1, 2, 0x010802, driver="nvme", boot_vga=True, drm=("card0",))
        builder.hugepage_pool(SIZE, 7)
        builder.meminfo(32 * GIB, 28 * GIB)
        builder.mounts([("none", "/dev/hugepages", "hugetlbfs", "pagesize=2M")])
        for path in (COMPACT, "/sys/devices/system/node/node0/compact"):
            builder.write(path, "")
        trees[top] = builder
    builder = trees[base / "root"]
    builder.remove(where)
    os.symlink(LINKS[kind](str(outside), where), builder.local(where))
    if kind in ("absolute", "escaping", "sibling"):
        assert os.path.samefile(builder.local(where), str(outside) + where)
    before = fakes.tree_snapshot(outside)
    pool_io = qemuhook.PoolIO(str(base / "root"), trusted_uid=os.getuid())
    device = "/sys/bus/pci/devices/0000:01:00.0"
    paths = (where, where + "/compact", device, device + "/class", POOL + "nr_hugepages", COMPACT)
    calls = {
        "exists": [(path,) for path in paths],
        "read_text": [(path,) for path in paths],
        "listdir": [(path,) for path in paths],
        "resolve": [(path,) for path in paths],
        "meminfo": [()],
        "page_sizes": [()],
        "default_page_kib": [()],
        "read_pool": [(SIZE,)],
        "set_persistent": [(SIZE, 5)],
        "compact": [()],
        "hugetlbfs_mounted": [(SIZE,)],
        "pci_function": [("0000:01:00.0",)],
    }
    public = {name for name in dir(qemuhook.PoolIO) if not name.startswith("_")}
    assert set(calls) == public
    results = []
    with pytest.MonkeyPatch.context() as patch:
        touched = _record_paths(patch)
        for name, arguments in calls.items():
            for args in arguments:
                try:
                    results.append((name, getattr(pool_io, name)(*args)))
                except (OSError, ValueError) as e:
                    results.append((name, type(e).__name__))
    assert touched
    realroot = str(base / "root")
    assert not [p for p in touched if p != realroot and not p.startswith(realroot + "/")]
    assert fakes.tree_snapshot(outside) == before
    # The link was in the way of something
    assert ("resolve", "OSError" if kind == "looping" else "ValueError") in results


def test_bluevm_qemuhook_poolio_absolute_root(tmp_path):
    # An absolute target that starts with the root itself stays inside, by
    # the name of the root as given and as resolved
    real = tmp_path / "real"
    (real / "data").mkdir(parents=True)
    (real / "data" / "text").write_text("inside", encoding="utf-8")
    (tmp_path / "alias").symlink_to("real")
    (real / "given").symlink_to(str(tmp_path / "alias" / "data"))
    (real / "resolved").symlink_to(str(real / "data"))
    (real / "dots").symlink_to("%s/./%s//data" % (tmp_path, "real"))
    (real / "twin").symlink_to(str(real) + "2")
    (tmp_path / "real2").mkdir()
    for root in (str(tmp_path / "alias"), str(tmp_path / "alias") + "/"):
        pool_io = qemuhook.PoolIO(root)
        for name in ("given", "resolved", "dots"):
            assert pool_io.resolve("/%s/text" % name) == "/data/text"
            assert pool_io.read_text("/%s/text" % name) == "inside"
        with pytest.raises(ValueError, match="leaves the root"):
            pool_io.exists("/twin")
    # A root that is made only later
    later = qemuhook.PoolIO(str(tmp_path / "later" / "root"))
    assert not later.exists("/x")
    (tmp_path / "later" / "root").mkdir(parents=True)
    (tmp_path / "later" / "root" / "x").write_text("1", encoding="utf-8")
    assert later.read_text("/x") == "1"


def test_bluevm_qemuhook_poolio_hop_limit(tmp_path):
    # Like the kernel: 40 symlinks in one lookup, not 41
    (tmp_path / "l0").write_text("end", encoding="utf-8")
    for number in range(1, 42):
        (tmp_path / ("l%d" % number)).symlink_to("l%d" % (number - 1))
    pool_io = qemuhook.PoolIO(str(tmp_path))
    assert pool_io.read_text("/l40") == "end"
    assert pool_io.read_text("/l41") is None
    with pytest.raises(OSError) as excinfo:
        pool_io.resolve("/l41")
    assert excinfo.value.errno == errno.ELOOP


def _random_tree(root, rng):
    """Directories, files and links of every kind; names repeat, so links hit"""
    names = ["a", "b", "c", "d"]
    directories = [""]
    for _number in range(12):
        path = "%s/%s" % (rng.choice(directories), rng.choice(names))
        local = root + path
        if os.path.lexists(local):
            continue
        kind = rng.randrange(6)
        if kind < 2:
            os.mkdir(local)
            directories.append(path)
        elif kind == 2:
            with open(local, "w", encoding="utf-8") as f:
                f.write(" text of %s\n" % path)
        else:
            parts = [rng.choice([*names, "..", ".", "", "gone"]) for _n in range(rng.randint(1, 4))]
            start = rng.choice(["", "", "../", "/", root + "/", root + "/../"])
            os.symlink(start + "/".join(parts) or ".", local)


def test_bluevm_qemuhook_poolio_like_hostfs(tmp_path):
    # T-10: PoolIO and HostFS walk a tree in the same way
    kinds = set()
    for seed in range(150):
        rng = random.Random(seed)
        root = str(tmp_path / str(seed) / "root")
        os.makedirs(root)
        _random_tree(root, rng)
        readers = (hostfs.HostFS(root), qemuhook.PoolIO(root))
        for _number in range(40):
            parts = [rng.choice(["a", "b", "c", "d", "..", "."]) for _n in range(rng.randint(1, 5))]
            path = "/" + "/".join(parts)
            for name in ("exists", "read_text", "listdir", "resolve"):
                answers = []
                for reader in readers:
                    try:
                        answers.append(getattr(reader, name)(path))
                        kinds.add(name)
                    except OSError as e:
                        answers.append(e.errno)
                        kinds.add(e.errno)
                    except ValueError:
                        answers.append(ValueError)
                        kinds.add(ValueError)
                assert answers[0] == answers[1], (seed, name, path)
    # The trees had something of everything
    assert kinds >= {ValueError, errno.ENOENT, errno.ENOTDIR, errno.ELOOP, "resolve"}


def test_bluevm_qemuhook_poolio_unusable_names(host):
    pool_io = _pool_io(host)
    for path in ("/a\0b", "/a\ud800"):
        for name in ("exists", "read_text", "listdir", "resolve"):
            with pytest.raises(ValueError):
                getattr(pool_io, name)(path)
    # Out of the root, also to a directory whose name begins like that of the root
    for path in ("/../x", "/../%s2/x" % os.path.basename(pool_io.root), "/etc/../../x"):
        with pytest.raises(ValueError, match="leaves the root"):
            pool_io.resolve(path)
    assert pool_io.resolve("/etc/../usr/bin") == "/usr/bin"


def test_bluevm_qemuhook_poolio_change_after_lookup(host, monkeypatch):
    # A symlink that takes the place of a name right after its lookup is not
    # followed, and a file that goes away then is not made
    pool_io = _pool_io(host)
    monkeypatch.setattr(pool_io, "resolve", lambda hostpath: hostpath)
    host.builder.symlink("/etc/file", "/etc/os-release")
    host.builder.symlink("/etc/directory", "/etc/dracut.conf.d")
    host.builder.remove(POOL + "nr_hugepages")
    host.builder.symlink(POOL + "nr_hugepages", "/etc/os-release")
    host.builder.mkdir("/sys/kernel/mm/hugepages/hugepages-1048576kB")
    before = fakes.tree_snapshot(host.env.root)
    assert pool_io.exists("/etc/file")
    assert pool_io.read_text("/etc/os-release")
    assert pool_io.read_text("/etc/file") is None
    assert pool_io.listdir("/etc/directory") == []
    for size, number in ((SIZE, errno.ELOOP), (GIB_PAGE, errno.ENOENT)):
        with pytest.raises(OSError) as excinfo:
            pool_io.set_persistent(size, 5)
        assert excinfo.value.errno == number
    assert fakes.tree_snapshot(host.env.root) == before


################
# The root "/" #
################


class _MovedOS:
    """
    The module os for a hook whose "/" is the fake tree ``root``: the
    functions that take a path add it, and what is not here is refused and
    kept in ``refused``. So the hook can run with the root "/", as under
    libvirt, and nothing reaches the real host.
    """

    # They take no path, or only change its text
    HARMLESS = {"close", "fchmod", "fsencode", "fspath", "fstat", "fsync", "getpid", "read"}
    HARMLESS |= {"strerror"}
    HARMLESS_PATH = {"basename", "dirname", "isabs", "join", "normpath", "split"}

    def __init__(self, root):
        self._root = root
        self.refused = []
        self.path = types.SimpleNamespace()
        for name in self.HARMLESS_PATH:
            setattr(self.path, name, getattr(os.path, name))

    def _refuse(self, what):
        self.refused.append(what)
        raise AssertionError("%s would reach the real host" % what)

    def __getattr__(self, name):
        if name in self.HARMLESS or name.startswith("O_"):
            return getattr(os, name)
        return self._refuse("os.%s" % name)

    def _moved(self, path):
        # Two slashes at the start are not "/" everywhere
        if not path.startswith("/") or path.startswith("//"):
            self._refuse("the path %r" % path)
        return self._root + path

    def lstat(self, path):
        return os.lstat(self._moved(path))

    def readlink(self, path):
        return os.readlink(self._moved(path))

    def open(self, path, flags, mode=0o777):
        return os.open(self._moved(path), flags, mode)

    def mkdir(self, path, mode):
        os.mkdir(self._moved(path), mode)

    def rename(self, source, target):
        os.rename(self._moved(source), self._moved(target))

    def unlink(self, path):
        os.unlink(self._moved(path))

    def listdir(self, fd):
        return os.listdir(self._number(fd))

    def open_file(self, fd, *args, **kwargs):
        """The builtin open() of the hook, which only gets what os.open() gave"""
        return open(self._number(fd), *args, **kwargs)

    def _number(self, fd):
        return fd if isinstance(fd, int) else self._refuse("the path %r" % fd)


@contextlib.contextmanager
def _root_moved_to(root):
    """
    A block in which "/" is ``root`` for the hook. Its tripwire is off, but
    only there and only after the module os of the hook is replaced.
    """
    moved = _MovedOS(root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(qemuhook, "os", moved)
        patch.setattr(qemuhook, "open", moved.open_file, raising=False)
        patch.setattr(qemuhook, "SyslogLog", None)
        patch.setattr(qemuhook, "_tripwire_armed", lambda: False)
        yield
    assert not moved.refused
    # And it is on again
    for factory in (qemuhook.PoolIO, qemuhook.Ledger):
        with fakes.expect_violations("HookTripwire"):
            with pytest.raises(HookTripwire):
                factory("/")


class _EasyKernel(qemuhook.PoolIO):
    """A PoolIO for the tree of ``host``, where the kernel has every page that it is asked for"""

    def __init__(self, host, root):
        super().__init__(root, trusted_uid=os.getuid())
        self._host = host

    def set_persistent(self, page_kib, count):
        super().set_persistent(page_kib, count)
        assert _content(self._host, POOL + "nr_hugepages").startswith(b"%d\n" % count)
        self._host.set_pool(count, page_kib)


def _with_root(host, root):
    """What the hook reads of ``host``, says and does, when its root is ``root``"""
    host.builder.remove("/run/bluevm")
    pool_io = _EasyKernel(host, root)
    ledger = qemuhook.Ledger(root, trusted_uid=os.getuid(), boottime=lambda: 1000.0)
    assert pool_io.root == ledger.root == root
    log = fakes.ListLog()
    seen = [
        vars(qemuhook.host_inventory(pool_io)),
        qemuhook.hugetlbfs_mounts(pool_io),
        qemuhook.read_meminfo(pool_io),
        {size: repr(pool) for size, pool in qemuhook.read_pools(pool_io).items()},
    ]
    for hostpath in ("/", "/run", "/dev/nvme0n1p1", "/sys/class/block/nvme0n1p2/dev", "/gone/x"):
        seen.append((pool_io.exists(hostpath), pool_io.listdir(hostpath)))
        seen.append(pool_io.read_text(hostpath, "none"))

    def run(operation, devices=""):
        argv = ["qemu", "win11", operation, dict(OPERATIONS)[operation], "-"]
        data = io.BytesIO(_domain(devices).encode("utf-8"))
        return qemuhook.run_hook(argv, data, io=pool_io, ledger=ledger, log=log)

    for bdf in sorted(name for name in host.builder.devpaths if qemuhook.BDF_RE.match(name)):
        seen.append((bdf, pool_io.pci_function(bdf)))
        assert run("prepare", _pci(bdf)) in (0, 1)
        assert run("release", _pci(bdf)) == 0
    seen.append([run("prepare", _block_disk(path)) for path in ("/dev/nvme0n1p1", "/dev/gone")])
    # Twice, so that the second one finds the ledger of the first
    for operation in ("prepare", "prepare", "started", "release"):
        assert run(operation) == 0
        names = os.listdir(host.local(qemuhook.LEDGER_DIR))
        files = {name: _content(host, "%s/%s" % (qemuhook.LEDGER_DIR, name)) for name in names}
        seen.append((operation, pool_io.read_pool(SIZE).nr, files))
    expected = [(DEFAULT_PAGES, [UUID + ".json"])] * 3 + [(0, [])]
    assert [(pages, list(files)) for _operation, pages, files in seen[-4:]] == expected
    return seen + log.lines


@pytest.mark.parametrize("build", [_reference, _b550])
def test_bluevm_qemuhook_real_root(tmp_path, build):
    # libvirt runs the hook with the root "/", and every other test with one
    # that has a name: both must read, say and do the same
    host = Host(tmp_path, build)
    expected = _with_root(host, host.env.root)
    with _root_moved_to(host.env.root):
        assert _with_root(host, "/") == expected
    # Only the real root may have links with an absolute target, and ".."
    # does not leave it
    links = {"/dev/one": "/dev/nvme0n1p1", "/dev/two": "../../../dev/nvme0n1p1"}
    for name, target in links.items():
        os.symlink(target, host.local(name))
    named = _EasyKernel(host, host.env.root)
    with _root_moved_to(host.env.root):
        real = _EasyKernel(host, "/")
        for name in links:
            assert real.resolve(name) == "/dev/nvme0n1p1"
            assert real.exists(name)
    for name in links:
        with pytest.raises(ValueError, match="leaves the root"):
            named.resolve(name)


#############
# Self-test #
#############


def test_bluevm_qemuhook_self_test(host, capfd):
    expected = {
        "hook_format": 1,
        "python": "%d.%d.%d" % sys.version_info[:3],
        "page_sizes_kib": [SIZE, GIB_PAGE],
        "default_page_kib": SIZE,
        "inventory": {
            "storage_pci": [NVME_BRIDGE, NVME],
            "input_pci": [USB_BRIDGE, USB],
            "keyboards": 1,
            "errors": ["cannot find the disk of /x (ext4 /dev/sdz1 8:99)"],
        },
    }
    host.builder.hugepage_pool(GIB_PAGE)
    _mount_dev(host, "8:99", "/x", "/dev/sdz1")
    before = fakes.tree_snapshot(host.env.root)
    out = io.StringIO()
    assert qemuhook.self_test(host.io, out) == 0
    text = out.getvalue()
    assert text.index("\n") == len(text) - 1
    assert json.loads(text) == expected
    # As install-hooks runs it: on the real stdout, whatever sys.stdout is
    assert qemuhook.run_hook(["qemu", "--self-test"], None, io=host.io) == 0
    assert capfd.readouterr() == (text, "")
    assert not host.io.writes
    assert fakes.tree_snapshot(host.env.root) == before


############################
# The proofs of section 7.9 #
############################

HOOK_IMPORTS = {
    "errno",
    "fcntl",
    "json",
    "os",
    "re",
    "stat",
    "sys",
    "syslog",
    "time",
    "xml.etree.ElementTree",
}
# Top-level modules that the hook must never load, not even through others
FORBIDDEN_MODULES = {"libvirt", "libvirtmod", "virtinst", "gi", "subprocess", "socket", "_socket"}
FORBIDDEN_NAMES = FORBIDDEN_MODULES | {"__import__", "exec", "eval", "compile", "importlib"}
FORBIDDEN_TEXTS = ("libvirt-sock", "virsh", "/run/libvirt", "/var/run/libvirt")
FORBIDDEN_OS = re.compile(r"^(system|popen|exec.*|spawn.*|posix_spawn.*|fork.*|startfile)$")
CHILD_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "VIRTINST_TEST_SUITE": "1"}


def _static_problems(source):
    """What the source of the hook must not have, as texts"""
    problems = []
    stdout_ok = ("main", "self_test")

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = function or node.name
        if isinstance(node, ast.Import):
            problems.extend(a.name for a in node.names if a.name not in HOOK_IMPORTS)
        if isinstance(node, ast.ImportFrom):
            problems.append("from %s" % node.module)
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append(node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            text = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            problems.extend(word for word in FORBIDDEN_TEXTS if word in text)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            name = "%s.%s" % (node.value.id, node.attr)
            if name in ("sys.stdout", "sys.__stdout__", "os.write") and function not in stdout_ok:
                problems.append(name)
            if node.value.id == "os" and FORBIDDEN_OS.match(node.attr):
                problems.append(name)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "print":
            files = [ast.dump(word.value) for word in node.keywords if word.arg == "file"]
            if files != [ast.dump(ast.parse("sys.stderr", mode="eval").body)]:
                problems.append("print")
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), None)
    return problems


def test_bluevm_qemuhook_proof_static():
    with open(HOOK_FILE, encoding="utf-8") as f:
        source = f.read()
    assert not _static_problems(source)
    # The hook writes to the real stdout only for --self-test
    assert source.count("sys.stdout") == source.count("sys.__stdout__") == 1


@pytest.mark.parametrize(
    "code",
    [
        "import subprocess",
        "def f():\n    import socket",
        "import os, libvirt",
        "import xml.etree.cElementTree",
        "from virtinst import cli",
        "from . import plan",
        "from os import path",
        "__import__('x')",
        "exec('x')",
        "x = eval",
        "compile('x', 'y', 'exec')",
        "importlib.import_module('x')",
        "x = 'qemu+unix:///system?socket=/run/libvirt/libvirt-sock'",
        "x = b'virsh list'",
        "sys.stdout.write('x')",
        "def f():\n    os.write(1, b'x')",
        "x = sys.__stdout__",
        "print('x')",
        "print('x', file=sys.stdout)",
        "def f(out):\n    print('x', file=out)",
        "os.system('x')",
        "os.execv('x', [])",
        "os.posix_spawn('x', [], {})",
        "os.fork()",
    ],
)
def test_bluevm_qemuhook_proof_static_finds(code):
    assert _static_problems(code)


def _hook_copy(tmp_path):
    """The hook as install-hooks puts it in place: the same bytes, another name"""
    path = tmp_path / "qemu.d" / "bluevm"
    path.parent.mkdir()
    with open(HOOK_FILE, "rb") as f:
        path.write_bytes(f.read())
    return str(path)


def _child(argv, xml="", cwd=None):
    """Run sys.executable like libvirt runs a hook, with a minimal environment"""
    result = subprocess.run(
        [sys.executable, *argv],
        input=xml.encode("utf-8"),
        capture_output=True,
        env=CHILD_ENV,
        cwd=cwd,
        timeout=60,
        check=False,
    )
    return result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8")


# Runs the hook in its copy against a fake root, with a kernel that does
# what it is told
PROOF_SCRIPT = """
import io, json, os, runpy, sys
hook_file, root, xml, out = sys.argv[1:]
hook = runpy.run_path(hook_file)

class Kernel(hook["PoolIO"]):
    def set_persistent(self, page_kib, count):
        super().set_persistent(page_kib, count)
        for name in ("nr", "free"):
            path = "sys/kernel/mm/hugepages/hugepages-%dkB/%s_hugepages" % (page_kib, name)
            with open(os.path.join(self.root, path), "w") as f:
                f.write("%d" % count)

class Log:
    lines = []
    def info(self, text):
        self.lines.append(text)
    error = info

kernel = Kernel(root, trusted_uid=os.getuid())
ledger = hook["Ledger"](root, trusted_uid=os.getuid())
with open(xml, "rb") as f:
    data = f.read()
runs = []
for argv in ("prepare begin", "started begin", "release end", "reconnect begin"):
    argv = ["x", "vm", *argv.split(), "-"]
    status = hook["run_hook"](argv, io.BytesIO(data), kernel, ledger, Log())
    runs.append([status, kernel.read_pool(2048).nr])
hook["self_test"](kernel, None)
with open(out, "w") as f:
    json.dump({"runs": runs, "lines": Log.lines, "modules": sorted(sys.modules)}, f)
"""


def test_bluevm_qemuhook_proof_runtime(host, tmp_path):
    # Whatever this Python always loads (sitecustomize, coverage) is no
    # business of the hook
    script = "import sys; print('\\n'.join(sys.modules))"
    status, baseline, _err = _child(["-I", "-c", script])
    assert status == 0
    xml, out = tmp_path / "vm.xml", tmp_path / "out.json"
    xml.write_text(_golden("profile-default"), encoding="utf-8")
    argv = ["-I", "-c", PROOF_SCRIPT, _hook_copy(tmp_path), host.env.root, str(xml), str(out)]
    status, stdout, err = _child(argv)
    assert (status, err) == (0, "")
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["runs"] == [[0, DEFAULT_PAGES], [0, DEFAULT_PAGES], [0, 0], [0, 0]]
    assert len(result["lines"]) == 3
    # Only the self-test prints
    assert json.loads(stdout)["hook_format"] == 1
    loaded = {name.split(".")[0] for name in set(result["modules"]) - set(baseline.split())}
    assert "syslog" in loaded
    assert not loaded & FORBIDDEN_MODULES


def test_bluevm_qemuhook_proof_executable(tmp_path):
    conn = _connect()
    try:
        xml = _libvirt_xml(conn, _golden("profile-default"))
    finally:
        conn.close()
    hook = _hook_copy(tmp_path)
    argv = ["-I", "-B", "-X", "importtime", hook, "vm", "reconnect", "begin", "-"]
    status, stdout, err = _child(argv, xml)
    assert (status, stdout) == (0, "")
    # "import time:   self [us] | cumulative | imported package"
    lines = [line for line in err.splitlines() if line.startswith("import time:")]
    assert lines == err.splitlines()
    loaded = {line.split("|")[2].strip().split(".")[0] for line in lines[1:]}
    assert "syslog" in loaded
    assert not loaded & FORBIDDEN_MODULES


def test_bluevm_qemuhook_proof_main(tmp_path):
    # The whole program as libvirt starts it. In this environment it may
    # not touch the host, so a handled operation of a blueVM domain ends at
    # the tripwire of the log, which only stops a "prepare".
    hook = ["-IB", _hook_copy(tmp_path)]
    marked, unmarked = _domain(), _domain(marker="")
    error = "blueVM hook: Internal error: HookTripwire: the hook must not log to the real syslog "
    for operation, sub in OPERATIONS:
        status, stdout, err = _child([*hook, "vm", operation, sub, "-"], marked)
        assert stdout == ""
        if operation == "prepare":
            assert status == 1
            assert err == error + "inside the test suite\n"
        else:
            assert (status, err) == (0, "")
    assert _child([*hook, "vm", "prepare", "begin", "-"], unmarked) == (0, "", "")
    assert _child(hook) == (0, "", "")
    # The self-test has no log, and stops before the first look at the host
    status, stdout, err = _child([*hook, "--self-test"])
    assert (status, stdout) == (1, "")
    assert err.rstrip().endswith(
        "HookTripwire: PoolIO must not use the real host inside the test suite"
    )
    assert os.listdir(tmp_path / "qemu.d") == ["bluevm"]


##################################
# The S6 part of bluevm_fakes.py #
##################################


def _counters(host, page_kib=SIZE):
    pool = host.io.read_pool(page_kib)
    return pool.nr, pool.free, pool.resv, pool.surplus


def test_bluevm_qemuhook_sim_kernel_set(big):
    # As in set_max_huge_pages() of the kernel (mm/hugetlb.c)
    kernel = big.io
    before = fakes.tree_snapshot(big.env.root)
    kernel.set_persistent(SIZE, 100)
    assert _counters(big) == (100, 100, 0, 0)
    kernel.set_in_use(SIZE, 60)
    assert _counters(big) == (100, 40, 0, 0)
    # Down: the pages in use stay as surplus, and are gone after their use
    kernel.set_persistent(SIZE, 0)
    assert _counters(big) == (60, 0, 0, 60)
    kernel.set_in_use(SIZE, 50)
    assert _counters(big) == (50, 0, 0, 50)
    # Up: the surplus ones turn persistent before any new one comes
    kernel.set_persistent(SIZE, 20)
    assert _counters(big) == (50, 0, 0, 30)
    kernel.set_persistent(SIZE, 50)
    assert _counters(big) == (50, 0, 0, 0)
    kernel.set_persistent(SIZE, 70)
    assert _counters(big) == (70, 20, 0, 0)
    kernel.set_in_use(SIZE, 0)
    assert _counters(big) == (70, 70, 0, 0)
    kernel.set_persistent(SIZE, 0)
    # The files are the whole state, and all of them are as before
    assert fakes.tree_snapshot(big.env.root) == before
    # Reserved pages stay like those in use, and are for nobody else
    big.set_pool(100, free=80, resv=30)
    kernel.set_persistent(SIZE, 0)
    assert _counters(big) == (50, 30, 30, 50)
    with pytest.raises(AssertionError, match="too few free pages"):
        kernel.set_in_use(SIZE, 21)
    kernel.set_in_use(SIZE, 21, reserved=29)
    assert _counters(big) == (50, 29, 29, 50)


# What a kernel 7.2.11 answered in a test VM, as (operation, value, the
# counters after it): "use" is (pages in use, pages reserved), None is ENOMEM
RECORDED = {
    "reserved": [
        ("set", 10, (10, 10, 0, 0)),
        ("use", (0, 6), (10, 10, 6, 0)),
        ("set", 8, (8, 8, 6, 0)),
        ("set", 4, (6, 6, 6, 2)),
        ("set", 0, (6, 6, 6, 6)),
        ("use", (3, 3), (6, 3, 3, 6)),
        ("set", 5, (6, 3, 3, 1)),
        ("use", (6, 0), (6, 0, 0, 1)),
        ("use", (0, 0), (5, 5, 0, 0)),
        ("set", 0, (0, 0, 0, 0)),
        ("use", (0, 1), None),
        ("set", 3, (3, 3, 0, 0)),
        ("use", (0, 4), None),
    ],
    "overcommit": [
        ("set", 2, (2, 2, 0, 0)),
        ("overcommit", 4, (2, 2, 0, 0)),
        ("use", (0, 5), (5, 5, 5, 3)),
        ("use", (5, 0), (5, 0, 0, 3)),
        ("set", 1, (5, 0, 0, 4)),
        ("set", 3, (5, 0, 0, 2)),
        ("use", (5, 3), None),
        ("overcommit", 0, (5, 0, 0, 2)),
        ("use", (0, 0), (3, 3, 0, 0)),
        ("set", 0, (0, 0, 0, 0)),
        ("overcommit", 8, (0, 0, 0, 0)),
        ("use", (8, 0), (8, 0, 0, 8)),
        ("set", 4, (8, 0, 0, 4)),
        ("set", 12, (12, 4, 0, 0)),
        ("set", 4, (8, 0, 0, 4)),
        ("use", (0, 0), (4, 4, 0, 0)),
    ],
}


@pytest.mark.parametrize("name", RECORDED)
def test_bluevm_qemuhook_sim_kernel_recorded(big, name):
    available = big.available()
    for operation, value, expected in RECORDED[name]:
        before = _counters(big)
        if operation == "set":
            big.io.set_persistent(SIZE, value)
        elif operation == "overcommit":
            big.builder.write(POOL + "nr_overcommit_hugepages", "%d\n" % value)
        elif expected is None:
            with pytest.raises(AssertionError, match="too few free pages"):
                big.io.set_in_use(SIZE, *value)
        else:
            big.io.set_in_use(SIZE, *value)
        assert _counters(big) == (expected or before), (operation, value)
        assert big.available() == available - _counters(big)[0] * SIZE


def test_bluevm_qemuhook_sim_kernel_knobs(big):
    kernel = big.io
    kernel.contiguous_pages = 10
    kernel.set_persistent(SIZE, 100)
    kernel.set_persistent(SIZE, 100)
    assert _counters(big)[0] == 10
    # Pages that go back can be had again
    kernel.set_persistent(SIZE, 4)
    kernel.set_persistent(SIZE, 100)
    assert _counters(big)[0] == 10
    assert kernel.compact()
    kernel.set_persistent(SIZE, 100)
    assert _counters(big)[0] == 10
    kernel.after_compact_pages = 25
    assert kernel.compact()
    kernel.set_persistent(SIZE, 100)
    assert _counters(big)[0] == 35
    # Surplus pages for a VM would be fresh ones as well
    big.set_pool(35, overcommit=50)
    with pytest.raises(AssertionError, match="too few free pages"):
        kernel.set_in_use(SIZE, 36)
    kernel.raise_on_set = errno.EACCES
    with pytest.raises(PermissionError):
        kernel.set_persistent(SIZE, 0)
    kernel.raise_on_set = lambda page_kib, count: errno.EIO if count == 1 else None
    with pytest.raises(OSError, match="nr_hugepages"):
        kernel.set_persistent(SIZE, 1)
    assert _counters(big)[0] == 35
    kernel.set_persistent(SIZE, 2)
    # Refused writes are recorded too
    assert kernel.writes[-5:] == [("compact",)] + [("set", SIZE, n) for n in (100, 0, 1, 2)]


def test_bluevm_qemuhook_sim_kernel_signal(big):
    # Each signal is for one write, and only for one that makes pages
    big.io.signal_after = [5, 7]
    for count, pages in ((0, 0), (20, 5), (3, 3), (20, 10), (20, 20)):
        big.io.set_persistent(SIZE, count)
        assert _counters(big)[0] == pages
    assert not big.io.signal_after


def test_bluevm_qemuhook_sim_kernel_meminfo(host):
    # Huge pages leave the available memory, and never more than there is
    host.io.set_persistent(SIZE, 1024)
    host.io.set_in_use(SIZE, 24)
    values = qemuhook.read_meminfo(host.env.hostfs)
    assert values["MemAvailable"] == 26 * GIB
    names = ("HugePages_Total", "HugePages_Free", "HugePages_Rsvd", "HugePages_Surp")
    assert [values[name] for name in names] == [1024, 1000, 0, 0]
    host.io.set_persistent(SIZE, 1 << 30)
    assert host.available() == 0
    assert host.pool()[0] == 28 * GIB // SIZE
    # A restart ends the VMs, with the pages that they use or have reserved
    host.io.set_in_use(SIZE, 24, reserved=76)
    host.builder.simulate_reboot(host.env.clock())
    assert _counters(host) == (0, 0, 0, 0)
    assert host.available() == 28 * GIB


def test_bluevm_qemuhook_seams(tmp_path):
    env = fakes.make_env(tmp_path)
    assert isinstance(env.pool_io, fakes.SimKernel)
    assert isinstance(env.ledger, fakes.RecordingLedger)
    assert env.pool_io.root == env.ledger.root == env.root
    assert env.pool_io.trusted_uid == env.ledger.trusted_uid == os.getuid()
    assert env.ledger.boottime is env.boottime
    # A read-only command may read with both, but not write
    fakes.SysfsBuilder(env.root, env).reference_host()
    env.pool_io.read_pool(SIZE)
    env.ledger.files()
    assert not env.pool_io.writes + env.ledger.writes
    assert fakes.assert_read_only(env, ["--version"])[0] == 0
    with env.ledger.lock(1):
        assert env.ledger.held
    assert not env.ledger.held
    assert env.ledger.writes == [("lock", 1)]
    with pytest.raises(AssertionError, match="ledger wrote"):
        fakes.assert_read_only(env, ["--version"])
    # The other builders of a HostEnv
    assert set(fakes.HOOK_DEFAULTS) <= {name for name, _prepare in fakes.HOST_DEFAULTS}
    assert HookTripwire in fakes.VIOLATION_CLASSES


def test_bluevm_qemuhook_recover_ledgers(host):
    # A frozen copy carries the pools and the ledgers (section 12.2)
    host.prepare()
    env = fakes.recover(fakes.freeze(host.env))
    assert env.ledger.load(UUID)["state"] == "starting"
    assert env.pool_io.read_pool(SIZE).nr == DEFAULT_PAGES
    qemuhook.release_pages(UUID, env.pool_io, env.ledger, host.log)
    assert env.pool_io.read_pool(SIZE).nr == 0
    assert host.pool()[0] == DEFAULT_PAGES


def test_bluevm_qemuhook_input_helpers(host):
    # The same layout as the kernel's, with links that stay in the tree
    path = host.builder.input_device("/sys/devices/virtual", KEYBOARD_KEYS)
    assert path == "/sys/devices/virtual/input/input100"
    assert host.io.resolve("/sys/class/input/input100") == path
    assert host.io.read_text(path + "/capabilities/key") == KEYBOARD_KEYS
    assert host.io.read_text(path + "/id/bustype") == "0003"
    other = host.builder.input_device("/sys/devices/virtual", "0", bustype=5)
    assert other.endswith("/input101")
    assert host.io.read_text(other + "/id/bustype") == "0005"
    interface = USB_PATH + "/1-3/1-3:1.0"
    path = host.builder.bluetooth_adapter("hci0", interface)
    assert path == interface + "/bluetooth/hci0"
    assert host.io.resolve("/sys/class/bluetooth/hci0") == path
    assert host.io.resolve("/sys/class/bluetooth/hci0/device") == interface
    for link in ("/sys/class/input/input100", "/sys/class/bluetooth/hci0", path + "/device"):
        assert not os.path.isabs(os.readlink(host.local(link)))
