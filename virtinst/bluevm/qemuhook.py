#!/usr/bin/python3 -IB
# bluevm-hook-format: 1
# blueVM libvirt qemu hook. Installed by "bluevm-host install-hooks" as
# /etc/libvirt/hooks/qemu.d/bluevm; remove it with "bluevm-host remove-hooks".
# Standard library only. It never calls libvirt and never writes to stdout.
#
# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The hook that libvirt runs for every operation of every qemu VM.

Only VMs with blueVM's metadata are its business. At "prepare" it refuses
a VM that would take a device the host needs (guard_domain()), then adds
the huge pages that the VM lacks to the kernel's pool; at "release" it
gives exactly those pages back, or hands them over to a VM that starts just
then and has counted on them. A ledger file in /run/bluevm/hugepages
records them, written before each change of the pool: after an
interruption at any point the next operation, of whichever VM, finishes
it, and no page is given back twice.

Everything else ends with exit status 0 and without output: a hook that
fails stops the start of a VM, or kills a running one at "reconnect", and
what it prints on stdout replaces the XML of a migration.

bluevm-host imports this file as virtinst.bluevm.qemuhook for its checks
and the hugepages command; install-hooks copies the same bytes to a place
where no virtinst exists. So it imports the standard modules below and no
others, its messages are English only, and it has its own copies of
HostFS.resolve() and hostrun.printable().

