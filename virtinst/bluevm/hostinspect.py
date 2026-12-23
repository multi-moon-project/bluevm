# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Read-only inspection of the host for bluevm-host.

Every function reads host files through a HostFS, or runs a read-only
command through env.runner, and returns plain values or a snapshot class.
Nothing here changes the host, and nothing decides what to change: that is
the job of the planners, which take these snapshots.

Functions that take ``env`` use what only root can read when the run is
privileged. Without root they leave those fields None and say so; they read
root-only paths with the strict HostFS methods only (section 3.9). A value
from sysfs, procfs or a tool that does not have the expected form is
skipped and logged, never passed on (section 10).

docs/rancangan/FASE4-BLUEVM-HOST.md, section 4.1, has the design.
"""

import fnmatch
import itertools
import os
import re
import shlex
import stat

from ..logger import log
from . import hostcheck
from . import hostrun
from .detect import PCIAddress, PCIDeviceInfo
from .hostrun import printable

BACKEND_GRUBBY_BLS = "grubby-bls"
# Why bluevm-host cannot change the boot configuration, in the order in
# which BootSnapshot.reasons lists them; the first one is its backend
REASON_OSTREE = "ostree"
REASON_SDUBBY = "sdubby"
REASON_UKI = "uki"
REASON_KERNELOPTS = "kernelopts"
REASON_NO_BLS = "no-bls"
REASON_NO_GRUBBY = "no-grubby"
REASON_NOT_RPM = "not-rpm"
REASON_NO_ENTRIES = "no-boot-entries"
BACKEND_REASONS = (
    REASON_OSTREE,
    REASON_SDUBBY,
    REASON_UKI,
    REASON_KERNELOPTS,
    REASON_NO_BLS,
    REASON_NO_GRUBBY,
    REASON_NOT_RPM,
    REASON_NO_ENTRIES,
)

# The packages that blueVM needs from the distribution
LIBVIRT_PACKAGES = (
    "libvirt-daemon-kvm",
    "libvirt-daemon-config-network",
    "edk2-ovmf",
    "swtpm-tools",
)

# Programs that work on boot files also outside an rpm transaction, the
# commands of the package managers, and their services that D-Bus starts and
# that may stay resident while idle. The kernel cuts comm to 15 characters,
# so dnf5daemon-server has two names.
BOOT_FILE_PROGRAMS = frozenset(["dracut", "grubby", "kernel-install"])
PACKAGE_COMMANDS = frozenset(["dnf", "dnf5", "dnf-3", "rpm", "yum"])
PACKAGE_DAEMONS = frozenset(["packagekitd", "dnf5daemon-serv", "dnf5daemon-server"])

# The keys of the kernel arguments that bluevm-host changes with grubby
IOMMU_KEYS = frozenset(["amd_iommu", "intel_iommu", "iommu"])

# The domain that runs the qemu hook, and the label of the hook file
VIRTQEMUD_TYPE = "virtqemud_t"
VIRTQEMUD_CONTEXT = "system_u:system_r:virtqemud_t:s0"
HOOK_CONTEXT = "system_u:object_r:virt_hook_t:s0"

# The forms of the values that end up in paths, files and command lines
# (section 10)
_KVER_RE = re.compile(r"(?!-)[0-9A-Za-z._+~^-]{1,128}")
MODULE_RE = re.compile(r"[a-z0-9_-]{1,64}")
MODALIAS_RE = re.compile(r"pci:[0-9A-Za-z*]+")
_PCI_ID_RE = re.compile(r"0x([0-9a-f]{4})")
_PCI_CLASS_RE = re.compile(r"0x([0-9a-f]{6})")
_NUMBER_RE = re.compile(r"[0-9]+")
# "[D]": codespell takes the plain name for a typo
_DRM_NODE_RE = re.compile(r"(?:card|render[D])[0-9]+")
_CONNECTOR_RE = re.compile(r"(card[0-9]+)-([0-9A-Za-z-]+)")

# grubby --info prints 'index=0' and 'kernel="..."' lines; a value may hold
# quotes of its own
_GRUBBY_INDEX_RE = re.compile(r"index=([0-9]{1,6})")
_GRUBBY_FIELD_RE = re.compile(r'(kernel|args|root|initrd|title|id)="(.*)"')
_GRUBBY_ANSWER_RE = re.compile(r"[0-9]{1,6}")
_LIBVIRT_VERSION_RE = re.compile(r"\(libvirt\) ([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})")
_LOCKDOWN_RE = re.compile(r"\[([a-z]+)\]")
# The one form of this line that grubby changes without damage: it takes the
# value from a shell and writes it back between double quotes as it is
_PLAIN_GRUB_ARGS_RE = re.compile(r"""GRUB_CMDLINE_LINUX=(?:"([^"\\$`&]*)"|'([^'"\\$`&]*)')[ \t]*""")
# The name of the variable, but not a reference to its value
_GRUB_ARGS_NAME_RE = re.compile(r"(?<![\w${])GRUB_CMDLINE_LINUX(?!\w)")
# Where a shell splits a value; it does not look at the quotes inside
_SHELL_WORD_RE = re.compile(r"[^ \t\n]+")
# A first word that "echo", which grubby hands the arguments to, takes for
# its own option and drops
_ECHO_OPTION_RE = re.compile(r"-[neE]+")

_GRUB_DEFAULTS = "/etc/default/grub"
_ETC_CMDLINE = "/etc/kernel/cmdline"
_ACPI_TABLES = "/sys/firmware/acpi/tables/"
_IOMMU_GROUPS = "/sys/kernel/iommu_groups"
_PCI_DEVICES = "/sys/bus/pci/devices"
_DRM_CLASS = "/sys/class/drm"
_BLS_ENTRIES = "/boot/loader/entries"
_UKI_DIR = "/boot/efi/EFI/Linux"
_KERNEL_PREFIX = "vmlinuz-"
_RESCUE_PREFIX = "0-rescue-"

# The x86 boot protocol (Documentation/arch/x86/boot.rst of Linux): a magic
# number, and a u16 that says where the text with the version starts, counted
# from the second sector. The text can end behind the u16's range.
_BOOT_MAGIC = b"HdrS"
_BOOT_MAGIC_AT = 0x202
_VERSION_FIELD_AT = 0x20E
_SECOND_SECTOR = 0x200
_VERSION_BYTES = 256
_KERNEL_HEAD_BYTES = _SECOND_SECTOR + 0xFFFF + _VERSION_BYTES
_SECURE_BOOT_VARIABLE = "/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
_CONTAINER_MARKERS = (
    "/run/.containerenv",
    "/run/.toolboxenv",
    "/.dockerenv",
    "/run/systemd/container",
)
_INIT_ENVIRON = "/proc/1/environ"
# What the kernel command line and the shell split at; str.split() would
# also split at spaces that are not ASCII
_SPACES = " \t\n\r\x0b\x0c"
# What stands for a byte that errors="replace" could not decode
_NOT_UTF8 = "\ufffd"

# A command that cannot give an answer: missing, not trusted, failed, timed
# out or not startable
_COMMAND_ERRORS = (hostrun.CommandError, hostrun.ToolMissing, OSError)


###########
# Helpers #
###########