libvirt holds the lock of a VM while the hook of that VM waits for the
ledger lock. So nobody may call libvirt, ask or print anything while the
ledger lock is held; the functions here keep their log lines until then.
"""

import errno
import fcntl
import json
import os
import re
import stat
import sys
import syslog
import time
import xml.etree.ElementTree as ET

HOOK_FORMAT = 1
LEDGER_FORMAT = 1
BLUEVM_XMLNS = "urn:bluevm:libvirt:domain:1.0"
# What the host keeps, as in plan.py; below the recommended amount only
# bluevm-host warns
HOST_MIN_KIB = 4 * 1024 * 1024
HOST_RECOMMENDED_KIB = 6 * 1024 * 1024
# The memory that must stay available after a VM got its pages
MIN_AVAILABLE_AFTER_KIB = 2 * 1024 * 1024
# QEMU's own memory, without video and shared memory
QEMU_OVERHEAD_KIB = 512 * 1024
# A VM that did not reach "started" by then does not start any more
STALE_STARTING_SECONDS = 900
# Others wait for a hook that waits: a virtqemud that stops gives up after 30 s
# and leaves the hook behind, and a client that lists VMs hangs until the hook
# ends
LOCK_TIMEOUT_SECONDS = 20
STARTED_LOCK_TIMEOUT_SECONDS = 5
MAX_XML_BYTES = 8 << 20
RUN_DIR = "/run/bluevm"
LEDGER_DIR = RUN_DIR + "/hugepages"
LOCK_PATH = RUN_DIR + "/hugepages.lock"
GPU_DRIVERS = frozenset(["nouveau", "nvidia", "nova_core", "amdgpu", "radeon", "i915", "xe"])
# setup-vfio binds only cards of this maker, see detect.py
VENDOR_NVIDIA = 0x10DE
# The (operation, sub-operation) pairs that do anything
HANDLED = frozenset([("prepare", "begin"), ("started", "begin"), ("release", "end")])
# Set by the test suite and by pytest while a test runs: nothing here may
# reach the real host then
TEST_ENV_VARS = ("VIRTINST_TEST_SUITE", "PYTEST_CURRENT_TEST")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BDF_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")

_POOLS = "/sys/kernel/mm/hugepages"
_PCI_DEVICES = "/sys/bus/pci/devices"
_BLOCK_CLASS = "/sys/class/block"
_VIRTUAL_DEVICES = "/sys/devices/virtual/"
_READ_BYTES = 64 * 1024
_MAX_LEDGER_BYTES = 64 * 1024
# The most symlinks that one lookup follows, as in the Linux kernel
_MAX_SYMLINKS = 40
# The most layers of dm-crypt, LVM and md below a file system
_MAX_STACK = 8
# KEY_ESC to KEY_S: udev's input_id calls a device with all of them a keyboard
_KEYBOARD_KEYS = 0xFFFFFFFE
_BUS_BLUETOOTH = "0005"
_ESP_MOUNTS = ("/boot/efi", "/efi")
# KiB -> the --page-size of "bluevm-host hugepages alloc"; x86 has no others
_PAGE_SIZE_OPTIONS = {2048: "2M", 1048576: "1G"}
_MAX_REASONS = 5

# The advice of the texts for a VM that lacks memory
_MEMORY_ADVICE = (
    "Close applications, or reserve the memory right after the computer started: run '{command}'."
)
_GPU_IN_USE = (
    "The graphics card is in use by the host: PCI device {bdf} is driven by the host driver "
    "{driver} ({nodes})."
)
# {code: (what is wrong, what to do next or "")}: str.format() templates with
# named fields only. virt-manager cuts what its error dialog shows and leaves
# 250 characters for both, so further numbers belong in the log.
# hugepagecmd.HOOK_CODE_TEXT has the same texts for translation.
MESSAGES = {
    "bad-xml": ("The domain XML from libvirt cannot be checked: {error}", ""),
    "unsupported-memory": (
        "VM '{name}' uses {feature}, which blueVM does not support: a blueVM VM has a fixed "
        "memory size and one huge page size for all of it.",
        "",
    ),
    "no-huge-pages": (
        "VM '{name}' needs huge pages, but the kernel that runs now does not support them.",
        "Start a kernel with huge page support (CONFIG_HUGETLBFS), such as one of Fedora.",
    ),
    "page-size-unsupported": (
        "This host has no huge pages of {size} KiB; it has the sizes {sizes} (KiB).",
        "",
    ),
    "no-hugetlbfs-mount": (
        "No hugetlbfs for huge pages of {size} KiB is mounted.",
        "Use the default page size, or mount one with the option pagesize={size}K and then, when "
        "no VM is starting, restart virtqemud or the computer.",
    ),
    "host-too-small": (
        "VM '{name}' is too big for this computer: it needs {need} of memory and about {overhead} "
        "for QEMU, and the host must keep {floor} of its {total}.",
        "Lower the memory of the VM in its details (both values).",
    ),
    "low-memory": (
        "VM '{name}' needs {need} of free memory to start; {available} are free.",
        _MEMORY_ADVICE,
    ),
    "lock-timeout": (
        "Another huge page operation of blueVM did not finish within {seconds} s.",
        "Try again.",
    ),
    "alloc-failed": ("The free memory is too fragmented to start VM '{name}'.", _MEMORY_ADVICE),
    "alloc-no-memory": ("The memory ran out while VM '{name}' was starting.", _MEMORY_ADVICE),
    "manual-alloc-failed": (
        "Could only reserve {got} of {wanted} huge pages of {size} KiB after compaction and one "
        "retry; they were given back. The free memory is too fragmented.",
        "Close applications, or try again right after the computer started.",
    ),
    "manual-alloc-no-memory": (
        "Could only reserve {got} of {wanted} huge pages of {size} KiB after compaction and one "
        "retry; they were given back. The memory ran out.",
        "Close applications, or reserve fewer pages.",
    ),
    "manual-exists": (
        "{pages} huge pages of {size} KiB are already reserved by 'sudo bluevm-host hugepages "
        "alloc'.",
        "Give them back with 'sudo bluevm-host hugepages free' first.",
    ),
    "vm-starting": (
        "A VM that uses huge pages of {size} KiB is starting and may need the reserved pages.",
        "Try again when it runs.",
    ),
    "pool-write-failed": (
        "Cannot change the number of huge pages of {size} KiB: {error}.",
        "If SELinux denied it, 'sudo ausearch -m avc -ts recent' shows the denial.",
    ),
    "restore-incomplete": (
        "{left} huge pages of {size} KiB could not be given back after a failed reservation "
        "({error}).",
        "A restart of the computer frees them.",
    ),
    "boot-vga": (
        "PCI device {bdf} is the boot display of the host and must stay with the host.",
        # The setting is the way out for an NVIDIA card, the rest for any other
        "Make the integrated graphics the primary display in the firmware settings, and give the "
        "VM only an NVIDIA card.",
    ),
    "gpu-in-use-by-host": (
        _GPU_IN_USE,
        "Run 'sudo bluevm-host check' to see what is missing, such as 'sudo bluevm-host "
        "setup-vfio' or a restart.",
    ),
    "gpu-in-use-other-maker": (
        _GPU_IN_USE,
        "Take it out of the VM: blueVM can prepare only NVIDIA cards, and the VM starts only with "
        "a card on vfio-pci.",
    ),
    "host-storage": (
        "{source} holds host storage ({what}) and must stay with the host.",
        "Use a disk image or a separate disk.",
    ),
    "host-boot-share": (
        "The writable share {source} lets the VM change what the host boots from.",
        "Share it read-only, or share another directory.",
    ),
    "host-input": (
        "{source} carries a keyboard of the host ({what}) and must stay with the host.",
        "Use a device or controller without a keyboard.",
    ),
    "guard-unverified": (
        "Cannot rule out that {source} takes storage or input from the host: {reason}.",
        "Take it out of the VM.",
    ),
    "internal": ("Internal error: {error}", ""),
}


class HookTripwire(RuntimeError):
    """
    Code was about to use the real host while a TEST_ENV_VARS name is set:
    hostfs.HostAccessForbidden for a file that cannot import hostfs
    """


class HookError(Exception):
    """
    A refusal or failure. ``code`` is a key of MESSAGES and ``fields`` are
    the values of its texts; strings among them are escaped, so message() is
    one line whatever a VM name or path holds. ``fields`` may have more
    values than the texts name, for callers that show the numbers.
    ``results`` is what release_stale() did before it failed.
    """

    results = ()

    def __init__(self, code, **fields):
        super().__init__(code)
        self.code = code
        self.fields = {
            name: printable(value) if isinstance(value, str) else value
            for name, value in fields.items()
        }

    def reason(self):
        """What is wrong, for a caller with an advice of its own"""
        return MESSAGES[self.code][0].format(**self.fields)

    def message(self):
        """What is wrong and what to do next, in one line"""
        return " ".join(text.format(**self.fields) for text in MESSAGES[self.code] if text)

    def __str__(self):
        return self.message()


def printable(text):
    """
    ``text`` with every character that is not printable, line breaks and
    bidirectional overrides included, replaced by an escape such as \\x1b
    """
    out = []
    for char in str(text):
        if char.isprintable():
            out.append(char)
        elif ord(char) < 0x100:
            out.append("\\x%02x" % ord(char))
        elif ord(char) < 0x10000:
            out.append("\\u%04x" % ord(char))
        else:
            out.append("\\U%08x" % ord(char))
    return "".join(out)


def _size_text(kib, up=False):
    """A memory size for people, rounded down, or ``up`` for one that is needed"""
    if kib < 1048576:
        return "%d MiB" % (-(-kib // 1024) if up else kib // 1024)
    tenths = -(-kib * 10 // 1048576) if up else kib * 10 // 1048576
    return "%d.%d GiB" % divmod(tenths, 10)


def _tripwire_armed():
    return any(name in os.environ for name in TEST_ENV_VARS)


###########
# Logging #
###########


class SyslogLog:
    """The default log: "journalctl -t bluevm-hook" shows it"""

    def __init__(self):
        if _tripwire_armed():
            raise HookTripwire("the hook must not log to the real syslog inside the test suite")
        syslog.openlog("bluevm-hook", syslog.LOG_PID, syslog.LOG_DAEMON)

    def info(self, text):
        syslog.syslog(syslog.LOG_INFO, text)

    def error(self, text):
        syslog.syslog(syslog.LOG_ERR, text)


class _Lines:
    """
    A log that keeps its lines until flush(), so nothing is written while
    the ledger lock is held. A log that fails changes no result: the exit
    status of the hook decides whether a VM starts.
    """

    def __init__(self, prefix=""):
        self._prefix = prefix
        self._lines = []

    def info(self, text):
        self._lines.append(("info", self._prefix + text))

    def error(self, text):
        self._lines.append(("error", self._prefix + text))

    def flush(self, log):
        lines, self._lines = self._lines, []
        if log is None:
            return
        for level, text in lines:
            try:
                getattr(log, level)(text)
            except Exception:
                pass


####################
# Paths and PoolIO #
####################


def _names(path):
    """The names in ``path``, without empty ones"""
    return [name for name in path.split("/") if name]


def _below(target, tops):
    """
    The names of the absolute symlink target ``target`` after one of the
    roots ``tops``, or None when it starts with none of them
    """
    for top in tops:
        rest = target.split("/")
        done = 0
        while rest and done < len(top):
            name = rest.pop(0)
            if name in ("", "."):
                continue
            if name != top[done]:
                break
            done += 1
        if done == len(top):
            return rest
    return None


def _resolve(top, names, tops=None):
    """
    Where ``names`` lead from the directory ``top``, with every symlink
    resolved one name at a time like the kernel does: HostFS._resolve()
    without its deny set. ``tops`` are the names of the root, which an
    absolute target must start with; without them this resolves the root
    itself, which may not exist yet. Raises OSError for a missing name or
    a loop, and ValueError before a step that would leave the root.
    """
    resolved = top
    todo = names[::-1]
    links = 0
    while todo:
        name = todo.pop()
        if name in ("", "."):
            continue
        if name == "..":
            if resolved == top and top != "/":
                raise ValueError("a '..' leaves the root %s" % top)
            resolved = os.path.dirname(resolved)
            continue
        path = os.path.join(resolved, name)
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            if tops is not None or ".." in todo:
                raise
            return os.path.join(path, *[n for n in reversed(todo) if n not in ("", ".")])
        if not stat.S_ISLNK(mode):
            if todo and not stat.S_ISDIR(mode):
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
            resolved = path
            continue
        links += 1
        if links > _MAX_SYMLINKS:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), path)
        target = os.readlink(path)
        rest = target.split("/")
        if target.startswith("/"):
            if tops is not None:
                rest = _below(target, tops)
                if rest is None:
                    raise ValueError("the symlink %s -> %s leaves the root" % (path, target))
            resolved = top
        todo.extend(reversed(rest))
    return resolved


def _real_root(root, what):
    """
    (``root`` as normalized text, the directory it leads to). Raises
    HookTripwire for ``what`` when that is the real "/" inside the tests.
    """
    given = os.fspath(root)
    if not os.path.isabs(given):
        given = os.path.join(os.getcwd(), given)
    realroot = _resolve("/", given.split("/"))
    if realroot == "/" and _tripwire_armed():
        raise HookTripwire("%s must not use the real host inside the test suite" % what)
    return os.path.normpath(given), realroot


def _read_all(fd):
    chunks = []
    while True:
        chunk = os.read(fd, _READ_BYTES)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


class PoolIO:
    """
    What the hook reads of the host, and its writes to the huge page pools.

    exists(), read_text(), listdir() and resolve() take absolute host paths
    and do what the methods of HostFS do, so the functions below work with
    either as their ``reader``. Every method resolves its path below the
    root first and opens the result with O_NOFOLLOW, so no symlink in a
    fake tree can lead to the real host. set_persistent() and compact()
    write to kernel files that belong to ``trusted_uid`` and create none.
    """

    def __init__(self, root="/", trusted_uid=0):
        self.root, self._realroot = _real_root(root, "PoolIO")
        self.trusted_uid = trusted_uid
        # The names an absolute symlink target must start with
        self._tops = (_names(self._realroot), _names(self.root))

    # The reader protocol

    def resolve(self, hostpath):
        """
        The absolute host path that ``hostpath`` leads to, like
        HostFS.resolve(): OSError for a missing name, a name that is not a
        directory or a loop, ValueError when it leaves the root
        """
        os.fsencode(hostpath)
        if "\0" in hostpath:
            raise ValueError("embedded null byte")
        local = os.path.normpath(os.path.join(self.root, hostpath.lstrip("/")))
        if local != self.root and not local.startswith(os.path.join(self.root, "")):
            raise ValueError("%r leaves the root %s" % (hostpath, self.root))
        resolved = _resolve(self._realroot, _names(local[len(self.root) :]), self._tops)
        if self._realroot == "/":
            return resolved
        return resolved[len(self._realroot) :] or "/"

    def _local(self, hostpath):
        """The local path of a ``hostpath`` that resolve() gave"""
        return self._realroot.rstrip("/") + hostpath

    def _open(self, hostpath, flags):
        local = self._local(self.resolve(hostpath))
        return os.open(local, flags | os.O_NOFOLLOW | os.O_CLOEXEC)

    def exists(self, hostpath):
        try:
            os.lstat(self._local(self.resolve(hostpath)))
        except OSError:
            return False
        return True

    def read_text(self, hostpath, default=None):
        """The stripped content of a text file, or ``default`` if it cannot be read"""
        try:
            fd = self._open(hostpath, os.O_RDONLY)
            try:
                return _read_all(fd).decode("utf-8", "replace").strip()
            finally:
                os.close(fd)
        except OSError:
            return default

    def listdir(self, hostpath):
        """The sorted names in a directory, or [] if it cannot be read"""
        try:
            fd = self._open(hostpath, os.O_RDONLY | os.O_DIRECTORY)
            try:
                return sorted(os.listdir(fd))
            finally:
                os.close(fd)
        except OSError:
            return []

    # Memory and the pools

    def meminfo(self):
        return read_meminfo(self)

    def page_sizes(self):
        """The huge page sizes of this host in KiB, smallest first"""
        return _page_sizes(self)

    def default_page_kib(self):
        """The page size of <hugepages/> without a <page>, or None without huge pages"""
        return self.meminfo().get("Hugepagesize")

    def read_pool(self, page_kib):
        """The Pool of one page size. OSError when it cannot be read."""
        return _read_pool(self, page_kib)

    def _write_number(self, hostpath, number):
        """
        Write ``number`` to a kernel file. Unbuffered, so the error that the
        kernel answers with is raised here.
        """
        fd = self._open(hostpath, os.O_WRONLY)
        try:
            if os.fstat(fd).st_uid != self.trusted_uid:
                raise PermissionError(errno.EPERM, "not a file of the kernel", hostpath)
            with open(fd, "wb", buffering=0, closefd=False) as f:
                f.write(b"%d\n" % number)
        finally:
            os.close(fd)

    def set_persistent(self, page_kib, count):
        """
        Set the number of persistent huge pages. The kernel may stop below
        ``count``; read_pool() tells. OSError when the write is refused.
        """
        self._write_number(_pool_dir(page_kib) + "/nr_hugepages", count)

    def compact(self):
        """
        Ask the kernel once to compact memory, on every node. False when
        that was not possible; the caller then only tries again.
        """
        try:
            self._write_number("/proc/sys/vm/compact_memory", 1)
            return True
        except OSError:
            pass
        done = False
        nodes = "/sys/devices/system/node"
        for name in self.listdir(nodes):
            if re.match(r"^node[0-9]+$", name):
                try:
                    self._write_number("%s/%s/compact" % (nodes, name), 1)
                    done = True
                except OSError:
                    pass
        return done

    def hugetlbfs_mounted(self, page_kib):
        """True when a hugetlbfs with this page size is mounted"""
        default = self.default_page_kib()
        return any((size or default) == page_kib for _path, size in hugetlbfs_mounts(self))

    # PCI

    def pci_function(self, bdf):
        """
        The state of a PCI function for guard_domain(): ``exists``,
        ``driver`` (None without one), ``boot_vga`` (1, 0 or None),
        ``has_drm``, ``drm_nodes``, and ``pci_class`` and ``vendor``
        (numbers or None)
        """
        state = {
            "exists": False,
            "driver": None,
            "boot_vga": None,
            "has_drm": False,
            "drm_nodes": [],
            "pci_class": None,
            "vendor": None,
        }
        try:
            device = self.resolve("%s/%s" % (_PCI_DEVICES, bdf))
        except OSError:
            return state
        state["exists"] = True
        try:
            # Only the name of the driver counts, so the link is not followed
            target = os.readlink(self._local(device) + "/driver")
            state["driver"] = os.path.basename(target.rstrip("/"))
        except OSError:
            pass
        state["boot_vga"] = _parse_int(self.read_text(device + "/boot_vga"))
        state["drm_nodes"] = self.listdir(device + "/drm")
        state["has_drm"] = bool(state["drm_nodes"])
        state["pci_class"] = _parse_int(self.read_text(device + "/class"), 16)
        state["vendor"] = _parse_int(self.read_text(device + "/vendor"), 16)
        return state


#####################################
# Memory: what any reader can tell  #
#####################################


def _split_lines(text):
    """
    The lines of a file from the kernel. It escapes line feeds in a path, but
    not the other characters that splitlines() takes for the end of a line.
    """
    return [line for line in (text or "").split("\n") if line]


def _parse_int(text, base=10):
    """``text`` as a number, or None"""
    try:
        return int(text, base)
    except (TypeError, ValueError):
        return None


class Pool:
    """
    The counters of one huge page size. Reading ``nr`` gives the persistent
    and the surplus pages; writing nr_hugepages sets the persistent ones.
    """

    __slots__ = ("nr", "free", "resv", "surplus", "overcommit")

    def __init__(self, nr, free, resv, surplus, overcommit):
        self.nr = nr
        self.free = free
        self.resv = resv
        self.surplus = surplus
        self.overcommit = overcommit

    def __repr__(self):
        values = " ".join("%s=%d" % (name, getattr(self, name)) for name in self.__slots__)
        return "<Pool %s>" % values

    @property
    def persistent(self):
        return self.nr - self.surplus

    @property
    def available(self):
        """The free pages that nobody has reserved"""
        return self.free - self.resv


def parse_meminfo(text):
    """{name: number} of /proc/meminfo; sizes are in KiB"""
    values = {}
    for line in _split_lines(text):
        match = re.match(r"^(\S+):\s+([0-9]+)(?:\s+kB)?$", line.strip())
        if match:
            values[match.group(1)] = int(match.group(2))
    return values


def read_meminfo(reader):
    """parse_meminfo() of the host. OSError without the values the hook needs."""
    values = parse_meminfo(reader.read_text("/proc/meminfo"))
    for name in ("MemTotal", "MemAvailable"):
        if name not in values:
            raise OSError(errno.EIO, "no value for %s" % name, "/proc/meminfo")
    return values


def _pool_dir(page_kib):
    return "%s/hugepages-%dkB" % (_POOLS, page_kib)


def _page_sizes(reader):
    names = [re.match(r"^hugepages-([0-9]+)kB$", name) for name in reader.listdir(_POOLS)]
    return sorted(int(match.group(1)) for match in names if match)


def _read_pool(reader, page_kib):
    def count(name):
        path = "%s/%s_hugepages" % (_pool_dir(page_kib), name)
        value = _parse_int(reader.read_text(path))
        if value is None:
            raise OSError(errno.EIO, "no number", path)
        return value

    return Pool(
        nr=count("nr"),
        free=count("free"),
        resv=count("resv"),
        surplus=count("surplus"),
        overcommit=count("nr_overcommit"),
    )


def read_pools(reader):
    """{page size in KiB: Pool} of every huge page size of the host"""
    return {size: _read_pool(reader, size) for size in _page_sizes(reader)}


def _unescape(text):
    """A field of mountinfo, /proc/mounts or /proc/swaps, where \\040 is a space"""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), text)


def hugetlbfs_mounts(reader):
    """
    [(mount point, page size in KiB)] of the mounted hugetlbfs file systems;
    the size is None when the mount does not name one (the default size)
    """
    mounts = []
    for line in _split_lines(reader.read_text("/proc/mounts")):
        fields = line.split(" ")
        if len(fields) < 4 or fields[2] != "hugetlbfs":
            continue
        match = re.search(r"(?:^|,)pagesize=([0-9]+)([KMG]?)(?:,|$)", fields[3])
        size = None
        if match:
            factor = {"": 1, "K": 1024, "M": 1048576, "G": 1073741824}[match.group(2)]
            size = int(match.group(1)) * factor // 1024
        mounts.append((_unescape(fields[1]), size))
    return mounts


def pages_needed(memory_kib, page_kib):
    """The huge pages that hold ``memory_kib``, a last partial page included"""
    return -(-memory_kib // page_kib)


def capacity(
    meminfo,
    pool,
    needed,
    page_kib,
    overhead_kib,  # pylint: disable=redefined-outer-name
    pending=0,
):
    """
    Can the host give a VM ``needed`` huge pages of ``page_kib`` and QEMU
    ``overhead_kib`` more? ``pending`` are the pages that other starting
    VMs still wait for. Returns a dict:

    - ``shortfall``: the pages to add to the pool
    - ``host_left_kib``: what stays with the host of all its memory
    - ``available_after_kib``: what stays available right after the start
    - ``refusal``: "host-too-small", "low-memory" or None
    - ``below_recommended``: True below HOST_RECOMMENDED_KIB
    """
    shortfall = max(0, needed + pending - pool.available)
    host_left = meminfo["MemTotal"] - needed * page_kib - overhead_kib
    available_after = meminfo["MemAvailable"] - shortfall * page_kib - overhead_kib
    refusal = None
    if host_left < HOST_MIN_KIB:
        refusal = "host-too-small"
    elif shortfall and available_after < MIN_AVAILABLE_AFTER_KIB:
        refusal = "low-memory"
    return {
        "shortfall": shortfall,
        "host_left_kib": host_left,
        "available_after_kib": available_after,
        "refusal": refusal,
        "below_recommended": host_left < HOST_RECOMMENDED_KIB,
    }


##################
# The domain XML #
##################


class DomainInfo:
    """
    What the hook needs to know about a domain, see parse_domain(). The
    ``origin`` of each device says which element named it.
    """

    def __init__(self, name, uuid):
        self.name = name
        self.uuid = uuid
        self.memory_kib = 0
        self.uses_hugepages = False
        # None: the default huge page size of the host
        self.page_kib = None
        self.video_kib = 0
        self.shmem_kib = 0
        self.overhead_kib = 0
        # (PCI address, origin, managed); origin "hostdev", "interface" or
        # "disk nvme". ``managed``: libvirt takes it from its host driver.
        self.pci_hostdevs = []
        # (vendor, product, bus, device), None where the XML has no value
        self.usb_hostdevs = []
        # (path, origin) of what is a block device
        self.block_sources = []
        # (path, origin) of files outside /dev, which may be symlinks
        self.image_sources = []
        # (adapter name, bus, target, unit)
        self.scsi_sources = []
        # (directory, readonly)
        self.dir_sources = []
        # (pool, volume); only libvirt knows where they are
        self.volume_sources = []
        # (what, origin) that the guard does not look at; the hook logs them
        self.unchecked = []
        # (what, origin) of a kind the hook does not know; the guard refuses
        self.unverified = []


# libvirt's unit names (virScaleInteger()), lowercase, in bytes
_UNITS = {"b": 1, "byte": 1, "bytes": 1}
_UNITS.update((letter, 1024**power) for power, letter in enumerate("kmgtpe", 1))
_UNITS.update((letter + "ib", 1024**power) for power, letter in enumerate("kmgtpe", 1))
_UNITS.update((letter + "b", 1000**power) for power, letter in enumerate("kmgtpe", 1))

_NUMBER_RE = re.compile(r"^(?:0[xX]([0-9a-fA-F]+)|(0[0-7]*)|([1-9][0-9]*))$")
_MARKER_TAG = "{%s}vm" % BLUEVM_XMLNS
_DISK_TYPES = ("file", "block", "nvme", "volume", "network")


def _not_a_number(text, what):
    return HookError("bad-xml", error="%s %r is not a number" % (what, text))


def _number(text, what):
    """
    ``text`` as libvirt reads the numbers of addresses and IDs: decimal,
    0x hexadecimal or 0 octal
    """
    match = _NUMBER_RE.match((text or "").strip())
    if not match:
        raise _not_a_number(text, what)
    digits, base = next(pair for pair in zip(match.groups(), (16, 8, 10)) if pair[0])
    return int(digits, base)


def _size(text, what):
    """``text`` as libvirt reads sizes, always decimal"""
    if not re.match(r"^[0-9]+$", (text or "").strip()):
        raise _not_a_number(text, what)
    return int(text)


def to_kib(value, unit):
    """
    ``value`` (a number or its text) in the libvirt ``unit``, None or ""
    for KiB, as whole KiB, rounded up like libvirt does
    """
    factor = _UNITS.get((unit or "KiB").strip().lower())
    if factor is None:
        raise HookError("bad-xml", error="unknown unit %r" % unit)
    return -(-_size(str(value), "the size") * factor // 1024)


def _start_events(data):
    """Each element of ``data`` when it starts, already below its parent"""
    parser = ET.XMLPullParser(events=("start",))
    for start in range(0, len(data), _READ_BYTES):
        parser.feed(data[start : start + _READ_BYTES])
        for _event, element in parser.read_events():
            yield element
    try:
        parser.close()
    finally:
        # expat may keep what follows a long token until close(), which
        # then fails over something even later
        for _event, element in parser.read_events():
            yield element


def _has_dtd(data):
    # libvirt never writes one, and entities could blow the parser up
    return b"<!DOCTYPE" in data or b"<!ENTITY" in data


def find_marker(data):
    """
    True when the domain XML ``data`` (bytes) has blueVM's metadata element,
    False when it does not. None when that cannot be told: a DTD, or
    something that is no XML before the element. Reads up to the element
    only, so what comes after it does not matter.
    """
    if _has_dtd(data):
        return None
    root = None
    try:
        for element in _start_events(data):
            if root is None:
                root = element
            if element.tag == _MARKER_TAG and root.tag == "domain":
                parents = root.findall("metadata")
                if any(child is element for parent in parents for child in parent):
                    return True
    except Exception:
        # Whatever stops the parser: the domain may be none of blueVM's
        return None
    return False


def _domain_root(data):
    """(root element, UUID) of the domain XML ``data``"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    if _has_dtd(data):
        raise HookError("bad-xml", error="it has a document type declaration")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError) as e:
        raise HookError("bad-xml", error=str(e)) from e
    if root.tag != "domain":
        raise HookError("bad-xml", error="the root element is %r" % root.tag)
    uuid = (root.findtext("uuid") or "").strip().lower()
    if not UUID_RE.fullmatch(uuid):
        raise HookError("bad-xml", error="%r is not a UUID" % uuid)
    return root, uuid


def parse_domain(data):
    """
    The DomainInfo of the domain XML ``data`` (bytes or str), from libvirt
    or from virtinst. Raises HookError "bad-xml" or "unsupported-memory".
    What the parser does not know lands in ``unverified``.
    """
    root, uuid = _domain_root(data)
    domain = DomainInfo(root.findtext("name") or "", uuid)
    _parse_memory(domain, root)
    for disk in root.findall("devices/disk"):
        _parse_disk(domain, disk)
    for interface in root.findall("devices/interface[@type='hostdev']"):
        source = interface.find("source/address[@type='pci']")
        _add_pci(domain, source, "interface", interface, "a network device without a PCI address")
    for hostdev in root.findall("devices/hostdev"):
        _parse_hostdev(domain, hostdev)
    for filesystem in root.findall("devices/filesystem"):
        _parse_filesystem(domain, filesystem)
    for device in root.findall("devices/input"):
        _parse_input(domain, device)
    for tpm in root.findall("devices/tpm"):
        _parse_tpm(domain, tpm)
    for model in root.findall("devices/video/model"):
        for name in ("vram", "ram", "vgamem", "vram64"):
            domain.video_kib += _size(model.get(name, "0"), name)
    for size in root.findall("devices/shmem/size"):
        domain.shmem_kib += to_kib(size.text, size.get("unit") or "b")
    domain.overhead_kib = overhead_kib(domain)
    return domain


def overhead_kib(domain):
    """The host memory a VM needs next to its own: QEMU, video and shared memory"""
    return QEMU_OVERHEAD_KIB + domain.video_kib + domain.shmem_kib


def _parse_memory(domain, root):
    memory = root.find("memory")
    if memory is None:
        raise HookError("bad-xml", error="it has no <memory>")
    domain.memory_kib = to_kib(memory.text, memory.get("unit"))
    pages = root.findall("memoryBacking/hugepages/page")
    feature = None
    if root.find("maxMemory") is not None or root.find("devices/memory") is not None:
        feature = "memory devices or memory hot-plug"
    elif len(pages) > 1 or any(page.get("nodeset") is not None for page in pages):
        feature = "different huge pages for parts of its memory"
    if feature:
        raise HookError("unsupported-memory", name=domain.name, feature=feature)
    domain.uses_hugepages = root.find("memoryBacking/hugepages") is not None
    if pages:
        domain.page_kib = to_kib(pages[0].get("size"), pages[0].get("unit"))


def _pci_address(address):
    """The PCI address of an <address>, rebuilt from its numbers"""
    values = []
    for name, limit in (("domain", 0xFFFF), ("bus", 0xFF), ("slot", 0x1F), ("function", 7)):
        value = _number(address.get(name, "0"), "the PCI " + name)
        if value > limit:
            raise HookError("bad-xml", error="the PCI %s %#x is out of range" % (name, value))
        values.append(value)
    return "%04x:%02x:%02x.%x" % tuple(values)


def _add_pci(domain, address, origin, owner, what):
    """A PCI device at ``address``; without one, the unknown device ``what``"""
    if address is None:
        domain.unverified.append((what, origin))
    else:
        # libvirt 12.6.0 takes the controller of an nvme disk also when the
        # XML says managed='no'
        managed = owner.get("managed") == "yes" or origin == "disk nvme"
        domain.pci_hostdevs.append((_pci_address(address), origin, managed))