def _skipped(source, value):
    """Report a host value that does not have the expected form"""
    log.warning("Ignoring the unexpected value '%s' of %s", printable(value), source)


def valid_kver(kver):
    """True for a kernel version that may go into paths and command lines"""
    return bool(_KVER_RE.fullmatch(kver)) and kver not in (".", "..")


def _query(env, tool, *args):
    """
    The CommandResult of a read-only call of ``tool``, whatever its exit
    status, or None when it cannot run
    """
    try:
        return env.runner.run([hostrun.resolve_tool(env, tool)] + list(args), check=False)
    except _COMMAND_ERRORS as e:
        log.debug("No answer from %s: %s", tool, e)
        return None


def _pids(hostfs):
    return sorted(int(name) for name in hostfs.listdir("/proc") if _NUMBER_RE.fullmatch(name))


def _comm(hostfs, pid):
    return hostfs.read_text("/proc/%d/comm" % pid)


#################
# CPU and IOMMU #
#################


def cpu_vendor(hostfs):
    """ "amd", "intel" or "other", from /proc/cpuinfo"""
    return hostcheck.parse_cpu_vendor(hostfs.read_text("/proc/cpuinfo"))


class IOMMUState:
    """
    The IOMMU as sysfs shows it.

    vendor: the CPU vendor, "amd", "intel" or "other".
    firmware_table: the ACPI table that announces the IOMMU of that vendor,
    "IVRS" or "DMAR"; for "other" the one that exists, or None.
    table_present: True when the firmware has that table.
    group_count: the number of IOMMU groups; 0 means that the IOMMU is off.
    domain_types: {default domain type: number of groups}, for example
    {"DMA-FQ": 11}.
    units: the IOMMUs that the kernel drives, for example ["ivhd0"].
    remaps_interrupts: False means that VFIO refuses every device; None when
    /proc/interrupts does not tell.
    """

    __slots__ = (
        "vendor",
        "firmware_table",
        "table_present",
        "group_count",
        "domain_types",
        "units",
        "remaps_interrupts",
    )

    def __init__(
        self,
        vendor,
        firmware_table,
        table_present,
        group_count,
        domain_types,
        units,
        remaps_interrupts=None,
    ):
        self.vendor = vendor
        self.firmware_table = firmware_table
        self.table_present = table_present
        self.group_count = group_count
        self.domain_types = domain_types
        self.units = units
        self.remaps_interrupts = remaps_interrupts


def iommu_state(hostfs):
    """The IOMMUState of the host"""
    vendor = cpu_vendor(hostfs)
    # Only root can read the tables, but anyone can see that they exist
    present = [name for name in ("IVRS", "DMAR") if hostfs.exists(_ACPI_TABLES + name)]
    table = {"amd": "IVRS", "intel": "DMAR"}.get(vendor)
    if table is None and present:
        table = present[0]
    groups = [name for name in hostfs.listdir(_IOMMU_GROUPS) if _NUMBER_RE.fullmatch(name)]
    domain_types = {}
    for group in groups:
        # Kernels before 5.11 have no type file
        dtype = hostfs.read_text("%s/%s/type" % (_IOMMU_GROUPS, group))
        if dtype:
            domain_types[dtype] = domain_types.get(dtype, 0) + 1
    return IOMMUState(
        vendor,
        table,
        table in present,
        len(groups),
        dict(sorted(domain_types.items())),
        hostfs.listdir("/sys/class/iommu"),
        hostcheck.parse_interrupt_remapping(hostfs.read_text("/proc/interrupts")),
    )


#######################
# Kernel command line #
#######################


def _split_cmdline(text):
    """The arguments of a kernel command line as they are written, quotes included"""
    args = []
    arg = None
    quoted = False
    for char in text or "":
        if char in _SPACES and not quoted:
            if arg is not None:
                args.append(arg)
            arg = None
            continue
        if char == '"':
            quoted = not quoted
        arg = (arg or "") + char
    if arg is not None:
        args.append(arg)
    return args


def parse_cmdline(text):
    """
    The arguments of a kernel command line, split like the kernel does:
    double quotes keep spaces together, and the quotes around a value or
    around a whole argument are not part of it. 'a="b c" d' gives
    ["a=b c", "d"].
    """
    return [_unquoted(arg) for arg in _split_cmdline(text)]


def _unquoted(arg):
    """``arg`` without the quotes that next_arg() of the kernel drops"""
    if arg.startswith('"'):
        return arg[1:-1] if arg.endswith('"') and len(arg) > 1 else arg[1:]
    key, sep, value = arg.partition("=")
    if value.startswith('"'):
        value = value[1:-1] if value.endswith('"') and len(value) > 1 else value[1:]
    return key + sep + value


def kernel_cmdline(hostfs):
    """The arguments that the running kernel was started with"""
    return parse_cmdline(hostfs.read_text("/proc/cmdline"))


def etc_cmdline(hostfs):
    """The arguments in /etc/kernel/cmdline, or None when it does not exist"""
    text = hostfs.read_text(_ETC_CMDLINE)
    return None if text is None else parse_cmdline(text)


def _shell_variables(hostfs, hostpath):
    """
    {name: value} of the assignments in a file of shell variables, quotes
    removed and nothing expanded; None when the file is missing or a shell
    could not read it either
    """
    text = hostfs.read_text(hostpath)
    if text is None:
        return None
    try:
        words = shlex.split(text.replace("\\\n", ""), comments=True)
    except ValueError as e:
        log.warning("Could not parse %s: %s", hostpath, e)
        return None
    variables = {}
    for word in words:
        name, sep, value = word.partition("=")
        if name.endswith("+"):
            # NAME+=value appends
            name = name[:-1]
            value = variables.get(name, "") + value
        if sep:
            variables[name] = value
    return variables


def _grub_defaults(hostfs):
    """The variables of /etc/default/grub, or None, and its GRUB_CMDLINE_LINUX arguments"""
    variables = _shell_variables(hostfs, _GRUB_DEFAULTS)
    if variables is None:
        return None, None
    return variables, parse_cmdline(variables.get("GRUB_CMDLINE_LINUX"))


def grub_cmdline(hostfs):
    """
    The arguments of GRUB_CMDLINE_LINUX in /etc/default/grub, [] when the
    file does not set it, or None without a readable file
    """
    return _grub_defaults(hostfs)[1]


def mkconfig_cmdline(hostfs):
    """
    The arguments in /etc/default/grub that grub2-mkconfig writes into every
    boot entry: those of GRUB_CMDLINE_LINUX, and those of
    GRUB_CMDLINE_LINUX_DEFAULT, which grubby never changes
    """
    variables = _grub_defaults(hostfs)[0] or {}
    names = ("GRUB_CMDLINE_LINUX", "GRUB_CMDLINE_LINUX_DEFAULT")
    return [arg for name in names for arg in parse_cmdline(variables.get(name))]


class FileProblem:
    """
    Why grubby must not change a file as it is: a stable code, and
    translated sentences that say what is wrong and how to repair it.
    """

    __slots__ = ("code", "message", "advice")

    def __init__(self, code, message, advice):
        self.code = code
        self.message = message
        self.advice = advice

    def __repr__(self):
        return "<FileProblem %s>" % self.code


def link_problem(hostfs, code, hostpath):
    """The FileProblem of a symbolic link at ``hostpath``, or None"""
    try:
        if not stat.S_ISLNK(hostfs.lstat(hostpath).st_mode):
            return None
    except OSError:
        return None
    message = _("%(path)s is a symbolic link, and bluevm-host changes only regular files.") % {
        "path": printable(hostpath)
    }
    advice = _("Replace the link %(path)s with a copy of the file.") % {"path": printable(hostpath)}
    return FileProblem(code, message, advice)


def _raw_lines(hostfs, hostpath):
    """The lines of a file as they are, [] when it cannot be read"""
    try:
        text = hostfs.read_bytes(hostpath).decode("utf-8", errors="replace")
    except OSError:
        return []
    return text.split("\n")


def _plain_grub_args(lines):
    """
    The value of GRUB_CMDLINE_LINUX when one plain line sets it and no other
    line names the variable, else None
    """
    named = [
        number
        for number, line in enumerate(lines)
        if _GRUB_ARGS_NAME_RE.search(line) and not line.lstrip().startswith("#")
    ]
    if len(named) != 1 or (named[0] and lines[named[0] - 1].endswith("\\")):
        return None
    match = _PLAIN_GRUB_ARGS_RE.fullmatch(lines[named[0]])
    return None if match is None else (match.group(1) or match.group(2) or "")


def _may_expand(word, names):
    """
    True when a shell in the directory that has ``names`` may replace
    ``word`` by the names that match it. Only the first part of a path is
    compared, and "[" counts as "*", so this can be too careful.
    """
    if not set(word) & set("*?["):
        return False
    first, bracket, _rest = word.lstrip("/").partition("/")[0].partition("[")
    pattern = first + "*" if bracket else first
    return any(fnmatch.fnmatchcase(name, pattern) for name in names)


def _damaged_args(hostfs, text, lost):
    """The arguments in ``text`` that damaged_args_problem() is about"""
    names = [".", "..", *hostfs.listdir("/")]
    args = _split_cmdline(text)
    # The change can take the arguments of the IOMMU before them away
    first = [arg for arg in args if arg.partition("=")[0] not in IOMMU_KEYS]
    damaged = list(itertools.takewhile(_ECHO_OPTION_RE.fullmatch, first))
    for arg in args:
        words = _SHELL_WORD_RE.findall(arg)
        if (
            set(arg) & set(lost)
            or arg.count('"') % 2
            or " ".join(words) != arg
            or any(_may_expand(word, names) for word in words)
            or any(word.partition("=")[0] in IOMMU_KEYS for word in words[1:])
        ):
            damaged.append(arg)
    return damaged


def damaged_args_problem(hostfs, code, hostpath, lines, lost=""):
    """
    The FileProblem of the arguments that grubby changes whatever it has to
    do, or None: those with a character of ``lost``, and those with a word
    that its shell, which runs in /, takes for a pattern. It does not look
    at quotes: it puts one space between the words of a value, takes each of
    them for an argument, and adds its own ones behind a quote that is still
    open. A -n, -e or -E that comes first is lost. ``lines``: {the name of a
    place in ``hostpath``: its arguments as they are written there}.
    """
    parts = []
    for place, text in lines.items():
        damaged = _damaged_args(hostfs, text, lost)
        if damaged:
            parts.append("%s: %s" % (printable(place), printable(" ".join(damaged))))
    if not parts:
        return None
    message = _(
        "grubby would damage these kernel parameters, because it reads them like a shell: "
        "%(parameters)s"
    ) % {"parameters": "; ".join(parts)}
    advice = _(
        "Take them out of %(path)s, or change the kernel parameters there with an editor."
    ) % {"path": hostpath}
    return FileProblem(code, message, advice)


def write_cmdline_advice():
    """How to write an /etc/kernel/cmdline that the next kernel starts with"""
    return _(
        "Write one line into %(path)s with the parameters of the running system: those in "
        "/proc/cmdline without BOOT_IMAGE= and initrd=."
    ) % {"path": _ETC_CMDLINE}


def _unreadable_problem():
    message = _(
        "A shell cannot read %(path)s, for example because a quotation mark is missing."
    ) % {"path": _GRUB_DEFAULTS}
    return FileProblem(
        "grub-default-format", message, _("Repair %(path)s.") % {"path": _GRUB_DEFAULTS}
    )


def _defaults_problem(hostfs):
    """The FileProblem of /etc/default/grub, or None"""
    code = "grub-default-format"
    args = grub_cmdline(hostfs)
    if args is None and hostfs.exists(_GRUB_DEFAULTS):
        return _unreadable_problem()
    link = link_problem(hostfs, code, _GRUB_DEFAULTS)
    if link or not args:
        # grubby leaves an empty value alone, however it is written
        return link
    plain = _plain_grub_args(_raw_lines(hostfs, _GRUB_DEFAULTS))
    if parse_cmdline(plain) == args:
        # sed replaces the line only up to a byte that is not UTF-8
        lines = {"GRUB_CMDLINE_LINUX": plain}
        return damaged_args_problem(hostfs, code, _GRUB_DEFAULTS, lines, lost=_NOT_UTF8)
    message = _(
        "GRUB_CMDLINE_LINUX in %(path)s is not one plain line with a quoted value, and "
        "grubby would damage it."
    ) % {"path": _GRUB_DEFAULTS}
    advice = _(
        'Write it in %(path)s as one line, GRUB_CMDLINE_LINUX="...", without the characters '
        '" \\ $ ` and & between the quotes, and name the variable in no other line.'
    ) % {"path": _GRUB_DEFAULTS}
    return FileProblem(code, message, advice)


def _etc_cmdline_problem(hostfs):
    """The FileProblem of /etc/kernel/cmdline, or None"""
    code = "kernel-cmdline-format"
    args = etc_cmdline(hostfs)
    link = link_problem(hostfs, code, _ETC_CMDLINE)
    if link or args is None:
        return link
    if not any(arg.startswith("root=") for arg in args):
        message = _(
            "%(path)s has no root= parameter. The next installed kernel takes its parameters "
            "from this file and would not start."
        ) % {"path": _ETC_CMDLINE}
        return FileProblem(code, message, write_cmdline_advice())
    line, *others = _raw_lines(hostfs, _ETC_CMDLINE) or [""]
    if any(other.strip() for other in others):
        message = _(
            "%(path)s has more than one line, and grubby would keep only the first one."
        ) % {"path": _ETC_CMDLINE}
        advice = _("Write all parameters of %(path)s into its first line.") % {"path": _ETC_CMDLINE}
        return FileProblem(code, message, advice)
    # The read of the shell drops a backslash
    return damaged_args_problem(hostfs, code, _ETC_CMDLINE, {_ETC_CMDLINE: line}, lost="\\")


def cmdline_problems(hostfs):
    """
    The FileProblems of /etc/default/grub and /etc/kernel/cmdline. grubby
    exits 0 when it breaks one of them, and it keeps no copy.
    """
    found = (_defaults_problem(hostfs), _etc_cmdline_problem(hostfs))
    return [problem for problem in found if problem is not None]


######################
# Boot configuration #
######################