def _add_path(domain, path, origin):
    """The file or block device ``path`` of a disk or file system"""
    path = "/" + path.lstrip("/")
    if os.path.normpath(path).startswith("/dev/"):
        domain.block_sources.append((path, origin))
    else:
        domain.image_sources.append((path, origin))


def _parse_disk(domain, disk):
    """
    A disk with the layers below it: libvirt also gives the VM the backing
    files of its image and a data file, which can be block devices too
    """
    layers = [disk]
    for tag in ("backingStore", "dataStore", "mirror"):
        layers += [layer for layer in disk.iter(tag) if layer.find("source") is not None]
    for layer in layers:
        source = layer.find("source")
        kind = layer.get("type") or "file"
        if kind not in _DISK_TYPES:
            domain.unverified.append(("a disk of type '%s'" % kind, "disk"))
        elif kind == "nvme":
            address = None if source is None else source.find("address")
            if address is not None and source.get("type") != "pci":
                address = None
            _add_pci(domain, address, "disk nvme", source, "an NVMe disk without a PCI address")
        elif source is None:
            # An empty CD-ROM drive
            continue
        elif kind == "volume":
            pool, volume = source.get("pool"), source.get("volume")
            domain.volume_sources.append((pool, volume))
            domain.unchecked.append(("volume %s of pool %s" % (volume, pool), "disk volume"))
        elif kind == "network":
            what = "%s:%s" % (source.get("protocol"), source.get("name"))
            domain.unchecked.append((what, "disk network"))
        elif kind == "block" and source.get("dev"):
            domain.block_sources.append((source.get("dev"), "disk"))
        elif kind == "file" and source.get("file"):
            _add_path(domain, source.get("file"), "disk")


def _parse_filesystem(domain, filesystem):
    source = filesystem.find("source")
    if source is None:
        return
    if source.get("dir") is not None:
        readonly = filesystem.find("readonly") is not None
        domain.dir_sources.append((source.get("dir"), readonly))
    elif source.get("dev"):
        domain.block_sources.append((source.get("dev"), "filesystem"))
    elif source.get("file"):
        _add_path(domain, source.get("file"), "filesystem")
    else:
        what = "a shared file system of type '%s'" % (filesystem.get("type") or "mount")
        domain.unchecked.append((what, "filesystem"))


def _usb_source(source):
    """
    (vendor, product, bus, device) of a USB <source>, or None when that does
    not name a device: libvirt 12 also takes a bus with a port
    """
    values = []
    address = source.find("address")
    for element, name in (
        (source.find("vendor"), "id"),
        (source.find("product"), "id"),
        (address, "bus"),
        (address, "device"),
    ):
        text = None if element is None else element.get(name)
        values.append(None if text is None else _number(text, "the USB " + name))
    if None in values[:2] and None in values[2:]:
        return None
    return tuple(values)


def _parse_hostdev(domain, hostdev):
    source = hostdev.find("source")
    kind = (hostdev.get("mode") or "subsystem", hostdev.get("type"))
    what = "a host device of type '%s' (%s)" % (kind[1], kind[0])
    if source is None:
        pass
    elif kind == ("subsystem", "pci"):
        _add_pci(domain, source.find("address"), "hostdev", hostdev, what)
        return
    elif kind == ("subsystem", "usb"):
        what = "a USB device given by its port only"
        usb = _usb_source(source)
        if usb is not None:
            domain.usb_hostdevs.append(usb)
            return
    elif kind == ("subsystem", "scsi") and source.get("protocol") == "iscsi":
        domain.unchecked.append(("iscsi:%s" % source.get("name"), "hostdev"))
        return
    elif kind == ("subsystem", "scsi"):
        adapter, address = source.find("adapter"), source.find("address")
        if adapter is not None and address is not None:
            numbers = [_number(address.get(name), name) for name in ("bus", "target", "unit")]
            domain.scsi_sources.append((adapter.get("name"), *numbers))
            return
    elif kind == ("capabilities", "storage") and source.findtext("block"):
        domain.block_sources.append((source.findtext("block"), "hostdev storage"))
        return
    domain.unverified.append((what, "hostdev"))


def _parse_input(domain, device):
    """An input device of the host, which QEMU grabs while the VM uses it"""
    source = device.find("source")
    path = None if source is None else source.get("evdev") or source.get("dev")
    if path:
        domain.unchecked.append(("input device %s" % path, "input"))


def _parse_tpm(domain, tpm):
    """The TPM of the host, unless libvirt emulates one"""
    backend = tpm.find("backend[@type='passthrough']")
    if backend is not None:
        device = backend.find("device")
        path = None if device is None else device.get("path")
        domain.unchecked.append(("TPM device %s" % (path or "/dev/tpm0"), "tpm"))


######################
# The host inventory #
######################


class HostInventory:
    """What must stay with the host, see host_inventory()"""

    def __init__(self):
        # Name of a block device -> why: mount points, "swap", "btrfs"
        self.storage_names = {}
        # The whole disks among them, and the "major:minor" of all
        self.storage_disks = set()
        self.storage_devnums = set()
        # PCI address -> why, bridges on the way to the disk included
        self.storage_pci = {}
        # The USB devices that hold them, as dicts like ``keyboards``
        self.storage_usb = []
        self.esp_devnums = set()
        # Dicts with vendor, product, bus, device, path (in sysfs) and what
        self.keyboards = []
        # PCI address -> the keyboards behind it
        self.input_pci = {}
        # What could not be read or found: the guard is careful then
        self.errors = []


def _bdfs(path):
    """The PCI addresses in the sysfs path ``path``"""
    return [name for name in path.split("/") if BDF_RE.fullmatch(name)]


def _add_reason(reasons, key, reason):
    found = reasons.setdefault(key, [])
    if reason not in found:
        found.append(reason)


def _usb_device(reader, path):
    """The nearest USB device at or above the sysfs path ``path``, or None"""
    while path.count("/") > 2:
        if reader.exists(path + "/idVendor"):
            numbers = {}
            for name, entry, base in (
                ("vendor", "idVendor", 16),
                ("product", "idProduct", 16),
                ("bus", "busnum", 10),
                ("device", "devnum", 10),
            ):
                # -1 never matches a hostdev
                value = _parse_int(reader.read_text("%s/%s" % (path, entry)), base)
                numbers[name] = -1 if value is None else value
            return dict(numbers, path=path)
        path = os.path.dirname(path)
    return None


def _add_usb(devices, device, what):
    """Add the USB device to a list of the inventory, once"""
    for known in devices:
        if known["path"] == device["path"]:
            if what not in known["what"]:
                known["what"].append(what)
            return
    devices.append(dict(device, what=[what]))


def host_inventory(reader):
    """
    The HostInventory of the running host: everything below its mounted
    file systems and swap, and its keyboards. ``reader`` is a PoolIO or a
    HostFS. Never raises for a host it cannot read; ``errors`` tells.
    """
    inventory = HostInventory()
    for add in (_add_mounts, _add_swaps, _add_btrfs, _add_keyboards):
        try:
            add(inventory, reader)
        except (OSError, ValueError) as e:
            inventory.errors.append(printable("%s: %s" % (type(e).__name__, e)))
    return inventory


def _find(inventory, reader, path):
    """Where ``path`` leads. None, with a note in ``errors``, when it is gone."""
    try:
        return reader.resolve(path)
    except (OSError, ValueError) as e:
        inventory.errors.append(printable("cannot find %s: %s" % (path, type(e).__name__)))
        return None


def _add_mounts(inventory, reader):
    text = reader.read_text("/proc/self/mountinfo")
    if text is None:
        inventory.errors.append("cannot read /proc/self/mountinfo")
        return
    for line in _split_lines(text):
        fields = line.split(" ")
        try:
            # Optional fields come before the "-"
            end = fields.index("-", 6)
            fstype, source = fields[end + 1], _unescape(fields[end + 2])
        except (ValueError, IndexError):
            inventory.errors.append(printable("unknown line in mountinfo: %s" % line))
            continue
        devnum, mountpoint = fields[2], _unescape(fields[4])
        if not devnum.startswith("0:"):
            name = _name_of_devnum(reader, devnum)
        elif source.startswith("/dev/") and source != "/dev/fuse":
            # btrfs and some others have device numbers of their own
            name = _name_of_path(reader, source)
        elif fstype == "zfs":
            # Its disks are not in sysfs, so nothing tells which they are
            name = None
        else:
            continue
        if name is None:
            what = "cannot find the disk of %s (%s %s %s)" % (mountpoint, fstype, source, devnum)
            inventory.errors.append(printable(what))
            continue
        _add_storage(inventory, reader, name, mountpoint)
        number = reader.read_text("%s/%s/dev" % (_BLOCK_CLASS, name))
        if mountpoint in _ESP_MOUNTS and number:
            inventory.esp_devnums.add(number)


def _add_swaps(inventory, reader):
    text = reader.read_text("/proc/swaps")
    if text is None:
        inventory.errors.append("cannot read /proc/swaps")
        return
    for line in _split_lines(text)[1:]:
        fields = re.split(r"[ \t]+", line)
        # A swap file is on a mounted file system
        if len(fields) > 1 and fields[1] == "partition":
            name = _name_of_path(reader, _unescape(fields[0]))
            if name is None:
                inventory.errors.append(printable("cannot find the swap device %s" % fields[0]))
            else:
                _add_storage(inventory, reader, name, "swap")


def _add_btrfs(inventory, reader):
    """Every disk of the mounted btrfs file systems; mountinfo names only one of them"""
    for fsid in reader.listdir("/sys/fs/btrfs"):
        for name in reader.listdir("/sys/fs/btrfs/%s/devices" % fsid):
            _add_storage(inventory, reader, name, "btrfs")


def _name_of_devnum(reader, devnum):
    """The name of the block device ``devnum`` ("major:minor"), or None"""
    try:
        return os.path.basename(reader.resolve("/sys/dev/block/" + devnum))
    except (OSError, ValueError):
        pass
    for name in reader.listdir(_BLOCK_CLASS):
        if reader.read_text("%s/%s/dev" % (_BLOCK_CLASS, name)) == devnum:
            return name
    return None


def _name_of_path(reader, path):
    """The name of the block device that ``path`` leads to, or None"""
    try:
        resolved = reader.resolve(path)
        if not resolved.startswith("/dev/"):
            return None
        # The kernel writes the "/" of a device name as "!"
        name = resolved[len("/dev/") :].replace("/", "!")
        return name if reader.read_text("%s/%s/dev" % (_BLOCK_CLASS, name)) else None
    except (OSError, ValueError):
        return None