class BootEntry:
    """
    A boot entry as "grubby --info" prints it. args holds every argument,
    also root=, which grubby prints on a line of its own. A field that
    grubby did not print is None. initrd is the whole value and can hold a
    second word such as $tuned_initrd.
    """

    __slots__ = ("index", "kernel", "args", "initrd", "title", "entry_id")

    def __init__(self, index, kernel, args, initrd, title, entry_id):
        self.index = index
        self.kernel = kernel
        self.args = args
        self.initrd = initrd
        self.title = title
        self.entry_id = entry_id

    def __repr__(self):
        return "<BootEntry %s %s>" % (self.index, self.kernel)


class RescueEntry:
    """
    The rescue kernel: its path, whether its own initramfs image exists,
    the id of the boot entry that starts it (None when no entry does, or
    without root), and the version of the kernel that it is a copy of (None
    when its header does not say). ``modules_exist`` tells whether that
    kernel is still installed.
    """

    __slots__ = ("kernel", "image_exists", "entry_id", "kver", "modules_exist")

    def __init__(self, kernel, image_exists, entry_id, kver=None, modules_exist=False):
        self.kernel = kernel
        self.image_exists = image_exists
        self.entry_id = entry_id
        self.kver = kver
        self.modules_exist = modules_exist

    @property
    def starts(self):
        """
        True when the entry can start the computer. Its image holds the
        drivers for the disk only: without the modules of its kernel
        /boot/efi cannot be mounted, and Fedora ends in emergency mode with a
        locked root account.
        """
        return self.image_exists and self.modules_exist


class KernelImage:
    """
    An installed kernel: its version, the path of its initramfs image,
    whether that image exists, and its size in bytes (None without it)
    """

    __slots__ = ("kver", "image", "image_exists", "size")

    def __init__(self, kver, image, image_exists, size):
        self.kver = kver
        self.image = image
        self.image_exists = image_exists
        self.size = size

    def __repr__(self):
        return "<KernelImage %s size=%s>" % (self.kver, self.size)


class BootSnapshot:
    """
    How this host boots, and whether bluevm-host can change it.

    backend: BACKEND_GRUBBY_BLS when it can, else the first of reasons.
    reasons: the BACKEND_REASONS codes that apply; check "boot-backend"
    shows them.
    entries: list of BootEntry in the order of grubby, or None when they
    could not be read. grubby sorts them by file name, so the first one
    need not be the newest kernel.
    default_index: the index of the entry that GRUB starts by itself; it
    names one of entries. None when it is not known.
    default_error: why default_index is None, for messages: "needs root",
    the grubby call that failed with its error text, that the saved default
    names no entry, that GRUB_DEFAULT is not "saved" or its file cannot be
    read, or that grubby is missing or was not run on this boot setup. None
    when default_index is set. It says nothing about the backend.
    default_advice: how the user repairs /etc/default/grub when that file is
    why default_index is None, for messages, because no call of grubby shows
    that. Else None.
    etc_kernel_cmdline: the arguments in /etc/kernel/cmdline, or None
    without that file.
    grub_cmdline_linux: the arguments of GRUB_CMDLINE_LINUX, or None
    without a readable /etc/default/grub.
    kernels: installed_kernels().
    rescue: RescueEntry or None.
    uki: True when unified kernel images are installed, False when not,
    None when that could not be determined.
    notes: translated sentences that say what could not be checked, and
    that GRUB_SAVEDEFAULT=true lets the default entry change.
    complete: False when something could not be checked, so that a reason
    may be missing.
    """

    __slots__ = (
        "backend",
        "reasons",
        "entries",
        "default_index",
        "etc_kernel_cmdline",
        "grub_cmdline_linux",
        "kernels",
        "rescue",
        "uki",
        "default_error",
        "notes",
        "complete",
        "default_advice",
    )

    def __init__(
        self,
        backend,
        reasons,
        entries,
        default_index,
        etc_kernel_cmdline,
        grub_cmdline_linux,
        kernels,
        rescue,
        uki,
        default_error=None,
        notes=(),
        complete=True,
        default_advice=None,
    ):
        self.backend = backend
        self.reasons = list(reasons)
        self.entries = entries
        self.default_index = default_index
        self.etc_kernel_cmdline = etc_kernel_cmdline
        self.grub_cmdline_linux = grub_cmdline_linux
        self.kernels = kernels
        self.rescue = rescue
        self.uki = uki
        self.default_error = default_error
        self.notes = list(notes)
        self.complete = complete
        self.default_advice = default_advice

    def __repr__(self):
        return "<BootSnapshot %s default=%s>" % (self.backend, self.default_index)


def unreadable_defaults(boot):
    """
    The FileProblem of an /etc/default/grub that a shell cannot read when it
    is the only reason of the BootSnapshot ``boot``, else None: a repair is
    all that is missing then
    """
    if boot.reasons != [REASON_NO_BLS] or boot.grub_cmdline_linux is not None:
        return None
    return _unreadable_problem()


def parse_grubby_info(text):
    """The list of BootEntry in the output of "grubby --info=ALL" """
    found = []
    for line in (text or "").split("\n"):
        index = _GRUBBY_INDEX_RE.fullmatch(line)
        field = _GRUBBY_FIELD_RE.fullmatch(line)
        if index:
            found.append((int(index.group(1)), {}))
        elif field and found:
            found[-1][1].setdefault(field.group(1), field.group(2))
        elif line.strip():
            log.debug("Ignoring a line of grubby --info: %s", printable(line))
    entries = []
    for index, fields in found:
        args = parse_cmdline(fields.get("args"))
        if "root" in fields:
            # Only the first root= has a line of its own, others stay in args
            args.insert(0, "root=" + fields["root"])
        entries.append(
            BootEntry(
                index,
                fields.get("kernel"),
                args,
                fields.get("initrd"),
                fields.get("title"),
                fields.get("id"),
            )
        )
    return entries


def _version_key(kver):
    """A sort key that compares the numbers in a kernel version as numbers"""
    parts = re.findall(r"[0-9]+|[^0-9]+", kver)
    return [(1, int(part), "") if part.isdigit() else (0, 0, part) for part in parts]


def _image_stat(hostfs, hostpath):
    """lstat() of the regular file ``hostpath``, or None; works without root"""
    try:
        st = hostfs.lstat(hostpath)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _modules_dep(kver):
    return "/lib/modules/%s/modules.dep" % kver


def kernel_present(hostfs, kver):
    """True when the kernel ``kver`` is installed: its modules and its image in /boot"""
    if not valid_kver(kver):
        return False
    return hostfs.exists(_modules_dep(kver)) and hostfs.exists("/boot/vmlinuz-" + kver)


def _boot_kvers(hostfs, rescue=False):
    """The versions of the /boot/vmlinuz-* files, of the rescue kernels or of all others"""
    kvers = []
    for name in hostfs.listdir("/boot"):
        kver = name[len(_KERNEL_PREFIX) :]
        if not name.startswith(_KERNEL_PREFIX) or kver.startswith(_RESCUE_PREFIX) != rescue:
            continue
        if valid_kver(kver):
            kvers.append(kver)
        else:
            _skipped("/boot/vmlinuz-*", kver)
    return kvers


def installed_kernels(hostfs):
    """
    The installed kernels as a list of KernelImage, newest first by the
    mtime of /boot/vmlinuz-<kver>, then by version. The rescue kernel is
    not one of them.
    """
    found = []
    for kver in _boot_kvers(hostfs):
        if not kernel_present(hostfs, kver):
            continue
        try:
            mtime = hostfs.lstat("/boot/vmlinuz-" + kver).st_mtime
        except OSError as e:
            log.debug("The kernel %s went away: %s", kver, e)
            continue
        image = "/boot/initramfs-%s.img" % kver
        st = _image_stat(hostfs, image)
        size = None if st is None else st.st_size
        found.append((mtime, _version_key(kver), KernelImage(kver, image, st is not None, size)))
    found.sort(key=lambda item: item[:2], reverse=True)
    return [kernel for _mtime, _key, kernel in found]


def _header_kver(hostfs, hostpath):
    """
    The version that the kernel image ``hostpath`` gives in its header, the
    first word of a text such as "6.18.1-300.fc45.x86_64 (mockbuild@...) #1
    SMP ...", or None
    """
    try:
        head = hostfs.read_bytes(hostpath, _KERNEL_HEAD_BYTES)
    except OSError as e:
        log.debug("Could not read the header of %s: %s", hostpath, e)
        return None
    field = int.from_bytes(head[_VERSION_FIELD_AT : _VERSION_FIELD_AT + 2], "little")
    if not head.startswith(_BOOT_MAGIC, _BOOT_MAGIC_AT) or not field:
        log.debug("The header of %s has no version", hostpath)
        return None
    start = _SECOND_SECTOR + field
    text = head[start : start + _VERSION_BYTES].split(b"\0", 1)[0].decode("ascii", "replace")
    kver = (text.split() or [""])[0]
    if not valid_kver(kver):
        _skipped("the header of " + hostpath, kver)
        return None
    return kver


def rescue_entries(hostfs, entries):
    """The RescueEntry of every rescue kernel in /boot; ``entries`` are the boot entries or None"""
    found = []
    for name in _boot_kvers(hostfs, rescue=True):
        kernel = "/boot/vmlinuz-" + name
        ids = [entry.entry_id for entry in entries or () if entry.kernel == kernel]
        image = _image_stat(hostfs, "/boot/initramfs-%s.img" % name)
        kver = _header_kver(hostfs, kernel)
        modules = kver is not None and hostfs.exists(_modules_dep(kver))
        rescue = RescueEntry(kernel, image is not None, ids[0] if ids else None, kver, modules)
        found.append(rescue)
    return found


def _rescue_entry(hostfs, entries):
    """The RescueEntry, the one that can boot when there are several, or None"""
    # max() keeps the first of equal ones, and /boot is listed in name order
    return max(
        rescue_entries(hostfs, entries),
        key=lambda rescue: (rescue.entry_id is not None, rescue.starts, rescue.image_exists),
        default=None,
    )


def _needs_root(what):
    return _("Needs root to check: %(what)s.") % {"what": what}


def _find_ukis(hostfs, notes):
    """True or False for unified kernel images on the ESP, None (with a note) when unreadable"""
    try:
        names = hostfs.listdir_strict(_UKI_DIR)
    except FileNotFoundError:
        return False
    except OSError as e:
        notes.append(
            _("Could not check for unified kernel images: %(error)s") % {"error": printable(e)}
        )
        return None
    return any(name.lower().endswith(".efi") for name in names)


def _uses_kernelopts(hostfs, entries, notes):
    """
    True when a boot entry takes its arguments from $kernelopts in grubenv:
    "grubby --update-kernel=ALL" changes no such entry. "grubby --info"
    prints the value of that variable when grubenv sets it, so the entry
    files are read too; one that cannot be read gives a note.
    """
    if any("$kernelopts" in entry.args for entry in entries or ()):
        return True
    try:
        for name in hostfs.listdir_strict(_BLS_ENTRIES):
            if not name.endswith(".conf"):
                continue
            text = hostfs.read_bytes(_BLS_ENTRIES + "/" + name).decode("utf-8", errors="replace")
            for line in text.split("\n"):
                words = line.split()
                if words[:1] == ["options"] and "$kernelopts" in words:
                    return True
    except OSError as e:
        notes.append(
            _("Could not check the boot entries for $kernelopts: %(error)s")
            % {"error": printable(e)}
        )
    return False


def _not_saved(grub_variables):
    """
    (error, advice): why GRUB does not start the saved default entry, and
    how the user changes that; (None, None) when it does.
    ``grub_variables``: those of /etc/default/grub, None when not readable
    """
    names = {"path": _GRUB_DEFAULTS}
    if grub_variables is None:
        error = _("%(path)s could not be read")
        return error % names, _("Repair %(path)s: a shell cannot read it.") % names
    value = grub_variables.get("GRUB_DEFAULT")
    if value == "saved":
        return None, None
    if value is None:
        error = _(
            "GRUB_DEFAULT is not set in %(path)s, so GRUB starts the first entry, not the saved one"
        )
    else:
        names["value"] = printable(value)
        error = _("GRUB_DEFAULT is '%(value)s' in %(path)s, so GRUB does not start the saved entry")
    advice = _(
        "Set GRUB_DEFAULT=saved in %(path)s, and check that GRUB_CMDLINE_LINUX there has all "
        "kernel parameters that you need, because the next command writes those of every boot "
        "entry anew from this file. Then run 'sudo grub2-mkconfig -o /etc/grub2.cfg'."
    )
    return error % names, advice % names


def _read_entries(env, grubby, grub_variables):
    """(entries, default_index, default_error, default_advice) from grubby, as root"""
    try:
        entries = parse_grubby_info(env.runner.run([grubby, "--info=ALL"]).stdout)
    except _COMMAND_ERRORS as e:
        return None, None, printable(e), None
    # grubby answers from the saved entry whatever GRUB_DEFAULT is
    error, advice = _not_saved(grub_variables)
    if error:
        return entries, None, error, advice
    try:
        answer = env.runner.run([grubby, "--default-index"]).stdout.strip()
    except _COMMAND_ERRORS as e:
        return entries, None, printable(e), None
    if not answer:
        return entries, None, _("the saved default entry names no boot entry"), None
    if not _GRUBBY_ANSWER_RE.fullmatch(answer):
        error = _("grubby --default-index printed no index: '%(output)s'")
        return entries, None, error % {"output": printable(answer)}, None
    index = int(answer)
    if index not in [entry.index for entry in entries]:
        return entries, None, _("index %(index)d names no entry") % {"index": index}, None
    return entries, index, None, None


def _owners(env, hostpath):
    """The names of the rpm packages that own ``hostpath``; rpm prints one line for each"""
    result = _query(env, "rpm", "-qf", "--qf", "%{NAME}\\n", hostpath)
    if result is None or result.returncode != 0:
        return set()
    return set(result.stdout.split())