def _add_storage(inventory, reader, name, reason, depth=0):
    """
    Mark the block device ``name``, the devices it is made of (dm-crypt,
    LVM, md), its whole disk and the hardware that the disk hangs on
    """
    if reason in inventory.storage_names.get(name, ()):
        return
    _add_reason(inventory.storage_names, name, reason)
    sysdir = _find(inventory, reader, "%s/%s" % (_BLOCK_CLASS, name))
    if sysdir is None:
        return
    devnum = reader.read_text(sysdir + "/dev")
    if devnum:
        inventory.storage_devnums.add(devnum)
    if reader.exists(sysdir + "/partition"):
        disk = os.path.basename(os.path.dirname(sysdir))
        _add_storage(inventory, reader, disk, reason, depth)
        return
    inventory.storage_disks.add(name)
    slaves = reader.listdir(sysdir + "/slaves")
    if slaves and depth >= _MAX_STACK:
        inventory.errors.append(printable("too many layers below the block device %s" % name))
        return
    for slave in slaves:
        _add_storage(inventory, reader, slave, reason, depth + 1)
    for path in _disk_hardware(inventory, reader, name, sysdir):
        for bdf in _bdfs(path):
            _add_reason(inventory.storage_pci, bdf, reason)
        device = _usb_device(reader, path)
        if device:
            _add_usb(inventory.storage_usb, device, reason)


def _disk_hardware(inventory, reader, name, sysdir):
    """
    The sysfs paths that lead to the hardware of a whole disk: its own, or,
    for an NVMe disk with multipath support, which the kernel makes a
    virtual device, those of the controllers of its subsystem
    """
    if "/nvme-subsystem/" not in sysdir:
        return [sysdir]
    subsystem = os.path.dirname(sysdir)
    names = [entry for entry in reader.listdir(subsystem) if re.match(r"^nvme[0-9]+$", entry)]
    if not names:
        inventory.errors.append(printable("cannot find the controllers of the disk %s" % name))
    paths = [_find(inventory, reader, "%s/%s" % (subsystem, entry)) for entry in names]
    return [path for path in paths if path]


def _has_all_keys(text):
    """udev's test for a keyboard on the content of capabilities/key"""
    words = (text or "").split()
    value = _parse_int(words[-1], 16) if words else None
    return value is not None and value & _KEYBOARD_KEYS == _KEYBOARD_KEYS


def _is_boot_keyboard(reader, interface):
    values = [
        reader.read_text("%s/bInterface%s" % (interface, name))
        for name in ("Class", "SubClass", "Protocol")
    ]
    return values == ["03", "01", "01"]


def _add_keyboards(inventory, reader):
    """
    The keyboards of the host with what carries them: the input devices
    with the keys of a keyboard, and the USB boot keyboards, which count
    even before their driver made an input device
    """
    uhid = False
    for name in reader.listdir("/sys/class/input"):
        device = "/sys/class/input/" + name
        if not re.match(r"^input[0-9]+$", name):
            continue
        if not _has_all_keys(reader.read_text(device + "/capabilities/key")):
            continue
        bluetooth = reader.read_text(device + "/id/bustype") == _BUS_BLUETOOTH
        path = _find(inventory, reader, device)
        if path is None:
            continue
        if not path.startswith(_VIRTUAL_DEVICES):
            what = "Bluetooth keyboard" if bluetooth else "keyboard"
            _add_input(inventory, reader, path, what)
        elif bluetooth:
            # BlueZ makes it through uhid, below no adapter. No VM device
            # can take the other virtual keyboards.
            uhid = True
    for name in reader.listdir("/sys/class/bluetooth") if uhid else ():
        # Of a connection such as hci0:64 the device is its adapter
        adapter = "/sys/class/bluetooth/%s/device" % name
        path = _find(inventory, reader, adapter) if reader.exists(adapter) else None
        if path:
            _add_input(inventory, reader, path, "Bluetooth keyboard")
    for name in reader.listdir("/sys/bus/usb/devices"):
        # The interfaces are listed next to the devices, with a ":"
        path = None if ":" in name else _find(inventory, reader, "/sys/bus/usb/devices/" + name)
        for interface in reader.listdir(path) if path else ():
            if ":" in interface and _is_boot_keyboard(reader, "%s/%s" % (path, interface)):
                _add_input(inventory, reader, path, "keyboard")


def _add_input(inventory, reader, path, what):
    """Mark what carries the keyboard ``what`` at the sysfs path ``path``"""
    device = _usb_device(reader, path)
    if device:
        what = "%s on USB device %04x:%04x" % (what, device["vendor"], device["product"])
        _add_usb(inventory.keyboards, device, what)
    for bdf in _bdfs(path):
        _add_reason(inventory.input_pci, bdf, what)


#############
# The guard #
#############


class SourceInfo:
    """
    Where a block or SCSI source of a domain leads: the block device
    ``name``, its ``devnum`` ("major:minor") and its whole ``disk``. All
    None for a SCSI device that is no disk. ``resolved`` is False when it
    could not be found.
    """

    def __init__(self, resolved=False, name=None, devnum=None, disk=None):
        self.resolved = resolved
        self.name = name
        self.devnum = devnum
        self.disk = disk


def _source_info(reader, name):
    """The SourceInfo of the block device ``name``"""
    if name is None:
        return SourceInfo()
    try:
        sysdir = reader.resolve("%s/%s" % (_BLOCK_CLASS, name))
    except (OSError, ValueError):
        return SourceInfo()
    disk = name
    if reader.exists(sysdir + "/partition"):
        disk = os.path.basename(os.path.dirname(sysdir))
    return SourceInfo(True, name, reader.read_text(sysdir + "/dev"), disk)


def _scsi_info(reader, source):
    """The SourceInfo of an entry of DomainInfo.scsi_sources"""
    adapter, bus, target, unit = source
    match = re.match(r"^scsi_host([0-9]+)$", adapter or "")
    if not match:
        return SourceInfo()
    device = "/sys/bus/scsi/devices/%s:%d:%d:%d" % (match.group(1), bus, target, unit)
    if not reader.exists(device):
        return SourceInfo()
    if not reader.exists(device + "/block"):
        # A tape drive or a scanner
        return SourceInfo(True)
    names = reader.listdir(device + "/block")
    return _source_info(reader, names[0] if len(names) == 1 else None)


def classify_sources(domain, reader):
    """
    {path or SCSI source: SourceInfo} of everything in the DomainInfo
    ``domain`` that is a block device: its block and SCSI sources, and the
    images that are symlinks to one
    """
    sources = {}
    for path, _origin in domain.block_sources:
        sources[path] = _source_info(reader, _name_of_path(reader, path))
    for path, _origin in domain.image_sources:
        try:
            resolved = reader.resolve(path)
        except (OSError, ValueError):
            # No such file: QEMU reports that itself
            continue
        if resolved.startswith("/dev/"):
            sources[path] = _source_info(reader, _name_of_path(reader, path))
    for source in domain.scsi_sources:
        sources[source] = _scsi_info(reader, source)
    return sources


def _reasons_text(reasons):
    text = ", ".join(reasons[:_MAX_REASONS])
    more = len(reasons) - _MAX_REASONS
    return "%s and %d more" % (text, more) if more > 0 else text


def _usb_text(vendor, product, bus, device):
    if vendor is None or product is None:
        return "USB device %d on bus %d" % (device, bus)
    return "USB device %04x:%04x" % (vendor, product)


def _usb_match(hostdev, devices):
    """The entry of ``devices`` that the USB hostdev may be, or None"""
    vendor, product, bus, number = hostdev
    for device in devices:
        if (vendor, product) == (device["vendor"], device["product"]):
            return device
        if (bus, number) == (device["bus"], device["device"]):
            return device
    return None


def _guard_pci(bdf, inventory, function):
    errors = []
    if function.get("boot_vga") == 1:
        errors.append(HookError("boot-vga", bdf=bdf))
    elif function.get("drm_nodes") or function.get("driver") in GPU_DRIVERS:
        nodes = ", ".join(function.get("drm_nodes") or ()) or "no DRM nodes"
        driver = function.get("driver") or "unknown"
        if function.get("vendor") == VENDOR_NVIDIA:
            errors.append(HookError("gpu-in-use-by-host", bdf=bdf, driver=driver, nodes=nodes))
        else:
            errors.append(HookError("gpu-in-use-other-maker", bdf=bdf, driver=driver, nodes=nodes))
    source = "PCI device %s" % bdf
    pci_class = function.get("pci_class")
    if bdf in inventory.storage_pci:
        what = _reasons_text(inventory.storage_pci[bdf])
        errors.append(HookError("host-storage", source=source, what=what))
    elif inventory.errors and (pci_class is None or pci_class >> 16 == 0x01):
        reason = "the disks of the host are not all known (%s)" % inventory.errors[0]
        errors.append(HookError("guard-unverified", source=source, reason=reason))
    if bdf in inventory.input_pci:
        what = _reasons_text(inventory.input_pci[bdf])
        errors.append(HookError("host-input", source=source, what=what))
    return errors


def _guard_block(source, inventory, info):
    """The HookError for a block device, or None"""
    if info is None or not info.resolved:
        reason = "it is no block device that this host knows"
        return HookError("guard-unverified", source=source, reason=reason)
    if info.name is None:
        return None
    if info.devnum is not None and info.devnum in inventory.esp_devnums:
        return HookError("host-storage", source=source, what="the EFI system partition")
    if info.name in inventory.storage_names:
        what = _reasons_text(inventory.storage_names[info.name])
        return HookError("host-storage", source=source, what=what)
    if info.devnum is not None and info.devnum in inventory.storage_devnums:
        return HookError("host-storage", source=source, what="device %s" % info.devnum)
    if info.disk in inventory.storage_disks:
        what = _reasons_text(inventory.storage_names[info.disk])
        what = "a partition of %s, which holds %s" % (info.disk, what)
        return HookError("host-storage", source=source, what=what)
    if inventory.errors:
        reason = "the disks of the host are not all known (%s)" % inventory.errors[0]
        return HookError("guard-unverified", source=source, reason=reason)
    return None


def _is_boot_path(path):
    """True for "/", /boot, /efi and what is below the last two"""
    path = os.path.normpath("/" + path.lstrip("/"))
    return path in ("/", "/boot", "/efi") or path.startswith(("/boot/", "/efi/"))


def guard_domain(domain, inventory, functions, sources):
    """
    The reasons, as a list of HookErrors, why the VM would take something
    that the host needs; [] when it may start. A safety net against
    mistakes, no security boundary: who can define VMs can remove blueVM's
    metadata. Pure: ``functions`` is {PCI address: PoolIO.pci_function()},
    ``sources`` comes from classify_sources().
    """
    errors = []
    for bdf, _origin, _managed in domain.pci_hostdevs:
        errors += _guard_pci(bdf, inventory, functions.get(bdf) or {})
    images = [(path, origin) for path, origin in domain.image_sources if path in sources]
    checked = [(path, path) for path, _origin in domain.block_sources + images]
    checked += [("SCSI device %s:%d:%d:%d" % source, source) for source in domain.scsi_sources]
    errors += [_guard_block(text, inventory, sources.get(key)) for text, key in checked]
    for path, readonly in domain.dir_sources:
        if not readonly and _is_boot_path(path):
            errors.append(HookError("host-boot-share", source=path))
    for hostdev in domain.usb_hostdevs:
        source = _usb_text(*hostdev)
        for code, devices in (
            ("host-storage", inventory.storage_usb),
            ("host-input", inventory.keyboards),
        ):
            device = _usb_match(hostdev, devices)
            if device:
                what = _reasons_text(device["what"])
                errors.append(HookError(code, source=source, what=what))
    for what, _origin in domain.unverified:
        reason = "blueVM does not know this kind of device"
        errors.append(HookError("guard-unverified", source=what, reason=reason))
    return [error for error in errors if error is not None]


###########
# Ledgers #
###########


_STATES = {
    "vm": ("allocating", "starting", "running", "releasing"),
    "manual": ("allocating", "allocated", "releasing"),
}
# Saved before the pool changes and replaced or deleted before the lock is let
# go: whoever takes it and finds one knows that an operation did not get there
_UNFINISHED = ("allocating", "releasing")
_MANUAL_KEY_RE = re.compile(r"^manual-[1-9][0-9]*$")


def _boottime():
    """Seconds since boot, suspend included"""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def manual_key(page_kib):
    """The ledger key of the pages that "hugepages alloc" reserved"""
    return "manual-%d" % page_kib


def entry_key(entry):
    """The ledger key of an entry: the UUID of its VM, or manual_key()"""
    return entry["uuid"] if entry["kind"] == "vm" else manual_key(entry["page_kib"])


def _entry_problem(key, entry):
    """Why ``entry`` is no valid ledger entry for ``key``, or None"""
    if not isinstance(entry, dict):
        return "no JSON object"
    counts = ["format", "page_kib", "needed", "added", "persistent_before", "target"]
    if entry.get("state") == "releasing":
        counts.append("pool_at_release")
    for name in counts:
        # type(): True is an int too
        if type(entry.get(name)) is not int or entry[name] < 0:
            return "bad value of %s" % name
    if entry["format"] != LEDGER_FORMAT:
        return "ledger format %d" % entry["format"]
    for name in ("created", "updated"):
        value = entry.get(name)
        if type(value) not in (int, float) or not 0 <= value < float("inf"):
            return "bad value of %s" % name
    if entry.get("kind") not in ("vm", "manual") or entry["page_kib"] == 0:
        return "bad value of kind or page_kib"
    if entry.get("state") not in _STATES[entry["kind"]]:
        return "bad value of state"
    if entry_key(dict({"uuid": None}, **entry)) != key:
        return "it belongs to another file name"
    return None


class LedgerFile:
    """
    One file in the ledger directory. ``status`` is "valid", with its
    ``entry``; "foreign", made by a newer hook; or "corrupt". For the last
    two ``reason`` says why; they never count and nothing here deletes or
    replaces them.
    """

    def __init__(self, key, status, entry=None, reason=None):
        self.key = key
        self.status = status
        self.entry = entry
        self.reason = reason


class _Lock:
    """The held ledger lock; leaving the block lets it go"""

    def __init__(self, fd):
        self._fd = fd

    def __enter__(self):
        return self

    def __exit__(self, *_exc_info):
        os.close(self._fd)