def boot_snapshot(env):
    """
    The BootSnapshot of the host. Without root it runs no grubby: entries,
    default_index and uki are None, and default_error and notes say why.
    What root adds can only turn the backend into a refusal.
    """
    hostfs = env.hostfs
    codes = set()
    notes = []
    if hostfs.exists("/run/ostree-booted"):
        codes.add(REASON_OSTREE)

    # GRUB's layout is "other"; "bls" is the one of systemd-boot
    layout = (_shell_variables(hostfs, "/etc/kernel/install.conf") or {}).get("layout", "")
    if layout in (REASON_OSTREE, REASON_UKI):
        codes.add(layout)
    elif layout not in ("", "auto", "other", "grub"):
        codes.add(REASON_SDUBBY)

    if layout == REASON_UKI:
        uki = True
    elif env.privileged:
        uki = _find_ukis(hostfs, notes)
    else:
        uki = None
        notes.append(_needs_root(_("unified kernel images in %(path)s") % {"path": _UKI_DIR}))
    if uki:
        codes.add(REASON_UKI)

    grub_variables, grub_args = _grub_defaults(hostfs)
    if grub_variables is None and not hostfs.exists(_GRUB_DEFAULTS):
        # GRUB uses its own defaults then
        grub_variables = {}
    # Without the variable Fedora's GRUB uses the BLS entries. What it does
    # with a file that a shell cannot read either is not known.
    if grub_variables is None or grub_variables.get("GRUB_ENABLE_BLSCFG", "true") != "true":
        codes.add(REASON_NO_BLS)

    grubby = missing = None
    try:
        grubby = hostrun.resolve_tool(env, "grubby")
    except hostrun.ToolMissing as e:
        codes.add(REASON_NO_GRUBBY)
        missing = printable(e)
    if grubby is not None:
        # sdubby ships a grubby of its own for systemd-boot
        owners = _owners(env, grubby)
        if REASON_SDUBBY in owners:
            codes.add(REASON_SDUBBY)
        elif owners != {"grubby"}:
            codes.add(REASON_NOT_RPM)

    entries = default_index = default_advice = None
    other_tool = codes & {REASON_OSTREE, REASON_SDUBBY, REASON_NOT_RPM}
    if not env.privileged:
        default_error = _("needs root")
        notes.append(_needs_root(_("the boot entries in %(path)s") % {"path": _BLS_ENTRIES}))
    elif missing or other_tool:
        # The entries are not grubby's, or this is not Fedora's grubby
        default_error = missing or _("grubby was not run on this boot setup (%(reasons)s)") % {
            "reasons": ", ".join(sorted(other_tool))
        }
    else:
        entries, default_index, default_error, default_advice = _read_entries(
            env, grubby, grub_variables
        )
        if entries == [] and not codes:
            # Another boot setup needs none, so /boot may well be mounted
            codes.add(REASON_NO_ENTRIES)
        if _uses_kernelopts(hostfs, entries, notes):
            codes.add(REASON_KERNELOPTS)

    # The notes so far say what could still add a reason
    complete = not notes
    settings = grub_variables or {}
    if settings.get("GRUB_DEFAULT") == "saved" and settings.get("GRUB_SAVEDEFAULT") == "true":
        notes.append(
            _(
                "GRUB_SAVEDEFAULT is true in %(path)s: an entry that is started by hand in the "
                "boot menu becomes the default entry."
            )
            % {"path": _GRUB_DEFAULTS}
        )

    reasons = [code for code in BACKEND_REASONS if code in codes]
    return BootSnapshot(
        reasons[0] if reasons else BACKEND_GRUBBY_BLS,
        reasons,
        entries,
        default_index,
        etc_cmdline(hostfs),
        grub_args,
        installed_kernels(hostfs),
        _rescue_entry(hostfs, entries),
        uki,
        default_error,
        notes,
        complete,
        default_advice,
    )


###############
# PCI devices #
###############


class FunctionState:
    """
    One PCI function and what the host does with it.

    address: PCIAddress. vendor_id, device_id and pci_class are ints, or
    None when sysfs gives no valid value; iommu_group is an int or None.
    driver: the name of the bound driver or None. module: the kernel module
    of that driver, or None (built in, or not bound).
    boot_vga: True, False or None for a function without that file.
    drm_nodes: the names of its DRM nodes, for example ["card1"].
    dev_nodes: the /dev/dri paths of those nodes that exist.
    modalias: the validated modalias or None.
    """

    __slots__ = (
        "address",
        "vendor_id",
        "device_id",
        "pci_class",
        "driver",
        "module",
        "boot_vga",
        "drm_nodes",
        "dev_nodes",
        "iommu_group",
        "modalias",
    )

    def __init__(
        self,
        address,
        vendor_id,
        device_id,
        pci_class,
        driver,
        module,
        boot_vga,
        drm_nodes,
        dev_nodes,
        iommu_group,
        modalias,
    ):
        self.address = address
        self.vendor_id = vendor_id
        self.device_id = device_id
        self.pci_class = pci_class
        self.driver = driver
        self.module = module
        self.boot_vga = boot_vga
        self.drm_nodes = drm_nodes
        self.dev_nodes = dev_nodes
        self.iommu_group = iommu_group
        self.modalias = modalias

    def __repr__(self):
        return "<FunctionState %s driver=%s>" % (self.address, self.driver)


class Connector:
    """
    A display connector: its card ("card0"), its name ("HDMI-A-1"), its
    status ("connected", "disconnected" or "unknown") and the PCIAddress of
    the GPU, or None for a card that is not a PCI device
    """

    __slots__ = ("card", "name", "status", "address")

    def __init__(self, card, name, status, address):
        self.card = card
        self.name = name
        self.status = status
        self.address = address

    def __repr__(self):
        return "<Connector %s-%s %s>" % (self.card, self.name, self.status)


class Holder:
    """A process that has the device node ``path`` open"""

    __slots__ = ("pid", "comm", "path")

    def __init__(self, pid, comm, path):
        self.pid = pid
        self.comm = comm
        self.path = path

    def __repr__(self):
        return "<Holder %s %s %s>" % (self.pid, self.comm, self.path)


def _pci_address(name):
    """
    The PCIAddress of the sysfs name ``name``, or None when it is not
    exactly the text of one
    """
    try:
        address = PCIAddress.from_string(name)
    except ValueError:
        return None
    return address if str(address) == name else None


def _group_members(hostfs, group):
    """The PCIAddress list of an IOMMU group, which can hold other devices than PCI ones"""
    names = hostfs.listdir("%s/%d/devices" % (_IOMMU_GROUPS, group))
    return [address for address in map(_pci_address, names) if address is not None]


def _read_hex(hostfs, hostpath, pattern):
    """The number in a sysfs file such as "0x10de", or None"""
    text = hostfs.read_text(hostpath)
    if text is None:
        return None
    match = pattern.fullmatch(text)
    if match is None:
        _skipped(hostpath, text)
        return None
    return int(match.group(1), 16)


def _pci_facts(hostfs, address):
    """(vendor id, device id, class, driver, IOMMU group) of a PCI function"""
    devdir = _PCI_DEVICES + "/" + str(address)
    group = hostfs.readlink_basename(devdir + "/iommu_group") or ""
    return (
        _read_hex(hostfs, devdir + "/vendor", _PCI_ID_RE),
        _read_hex(hostfs, devdir + "/device", _PCI_ID_RE),
        _read_hex(hostfs, devdir + "/class", _PCI_CLASS_RE),
        hostfs.readlink_basename(devdir + "/driver"),
        int(group) if _NUMBER_RE.fullmatch(group) else None,
    )


def pci_devices(hostfs):
    """
    {PCIAddress: detect.PCIDeviceInfo} of every PCI function that sysfs
    lists, in address order, for detect.gpus_from_devices(). sysfs has no
    vendor and product names, so they are None.
    """
    members = {}
    devices = {}
    for name in hostfs.listdir(_PCI_DEVICES):
        address = _pci_address(name)
        if address is None:
            _skipped(_PCI_DEVICES, name)
            continue
        vendor_id, device_id, pci_class, driver, group = _pci_facts(hostfs, address)
        if group is not None and group not in members:
            members[group] = _group_members(hostfs, group)
        devices[address] = PCIDeviceInfo(
            address.nodedev_name,
            address,
            vendor_id=vendor_id,
            product_id=device_id,
            pci_class=pci_class,
            iommu_group=group,
            iommu_members=members.get(group),
            driver=driver,
            driver_known=True,
        )
    return devices


def function_state(hostfs, address):
    """
    The FunctionState of the PCI function ``address`` (a PCIAddress or its
    text), or None when sysfs does not list it
    """
    address = PCIAddress.from_string(str(address))
    devdir = _PCI_DEVICES + "/" + str(address)
    if not hostfs.isdir(devdir):
        return None
    vendor_id, device_id, pci_class, driver, group = _pci_facts(hostfs, address)
    module = hostfs.readlink_basename(devdir + "/driver/module")
    if module is not None and not MODULE_RE.fullmatch(module):
        _skipped(devdir + "/driver/module", module)
        module = None
    modalias = hostfs.read_text(devdir + "/modalias")
    if modalias is not None and not MODALIAS_RE.fullmatch(modalias):
        _skipped(devdir + "/modalias", modalias)
        modalias = None
    drm_nodes = [name for name in hostfs.listdir(devdir + "/drm") if _DRM_NODE_RE.fullmatch(name)]
    dev_nodes = ["/dev/dri/" + name for name in drm_nodes]
    return FunctionState(
        address,
        vendor_id,
        device_id,
        pci_class,
        driver,
        module,
        {"1": True, "0": False}.get(hostfs.read_text(devdir + "/boot_vga")),
        drm_nodes,
        [path for path in dev_nodes if hostfs.exists(path)],
        group,
        modalias,
    )


def _card_address(hostfs, card):
    """The PCI address of the GPU behind the DRM card ``card``, or None"""
    try:
        path = hostfs.resolve("%s/%s" % (_DRM_CLASS, card))
    except (OSError, ValueError) as e:
        log.debug("Could not find the device of %s: %s", card, e)
        return None
    # .../0000:0a:00.0/drm/card0
    return _pci_address(os.path.basename(os.path.dirname(os.path.dirname(path))))


def drm_connectors(hostfs):
    """The display connectors of every GPU as a list of Connector"""
    connectors = []
    for entry in hostfs.listdir(_DRM_CLASS):
        match = _CONNECTOR_RE.fullmatch(entry)
        if match is None:
            continue
        card, name = match.groups()
        status = hostfs.read_text("%s/%s/status" % (_DRM_CLASS, entry)) or "unknown"
        connectors.append(Connector(card, name, status, _card_address(hostfs, card)))
    return connectors


def holders(env, dev_paths):
    """
    The processes that have one of the device nodes ``dev_paths`` open, as
    a list of Holder, or None without root
    """
    if not env.privileged:
        return None
    wanted = set(dev_paths)
    found = []
    for pid in _pids(env.hostfs):
        fd_dir = "/proc/%d/fd" % pid
        opened = set()
        try:
            for name in env.hostfs.listdir_strict(fd_dir):
                try:
                    opened.add(env.hostfs.readlink(fd_dir + "/" + name))
                except OSError:
                    # Closed since the listing
                    continue
        except OSError as e:
            # The process ended
            log.debug("Could not list %s: %s", fd_dir, e)
        for path in sorted(opened & wanted):
            found.append(Holder(pid, _comm(env.hostfs, pid), path))
    return found


###########
# SELinux #
###########


class AccessDecision:
    """
    Whether SELinux lets libvirt run the hook (hook_exec_access()).

    allowed: every required permission is allowed.
    denied: the others as "<class>:<perm>".
    permissive: something is denied, and each denying domain is permissive,
    so the hook runs anyway.
    domain: the SELinux type that the hook runs in.
    verified: that type is virtqemud_t. In a domain of its own the hook
    needs more than these permissions, which bluevm-host cannot check.
    unneeded: ["file:map"] when that is denied too. It decides nothing.
    """

    __slots__ = ("allowed", "denied", "permissive", "domain", "verified", "unneeded")

    def __init__(self, allowed, denied, permissive, domain, verified, unneeded=()):
        self.allowed = allowed
        self.denied = denied
        self.permissive = permissive
        self.domain = domain
        self.verified = verified
        self.unneeded = list(unneeded)

    def __repr__(self):
        return "<AccessDecision %s denied=%s permissive=%s verified=%s unneeded=%s>" % (
            self.domain,
            self.denied,
            self.permissive,
            self.verified,
            self.unneeded,
        )


def selinux_state(hostfs):
    """
    "enforcing", "permissive" or "disabled". Only a missing enforce file
    means "disabled"; one that cannot be read or says something else counts
    as "enforcing", so an unknown state is never taken for a disabled one.
    """
    try:
        value = hostfs.read_bytes("/sys/fs/selinux/enforce").decode("ascii", errors="replace")
    except FileNotFoundError:
        return "disabled"
    except OSError as e:
        log.warning("Could not read the SELinux state, assuming enforcing: %s", e)
        return "enforcing"
    state = {"1": "enforcing", "0": "permissive"}.get(value.strip())
    if state is None:
        _skipped("/sys/fs/selinux/enforce", value)
    return state or "enforcing"


def _context_type(context):
    """The type in an SELinux context, or None"""
    fields = (context or "").split(":")
    return fields[2] or None if len(fields) > 2 else None


def hook_exec_access(env):
    """
    The AccessDecision for libvirt running its qemu hook, or None when the
    policy gives no answer (the exec check of section 4.1)
    """
    caller, hook = VIRTQEMUD_CONTEXT, HOOK_CONTEXT
    context = env.selinux_create(caller, hook, "process")
    domain = _context_type(context)
    if domain is None:
        return None
    verified = domain == VIRTQEMUD_TYPE
    if verified:
        # An exec that stays in the caller's domain needs execute_no_trans
        needed = ("execute", "execute_no_trans", "read", "open", "getattr")
        queries = [(caller, hook, "file", needed)]
    else:
        queries = [
            # libvirt looks at the script, and the kernel opens it with the
            # credentials of the caller, before the transition
            (caller, hook, "file", ("execute", "read", "open", "getattr")),
            (caller, context, "process", ("transition",)),
            (context, hook, "file", ("entrypoint", "read", "open", "getattr")),
            # The pipes with the domain XML and the messages: the kernel
            # replaces a descriptor that the new domain may not use
            (context, caller, "fd", ("use",)),
            (context, caller, "fifo_file", ("read", "write")),
        ]
    denied = []
    enforcing = False
    for scon, tcon, tclass, perms in queries:
        decision = env.selinux_access(scon, tcon, tclass, perms)
        if decision is None:
            return None
        if decision.denied and not decision.permissive:
            enforcing = True
        for name in ["%s:%s" % (tclass, perm) for perm in decision.denied]:
            if name not in denied:
                denied.append(name)
    # The kernel never asks for "map" when an interpreter reads the script
    mapping = env.selinux_access(context, hook, "file", ("map",))
    unneeded = ["file:map"] if mapping is not None and mapping.denied else []
    permissive = bool(denied) and not enforcing
    return AccessDecision(not denied, denied, permissive, domain, verified, unneeded)