class Ledger:
    """
    The record of the huge pages that blueVM added, one JSON file per VM
    (<uuid>.json) and per page size reserved by hand (manual-<KiB>.json).
    An entry is a dict with format, kind ("vm" or "manual"), uuid (vm
    only), page_kib, needed, added, persistent_before, target,
    pool_at_release, state, created and updated (seconds since boot). It
    never holds a VM name.

    Files are replaced by rename, so reading them needs no lock. Only the
    functions of this module that change the pool take lock().

    ``deny`` is for tests that model an unprivileged user: it is called
    with (host path, access) before each access and raises PermissionError,
    like HostFS.check_access().
    """

    def __init__(
        self,
        root="/",
        trusted_uid=0,
        monotonic=time.monotonic,
        sleep=time.sleep,
        boottime=_boottime,
        deny=None,
    ):
        self.root, realroot = _real_root(root, "Ledger")
        self.trusted_uid = trusted_uid
        self.boottime = boottime
        self._base = realroot.rstrip("/")
        self._monotonic = monotonic
        self._sleep = sleep
        self._deny = deny

    def _local(self, hostpath, access):
        """The local path of ``hostpath``, for ``access`` ("stat", "list" or "read")"""
        if self._deny is not None:
            self._deny(hostpath, access)
        return self._base + hostpath

    @staticmethod
    def _path(key):
        return "%s/%s.json" % (LEDGER_DIR, key)

    def ensure_dirs(self):
        """
        Create the missing directories below /run and check both: a real
        directory of ``trusted_uid`` with the exact mode. Normally the
        tmpfiles entry made them at boot.
        """
        for hostpath, mode in ((RUN_DIR, 0o755), (LEDGER_DIR, 0o700)):
            local = self._local(hostpath, "stat")
            try:
                os.mkdir(local, mode)
            except FileExistsError:
                pass
            st = os.lstat(local)
            if stat.S_ISDIR(st.st_mode) and st.st_uid == self.trusted_uid:
                if stat.S_IMODE(st.st_mode) != mode:
                    # The umask, or somebody's chmod
                    fd = os.open(local, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fchmod(fd, mode)
                    finally:
                        os.close(fd)
                    st = os.lstat(local)
                if stat.S_IMODE(st.st_mode) == mode:
                    continue
            error = "%s is no directory of the root user with mode %04o" % (hostpath, mode)
            raise HookError("internal", error=error)

    def lock(self, timeout, check_cancel=None):
        """
        Take the ledger lock and return it for a with block. Raises
        HookError "lock-timeout" after ``timeout`` seconds. The file is
        0600, so no other user can hold it and block the VMs.
        ``check_cancel()`` may raise to end the wait. It is called before
        each try, because nobody asks again once the lock is there.
        """
        local = self._local(LOCK_PATH, "read")
        self.ensure_dirs()
        # SELinux does not let the hook write to a file that bluevm-host made
        # first, or change its mode; flock() needs neither. With O_NONBLOCK a
        # FIFO is refused below, and not waited for.
        flags = os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(local, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != self.trusted_uid:
                raise HookError("internal", error="%s is no file of the root user" % LOCK_PATH)
            if stat.S_IMODE(st.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            deadline = self._monotonic() + timeout
            while True:
                if check_cancel is not None:
                    check_cancel()
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return _Lock(fd)
                except BlockingIOError:
                    pass
                if self._monotonic() >= deadline:
                    raise HookError("lock-timeout", seconds=timeout)
                self._sleep(0.1)
        except BaseException:
            os.close(fd)
            raise

    # Reading

    def read(self, key):
        """The LedgerFile of ``key``, or None when there is no such file"""
        if not UUID_RE.fullmatch(key) and not _MANUAL_KEY_RE.fullmatch(key):
            return LedgerFile(key, "corrupt", reason="not the name of a ledger")
        local = self._local(self._path(key), "read")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(local, flags)
        except FileNotFoundError:
            return None
        except PermissionError:
            raise
        except OSError as e:
            return LedgerFile(key, "corrupt", reason=e.strerror)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != self.trusted_uid:
                return LedgerFile(key, "corrupt", reason="no regular file of the root user")
            if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return LedgerFile(key, "corrupt", reason="other users can write to it")
            if st.st_size > _MAX_LEDGER_BYTES:
                return LedgerFile(key, "corrupt", reason="too large")
            data = _read_all(fd)
        finally:
            os.close(fd)
        try:
            entry = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            return LedgerFile(key, "corrupt", reason="no JSON")
        version = entry.get("format") if isinstance(entry, dict) else None
        if type(version) is int and version > LEDGER_FORMAT:
            return LedgerFile(key, "foreign", reason="ledger format %d" % version)
        problem = _entry_problem(key, entry)
        if problem:
            return LedgerFile(key, "corrupt", reason=problem)
        return LedgerFile(key, "valid", entry=entry)

    def files(self):
        """
        The LedgerFile of every ledger, sorted by name. PermissionError when
        only root may read them.
        """
        local = self._local(LEDGER_DIR, "list")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(local, flags)
        except FileNotFoundError:
            return []
        try:
            names = sorted(os.listdir(fd))
        finally:
            os.close(fd)
        suffix = ".json"
        found = [self.read(name[: -len(suffix)]) for name in names if name.endswith(suffix)]
        # One can go away after the listing
        return [item for item in found if item is not None]

    def load(self, key):
        """The valid entry of ``key``, or None"""
        found = self.read(key)
        return found.entry if found is not None else None

    def _others(self, page_kib, exclude):
        """The valid entries with this page size, without that of ``exclude``"""
        entries = [item.entry for item in self.files() if item.status == "valid"]
        return [
            entry
            for entry in entries
            if entry["page_kib"] == page_kib and entry_key(entry) != exclude
        ]

    def is_starting(self, entry):
        """True while the VM of ``entry`` may still wait for its pages"""
        if entry["kind"] != "vm" or entry["state"] not in ("starting", "allocating"):
            return False
        return self.boottime() - entry["created"] < STALE_STARTING_SECONDS

    def pending_need(self, page_kib, exclude=None):
        """
        The pages that VMs between "prepare" and "started" need: they are in
        the pool and still look free
        """
        return sum(e["needed"] for e in self._others(page_kib, exclude) if self.is_starting(e))

    def waiting(self, page_kib, exclude=None):
        """
        The entries of the VMs between "prepare" and "started", sorted by
        name. While the lock is held, an "allocating" one is not among them:
        its "prepare" is over and failed.
        """
        entries = [e for e in self._others(page_kib, exclude) if e["state"] == "starting"]
        return [entry for entry in entries if self.is_starting(entry)]

    def protected_pages(self, page_kib, exclude=None):
        """The pages that the other ledgers added; a release leaves them in the pool"""
        return sum(entry["added"] for entry in self._others(page_kib, exclude))

    # Writing, only while the lock is held

    def save(self, entry):
        """
        Write ``entry`` to its file, with a new "updated" time. Refuses to
        replace a file that is not a valid ledger of this format.
        """
        key = entry_key(entry)
        entry = dict(entry, updated=self.boottime())
        problem = _entry_problem(key, entry)
        if problem:
            raise ValueError("ledger entry %s: %s" % (key, problem))
        found = self.read(key)
        if found is not None and found.status != "valid":
            error = "the ledger %s is %s (%s) and is not replaced; remove it by hand" % (
                self._path(key),
                found.status,
                found.reason,
            )
            raise HookError("internal", error=error)
        local = self._local(self._path(key), "read")
        directory, name = os.path.split(local)
        # No writer but this one: a file of that name is left from a process
        # that died with the same process id
        temporary = "%s/.tmp-%s-%d" % (directory, name, os.getpid())
        self._unlink(temporary)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(temporary, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with open(fd, "wb", closefd=False) as f:
                f.write((json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
            os.fsync(fd)
            os.rename(temporary, local)
        except BaseException:
            self._unlink(temporary)
            raise
        finally:
            os.close(fd)
        self._sync(directory)

    def delete(self, key):
        """Remove the file of ``key``; the callers only pass keys they loaded or saved"""
        local = self._local(self._path(key), "read")
        self._unlink(local)
        self._sync(os.path.dirname(local))

    @staticmethod
    def _unlink(path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

    @staticmethod
    def _sync(directory):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


##############
# Huge pages #
##############


def _new_entry(kind, page_kib, needed, pool, now, uuid=None):
    """An entry that has added nothing yet"""
    entry = {
        "format": LEDGER_FORMAT,
        "kind": kind,
        "page_kib": page_kib,
        "needed": needed,
        "added": 0,
        "persistent_before": pool.persistent,
        "target": pool.persistent,
        "pool_at_release": None,
        "state": "starting" if kind == "vm" else "allocating",
        "created": now,
        "updated": now,
    }
    if kind == "vm":
        entry["uuid"] = uuid
    return entry


def _note_problems(ledger, lines):
    for item in ledger.files():
        if item.status != "valid":
            what = "ignoring the %s ledger %s.json: %s" % (item.status, item.key, item.reason)
            lines.error(printable(what))


def _grow_pool(entry, pool, count, io, ledger, enough, failure):
    """
    Add ``count`` fresh pages to the ``pool`` for ``entry``, which is saved
    as "allocating" first. When the kernel gives fewer, compact memory and
    try once more. When ``enough(pool)`` is still not true, give the pages
    back and raise ``failure(got, ran_out)``, or "pool-write-failed" for an
    error. ``got`` fresh pages came, without those that somebody else took
    meanwhile; ``ran_out`` is False when there was memory for the others, but
    too fragmented. Changes ``entry``; the caller saves it with its next
    state.
    """
    size = entry["page_kib"]
    before = entry["persistent_before"]
    # Surplus pages, still in use by a VM that is gone, turn persistent
    # before the kernel allocates any: count from all pages
    target = pool.nr + count
    entry.update(added=target - before, target=target)
    ledger.save(dict(entry, state="allocating"))
    try:
        io.set_persistent(size, target)
        pool = io.read_pool(size)
        if pool.persistent < target:
            io.compact()
            io.set_persistent(size, target)
            pool = io.read_pool(size)
        if pool.persistent >= target and enough(pool):
            return
        # Each page that came lowered MemAvailable by its size. So this tells
        # whether there was memory for all of them before the write, and it
        # sees what other programs took meanwhile.
        missing = max(0, target - pool.persistent)
        ran_out = io.meminfo()["MemAvailable"] < missing * size
        lacking = max(missing, entry["needed"] - pool.available)
        error = failure(max(0, count - lacking), ran_out)
    except OSError as e:
        error = HookError("pool-write-failed", size=size, error=str(e))
    _shrink_back(entry, io, ledger)
    raise error


def _shrink_back(entry, io, ledger):
    """
    Give back what a failed _grow_pool() got. The ledger goes only when the
    pool is back: else it stays "allocating", and the next operation tries
    again, most likely the release that libvirt runs after a failed prepare.
    """
    size, before = entry["page_kib"], entry["persistent_before"]
    reason = "the kernel kept them"
    try:
        io.set_persistent(size, before)
    except OSError as e:
        reason = str(e)
    left = io.read_pool(size).persistent - before
    if left > 0:
        raise HookError("restore-incomplete", left=left, size=size, error=reason)
    ledger.delete(entry_key(entry))


def _release_entry(entry, io, ledger, lines):
    """
    Give the pages of ``entry`` back, once, and delete its ledger; returns
    how many. The "releasing" state is written before the pool is lowered,
    so a run that finds it can tell whether that happened. The pages of
    other ledgers stay, also when somebody changed the pool by hand. After
    HookError "pool-write-failed" the ledger is still there, and the next
    release tries again.

    A VM that starts right now has counted the free pages, perhaps those of
    ``entry`` too. Only what it and others like it do not need goes back; the
    rest stays in the pool, and _hand_over() gives it to their ledgers. An
    interrupted operation has nothing for them: its numbers already leave
    them their pages, and nobody can have counted others since.
    """
    key, size = entry_key(entry), entry["page_kib"]
    pool = io.read_pool(size)
    persistent = pool.persistent
    protected = ledger.protected_pages(size, exclude=key)
    if entry["state"] == "releasing":
        target = max(entry["target"], protected)
        if persistent > target and persistent != entry["pool_at_release"]:
            lines.error("the pool changed since an interrupted release; not freeing any pages")
            target = persistent
    else:
        added = entry["added"]
        if entry["state"] == "allocating":
            # Interrupted: some or all of the pages may never have come
            added = max(0, min(added, persistent - entry["persistent_before"]))
        target = max(persistent - added, protected)
        if persistent > target:
            waiting = ledger.waiting(size, exclude=key) if entry["state"] != "allocating" else []
            keep = 0
            if waiting:
                spare = max(0, pool.available - sum(other["needed"] for other in waiting))
                keep = max(0, persistent - target - spare)
                target += keep
            # This ledger first: no page may ever be in two of them
            releasing = dict(entry, state="releasing", added=persistent - target)
            ledger.save(dict(releasing, pool_at_release=persistent, target=target))
            if keep:
                _hand_over(keep, waiting, ledger, lines)
    if persistent <= target:
        # Nothing is ours, all of it is handed over, or the interrupted
        # release got this far
        ledger.delete(key)
        return 0
    try:
        io.set_persistent(size, target)
    except OSError as e:
        # Nothing changed. "releasing" is right only until somebody else
        # changes the pool, so go back to a state that stays right.
        state = "running" if entry["kind"] == "vm" else "allocated"
        ledger.save(dict(entry, state=state, added=persistent - target))
        raise HookError("pool-write-failed", size=size, error=str(e)) from e
    pool = io.read_pool(size)
    if pool.nr > target:
        lines.info("%d pages are still in use; the kernel frees them later" % (pool.nr - target))
    ledger.delete(key)
    return persistent - target


def _hand_over(pages, waiting, ledger, lines):
    """
    Add ``pages`` that stay in the pool to the ledgers of the VMs that wait
    for them, the entries ``waiting``: to each what it lacks, in this order.
    The first one gets the rest too, which there is when some of the pages
    are still in use; its own release gives them back.
    """
    shares = []
    for entry in waiting:
        lacking = max(0, entry["needed"] - entry["added"])
        shares.append(min(lacking, pages - sum(shares)))
    shares[0] += pages - sum(shares)
    for entry, share in zip(waiting, shares):
        if share:
            ledger.save(dict(entry, added=entry["added"] + share))
            lines.info("left %d huge pages to %s, which is starting" % (share, entry_key(entry)))


def _finish_interrupted(io, ledger, lines, own=None):
    """
    What everything that changes a pool does first, under the lock: undo the
    operations that did not get to their end, but leave that of the key
    ``own`` to the caller. Returns {key: the pages given back, or the
    exception}.

    Anybody may do it: an operation keeps the lock until it is over, so this
    one is. And it cannot wait: the numbers in its ledger fit the pool as it
    left it, and after one more change nobody can tell which pages are whose.
    A failure is only logged; it is no reason to refuse the start of a VM.
    """
    _note_problems(ledger, lines)
    results = {}
    for item in ledger.files():
        key, entry = item.key, item.entry
        if item.status != "valid" or entry["state"] not in _UNFINISHED or key == own:
            continue
        try:
            results[key] = _release_entry(entry, io, ledger, lines)
        except Exception as e:
            results[key] = e
            error = e if isinstance(e, HookError) else "%s: %s" % (type(e).__name__, e)
            what = "cannot finish an interrupted operation of %s: %s" % (key, error)
            lines.error(printable(what))
        else:
            lines.info(
                "finished an interrupted operation of %s; gave back %d huge pages of %d KiB"
                % (key, results[key], entry["page_kib"])
            )
    return results


def _reserve_command(memory_kib, page_kib, default):
    """
    The "bluevm-host hugepages alloc" for the pages of a VM, in whole GiB, as
    in the advice of the check "hugepages-capacity"
    """
    command = "sudo bluevm-host hugepages alloc --gib %d" % pages_needed(memory_kib, 1048576)
    if page_kib != default:
        option = _PAGE_SIZE_OPTIONS.get(page_kib, "%dK" % page_kib)
        command += " --page-size %s" % option
    return command


def _capacity_error(domain, code, numbers, needed, size, mem, command):
    """The HookError for a refusal of capacity()"""
    fields = dict(numbers, name=domain.name, overhead=_size_text(overhead_kib(domain), up=True))
    if code == "host-too-small":
        fields.update(need=_size_text(needed * size, up=True), total=_size_text(mem["MemTotal"]))
        return HookError(code, floor=_size_text(HOST_MIN_KIB), **fields)
    # All that has to be available: the pages, QEMU and what stays with the host
    need = mem["MemAvailable"] - numbers["available_after_kib"] + MIN_AVAILABLE_AFTER_KIB
    fields.update(pages=numbers["shortfall"], need=_size_text(need, up=True))
    fields.update(available=_size_text(mem["MemAvailable"]), command=command)
    return HookError(code, floor=_size_text(MIN_AVAILABLE_AFTER_KIB), **fields)


def prepare_pages(domain, io, ledger, log):
    """
    Add the huge pages that the VM lacks to the pool and record them. A VM
    that is refused changes nothing. Returns ``added``, ``needed`` and
    ``page_kib``.
    """
    default = io.default_page_kib()
    size = domain.page_kib or default
    sizes = io.page_sizes()
    if size is None or not sizes:
        raise HookError("no-huge-pages", name=domain.name)
    if size not in sizes:
        text = ", ".join(str(item) for item in sizes)
        raise HookError("page-size-unsupported", size=size, sizes=text)
    if size != default and not io.hugetlbfs_mounted(size):
        raise HookError("no-hugetlbfs-mount", size=size)
    needed = pages_needed(domain.memory_kib, size)
    overhead = overhead_kib(domain)
    command = _reserve_command(domain.memory_kib, size, default)
    lines = _Lines()

    def check(pool, pending):
        # MemAvailable is read again under the lock: others, and the release
        # of an earlier run of this VM, change it
        mem = io.meminfo()
        numbers = capacity(mem, pool, needed, size, overhead, pending)
        if numbers["refusal"] == "low-memory":
            # The message has only the sum of these
            lines.info(
                "needs %d more huge pages of %d KiB, %s for QEMU and %s for the host"
                % (
                    numbers["shortfall"],
                    size,
                    _size_text(overhead),
                    _size_text(MIN_AVAILABLE_AFTER_KIB),
                )
            )
        if numbers["refusal"]:
            raise _capacity_error(domain, numbers["refusal"], numbers, needed, size, mem, command)
        return numbers["shortfall"]

    def failure(got, ran_out):
        lines.info("got only %d of %d huge pages of %d KiB" % (got, shortfall, size))
        if ran_out:
            return HookError(
                "alloc-no-memory",
                name=domain.name,
                size=size,
                wanted=shortfall,
                got=got,
                command=command,
            )
        return HookError(
            "alloc-failed",
            name=domain.name,
            size=size,
            wanted=shortfall,
            got=got,
            command=command,
        )

    # A host that is too small needs no lock to be told so
    check(Pool(needed, needed, 0, 0, 0), 0)
    try:
        with ledger.lock(LOCK_TIMEOUT_SECONDS):
            _finish_interrupted(io, ledger, lines, own=domain.uuid)
            old = ledger.load(domain.uuid)
            if old is not None:
                freed = _release_entry(old, io, ledger, lines)
                lines.info("an earlier run was never released; gave back %d pages" % freed)
            pool = io.read_pool(size)
            pending = ledger.pending_need(size, exclude=domain.uuid)
            shortfall = check(pool, pending)
            entry = _new_entry("vm", size, needed, pool, ledger.boottime(), domain.uuid)
            if shortfall:
                # The free pages must hold this VM. The ``pending`` ones may
                # be gone by then: the kernel needs seconds for the new ones,
                # and a VM that waited for its pages can take them meanwhile.
                _grow_pool(
                    entry, pool, shortfall, io, ledger, lambda p: p.available >= needed, failure
                )
            ledger.save(entry)
        lines.info(
            "got %d huge pages of %d KiB (%s); added %d to the pool"
            % (needed, size, _size_text(needed * size), entry["added"])
        )
    finally:
        lines.flush(log)
    return {"added": entry["added"], "needed": needed, "page_kib": size}


def mark_started(uuid, ledger, log):
    """
    Record that the VM runs, so its pages no longer count as waited for.
    HookError "lock-timeout" when the lock stays taken: libvirt holds the
    lock of the VM meanwhile, so this waits only a little. The ledger then
    stays "starting" until it is too old to count.
    """
    lines = _Lines()
    try:
        if ledger.read(uuid) is None:
            lines.info("started without huge pages of blueVM")
            return
        with ledger.lock(STARTED_LOCK_TIMEOUT_SECONDS):
            _note_problems(ledger, lines)
            entry = ledger.load(uuid)
            if entry is not None and entry["state"] == "starting":
                ledger.save(dict(entry, state="running"))
        if entry is not None:
            lines.info(
                "started with %d huge pages of %d KiB" % (entry["needed"], entry["page_kib"])
            )
    finally:
        lines.flush(log)


def _release_locked(key, io, ledger, lines):
    """_release_entry() for the ledger of ``key``, if it has one"""
    entry = ledger.load(key)
    if entry is None:
        return {"freed": 0}
    freed = _release_entry(entry, io, ledger, lines)
    lines.info("gave back %d huge pages of %d KiB" % (freed, entry["page_kib"]))
    return {"freed": freed, "page_kib": entry["page_kib"]}


def release_pages(key, io, ledger, log):
    """
    Give back the pages that prepare_pages() added for the VM with the UUID
    ``key`` and those that the release of another VM handed over to it.
    Without a ledger there are none, as after a failed prepare. Returns
    ``freed`` and, with a ledger, ``page_kib``.
    """
    lines = _Lines()
    try:
        if ledger.read(key) is None:
            lines.info("no huge pages to give back")
            return {"freed": 0}
        with ledger.lock(LOCK_TIMEOUT_SECONDS):
            _finish_interrupted(io, ledger, lines, own=key)
            return _release_locked(key, io, ledger, lines)
    finally:
        lines.flush(log)


def alloc_manual(io, ledger, page_kib, pages, log, recount=None, check_cancel=None):
    """
    "bluevm-host hugepages alloc": reserve ``pages`` more huge pages until
    free_manual() or a restart. The caller checks the memory first
    (capacity()). HookError "manual-exists" when some are reserved already,
    "manual-alloc-failed" or "manual-alloc-no-memory" when the kernel has too
    few; nothing changed then. ``check_cancel()`` can end the wait for the
    lock, see Ledger.lock().

    A VM can take the memory while this waits for the lock. ``recount()`` is
    called under the lock, before the first write for this reservation: it
    returns the number to reserve in place of ``pages``, or raises to stop.
    """
    if pages <= 0:
        raise ValueError("no pages to reserve: %r" % pages)
    key = manual_key(page_kib)

    def failure(got, ran_out):
        if ran_out:
            return HookError("manual-alloc-no-memory", size=page_kib, wanted=pages, got=got)
        return HookError("manual-alloc-failed", size=page_kib, wanted=pages, got=got)

    lines = _Lines()
    try:
        with ledger.lock(LOCK_TIMEOUT_SECONDS, check_cancel):
            _finish_interrupted(io, ledger, lines, own=key)
            old = ledger.load(key)
            if old is not None:
                raise HookError("manual-exists", pages=old["added"], size=page_kib)
            if recount is not None:
                pages = recount()
            pool = io.read_pool(page_kib)
            entry = _new_entry("manual", page_kib, pages, pool, ledger.boottime())
            _grow_pool(entry, pool, pages, io, ledger, lambda _pool: True, failure)
            ledger.save(dict(entry, state="allocated"))
        lines.info("reserved %d huge pages of %d KiB" % (pages, page_kib))
    finally:
        lines.flush(log)
    return {"added": entry["added"], "page_kib": page_kib}


def free_manual(io, ledger, page_kib, log, check_cancel=None):
    """
    "bluevm-host hugepages free": give back what alloc_manual() reserved,
    never pages of a VM or pages that were there before. HookError
    "vm-starting" while a VM starts that may count on them; checked under
    the lock, because it can start after the caller looked. ``check_cancel``
    is that of alloc_manual().
    """
    key = manual_key(page_kib)
    lines = _Lines()
    try:
        with ledger.lock(LOCK_TIMEOUT_SECONDS, check_cancel):
            # Before the check: a VM whose "prepare" died does not start
            _finish_interrupted(io, ledger, lines, own=key)
            if ledger.pending_need(page_kib):
                raise HookError("vm-starting", size=page_kib)
            return _release_locked(key, io, ledger, lines)
    finally:
        lines.flush(log)


def release_stale(io, ledger, candidates, log, check_cancel=None):
    """
    "bluevm-host hugepages free --stale": release the ledgers of VMs that no
    longer run. ``candidates`` are the "vm" entries that the caller read
    before it asked libvirt, without those of running VMs. Under the lock an
    entry that is not the same any more is left alone. So is every entry of a
    page size while a VM with such pages is starting, for the reason of
    free_manual(): its "prepare" may have counted these free pages.
    Interrupted operations are finished whatever their age, candidates or
    not. Returns a dict for each candidate, in any order: ``key``, ``freed``
    and ``kept`` ("changed", "starting" or None). The first candidate that
    cannot be finished or released ends it, and the HookError has the dicts so
    far as ``results``; failures of other ledgers are only logged.
    ``check_cancel`` is that of alloc_manual().
    """
    results = []
    lines = _Lines()
    try:
        with ledger.lock(LOCK_TIMEOUT_SECONDS, check_cancel):
            finished = _finish_interrupted(io, ledger, lines)
            # First what is over already, in case one of the others fails
            over = {key for key, freed in finished.items() if not isinstance(freed, Exception)}
            for candidate in sorted(candidates, key=lambda item: entry_key(item) not in over):
                key = entry_key(candidate)
                result = {"key": key, "freed": 0, "kept": None}
                if key in over:
                    result["freed"] = finished[key]
                elif key in finished:
                    raise finished[key]
                elif candidate["kind"] != "vm" or ledger.load(key) != candidate:
                    result["kept"] = "changed"
                elif ledger.pending_need(candidate["page_kib"]):
                    result["kept"] = "starting"
                else:
                    result["freed"] = _release_entry(candidate, io, ledger, lines)
                    lines.info("%s: gave back %d huge pages" % (key, result["freed"]))
                results.append(result)
    except HookError as e:
        e.results = results
        raise
    finally:
        lines.flush(log)
    return results


############
# The hook #
############


def self_test(io, out):
    """
    "--self-test": one JSON line that shows that the hook runs here and what
    it would protect. Only reads. ``out`` is None for the real stdout.
    """
    inventory = host_inventory(io)
    result = {
        "hook_format": HOOK_FORMAT,
        "python": "%d.%d.%d" % sys.version_info[:3],
        "page_sizes_kib": io.page_sizes(),
        "default_page_kib": io.default_page_kib(),
        "inventory": {
            "storage_pci": sorted(inventory.storage_pci),
            "input_pci": sorted(inventory.input_pci),
            "keyboards": len(inventory.keyboards),
            "errors": inventory.errors,
        },
    }
    out = sys.__stdout__ if out is None else out
    out.write(json.dumps(result, sort_keys=True) + "\n")
    out.flush()
    return 0


def _drain(stdin):
    """
    (the domain XML, True when that is all of it). Reads to the end, so
    libvirt never writes to a closed pipe, and keeps MAX_XML_BYTES.
    """
    chunks, room, complete = [], MAX_XML_BYTES, True
    try:
        while stdin is not None:
            chunk = stdin.read(_READ_BYTES)
            if not chunk:
                break
            complete = complete and len(chunk) <= room
            chunks.append(chunk[:room])
            room -= len(chunks[-1])
    except (OSError, ValueError):
        complete = False
    return b"".join(chunks), complete


def _prepare(data, io, ledger, lines):
    """Check the VM and add its pages; returns the HookErrors that refuse it"""
    domain = parse_domain(data)
    for what, origin in domain.unchecked:
        lines.info(printable("not checked: %s (%s)" % (what, origin)))
    functions = {bdf: io.pci_function(bdf) for bdf, _origin, _managed in domain.pci_hostdevs}
    errors = guard_domain(domain, host_inventory(io), functions, classify_sources(domain, io))
    if errors:
        return errors
    if domain.uses_hugepages:
        prepare_pages(domain, io, ledger, lines)
    else:
        lines.info("the VM uses no huge pages")
    return []


def _handle(operation, data, io, ledger, lines):
    """Run a handled operation of a blueVM domain; returns its HookErrors"""
    io = PoolIO() if io is None else io
    ledger = Ledger() if ledger is None else ledger
    if operation == "prepare":
        return _prepare(data, io, ledger, lines)
    # Only the UUID counts from here on: whatever else the XML of a running
    # VM holds, its pages must come back
    _root, uuid = _domain_root(data)
    if operation == "started":
        mark_started(uuid, ledger, lines)
    else:
        release_pages(uuid, io, ledger, lines)
    return []


def run_hook(argv, stdin, io=None, ledger=None, log=None):
    """
    One run of the hook. ``argv`` is [program, VM name, operation,
    sub-operation, ...] and ``stdin`` the binary stream with the domain XML.
    Returns the exit status: 1 only for a blueVM domain at "prepare", which
    stops the start; the reason goes to stderr, where libvirt picks it up.
    """
    if argv[1:] == ["--self-test"]:
        return self_test(PoolIO() if io is None else io, None)
    if len(argv) < 4:
        return 0
    name, operation, sub_operation = argv[1:4]
    data, complete = _drain(stdin)
    if (operation, sub_operation) not in HANDLED:
        return 0
    if BLUEVM_XMLNS.encode("ascii") not in data:
        return 0
    marker = find_marker(data)
    if marker is False:
        return 0
    name = printable(name)
    lines = _Lines("%s %s: " % (operation, name))
    errors = []
    try:
        log = SyslogLog() if log is None else log
        if marker is None:
            lines.info("cannot tell whether %s is a blueVM domain; not handled" % name)
        elif not complete:
            error = "it is not complete, or longer than %d bytes" % MAX_XML_BYTES
            raise HookError("bad-xml", error=error)
        else:
            errors = _handle(operation, data, io, ledger, lines)
    except HookError as e:
        errors = [e]
    except Exception as e:
        errors = [HookError("internal", error="%s: %s" % (type(e).__name__, e))]
    for error in errors:
        lines.error("%s (%s)" % (error.message(), error.code))
    lines.flush(log)
    if not errors or marker is None or operation != "prepare":
        return 0
    print("blueVM hook: %s" % errors[0].message(), file=sys.stderr)
    return 1


def main():
    # Whatever prints by mistake must not reach libvirt as the new XML of a
    # VM; self_test() writes to the real stdout
    sys.stdout = sys.stderr
    return run_hook(sys.argv, None if sys.stdin is None else sys.stdin.buffer)


if __name__ == "__main__":
    sys.exit(main())