#############################
# Secure Boot and container #
#############################


class SecureBootState:
    """
    enabled: True, False or None (not started through UEFI, or not
    readable). lockdown: the kernel lockdown mode, "none", "integrity" or
    "confidentiality", or None.
    """

    __slots__ = ("enabled", "lockdown")

    def __init__(self, enabled, lockdown):
        self.enabled = enabled
        self.lockdown = lockdown


def secure_boot_state(hostfs):
    """The SecureBootState of the host"""
    enabled = None
    try:
        data = hostfs.read_bytes(_SECURE_BOOT_VARIABLE)
    except OSError as e:
        log.debug("Could not read the SecureBoot variable: %s", e)
    else:
        # 4 bytes of attributes, then the value
        if len(data) == 5 and data[4] in (0, 1):
            enabled = data[4] == 1
        else:
            _skipped(_SECURE_BOOT_VARIABLE, data.hex())
    match = _LOCKDOWN_RE.search(hostfs.read_text("/sys/kernel/security/lockdown") or "")
    return SecureBootState(enabled, match.group(1) if match else None)


class ContainerState:
    """
    inside: True when this process runs in a container. evidence: the
    marker files, and as root the environment of process 1, that show it.
    notes: translated sentences that say what could not be checked.
    """

    __slots__ = ("inside", "evidence", "notes")

    def __init__(self, inside, evidence, notes=()):
        self.inside = inside
        self.evidence = evidence
        self.notes = list(notes)


def container_state(env):
    """The ContainerState of this process"""
    evidence = [path for path in _CONTAINER_MARKERS if env.hostfs.exists(path)]
    notes = []
    environ = b""
    if env.privileged:
        try:
            environ = env.hostfs.read_bytes(_INIT_ENVIRON)
        except FileNotFoundError:
            pass
        except OSError as e:
            notes.append(
                _("Could not check the environment of process 1: %(error)s")
                % {"error": printable(e)}
            )
    else:
        what = _("the environment of process 1 in %(path)s") % {"path": _INIT_ENVIRON}
        notes.append(_needs_root(what))
    for item in environ.split(b"\0"):
        # systemd takes an empty value for "not a container" too
        if item.startswith(b"container=") and item != b"container=":
            names = {"setting": item.decode("utf-8", errors="replace"), "path": _INIT_ENVIRON}
            evidence.append(_("%(setting)s in %(path)s") % names)
    return ContainerState(bool(evidence), evidence, notes)


##########################
# Processes and services #
##########################


class PackageManagers:
    """
    The programs of the host that run now and change packages or boot files,
    each a (pid, comm, exe) tuple; exe is None without root.

    busy: dracut, kernel-install and grubby. No lock stops them, so blueVM
    changes nothing while one runs.
    daemons, commands: the background services and the commands of the
    package managers. They may be idle or change nothing, as the "dnf5
    makecache" of Fedora's timer; rpm holds its lock for a whole
    transaction, so that lock tells whether one of them does.
    """

    __slots__ = ("busy", "daemons", "commands")

    def __init__(self, busy, daemons, commands=()):
        self.busy = busy
        self.daemons = daemons
        self.commands = list(commands)

    def __repr__(self):
        return "<PackageManagers busy=%s daemons=%s commands=%s>" % (
            self.busy,
            self.daemons,
            self.commands,
        )


def _in_container(hostfs, pid):
    """
    True when ``pid`` runs in a PID namespace of its own below that of the
    host: the kernel lists its number in each of them. Mount namespaces do
    not show a container, because systemd services can have one too.
    """
    try:
        status = hostfs.read_bytes("/proc/%d/status" % pid)
    except OSError:
        # The process ended
        return False
    for line in status.split(b"\n"):
        if line.startswith(b"NSpid:"):
            return len(line.split()) > 2
    return False


def package_managers(env):
    """
    The running PackageManagers of the host, those of containers left out,
    found by comm and as root also by executable
    """
    busy = []
    daemons = []
    commands = []
    for pid in _pids(env.hostfs):
        exe = None
        if env.privileged:
            try:
                exe = env.hostfs.readlink("/proc/%d/exe" % pid)
            except OSError:
                # A kernel thread, or the process ended
                pass
        comm = _comm(env.hostfs, pid)
        program = os.path.basename(exe or "")
        if program.endswith(" (deleted)"):
            # The running program was replaced, as by its own update
            program = program[: -len(" (deleted)")]
        names = {comm, program}
        if names & BOOT_FILE_PROGRAMS:
            found = busy
        elif names & PACKAGE_DAEMONS:
            found = daemons
        elif names & PACKAGE_COMMANDS:
            found = commands
        else:
            continue
        if not _in_container(env.hostfs, pid):
            found.append((pid, comm, exe))
    return PackageManagers(busy, daemons, commands)


def service_state(env, unit):
    """
    (enabled, active, masked) of the systemd unit ``unit``: two times True
    or False, then "masked", "masked-runtime" for a mask that the next
    restart ends, or "". None when systemctl gives no answer. As long as a
    unit is masked, systemd refuses to enable or start it.
    """
    enabled = _query(env, "systemctl", "is-enabled", unit)
    active = _query(env, "systemctl", "is-active", unit)
    state = None if enabled is None else enabled.stdout.strip()
    return (
        None if enabled is None else enabled.returncode == 0,
        None if active is None else active.returncode == 0,
        state if state in (None, "masked", "masked-runtime") else "",
    )


def libvirt_version(env):
    """The version of the libvirt daemon, for example (12, 6, 0), or None"""
    for tool in ("virtqemud", "libvirtd"):
        result = _query(env, tool, "--version")
        match = _LIBVIRT_VERSION_RE.search(result.stdout) if result is not None else None
        if match:
            return tuple(int(part) for part in match.groups())
    return None


def libvirt_packages(env):
    """{name: installed} for LIBVIRT_PACKAGES, or None when rpm gives no answer"""
    installed = {}
    for name in LIBVIRT_PACKAGES:
        result = _query(env, "rpm", "-q", name)
        if result is None:
            return None
        installed[name] = result.returncode == 0
    return installed


def libvirt_group(env):
    """
    (group_exists, user_in_group): whether the group libvirt exists, and
    whether the user who asked for this run is in it
    """
    group = env.nss.group("libvirt")
    if group is None:
        return False, False
    gid, members = group
    user = env.nss.user_by_uid(env.requested_by_uid())
    if user is None:
        return True, False
    name, primary_gid = user
    return True, name in members or primary_gid == gid


def boot_time(hostfs):
    """When the host booted, in seconds since the epoch, or None"""
    for line in (hostfs.read_text("/proc/stat") or "").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "btime" and _NUMBER_RE.fullmatch(fields[1]):
            return int(fields[1])
    return None
