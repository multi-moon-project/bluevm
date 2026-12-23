# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/hostinspect.py: the read-only inspection of the
host (section 4.1 of docs/rancangan/FASE4-BLUEVM-HOST.md), and of the fakes
that slice S2 adds to tests/bluevm_fakes.py. Everything runs on a fake root;
an unprivileged run gets the HostFS that denies the root-only paths.
"""

import builtins
import errno
import inspect
import logging
import os
import stat
import xml.etree.ElementTree as ET

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import detect, hostinspect, hostrun
from virtinst.bluevm.detect import PCIAddress
from virtinst.bluevm.hostfs import HostFS

OLDEST, MIDDLE, NEWEST = fakes.SysfsBuilder.KERNELS
RESCUE_KVER = "0-rescue-" + fakes.MACHINE_ID
RESCUE_KERNEL = "/boot/vmlinuz-" + RESCUE_KVER
RESCUE_ID = fakes.MACHINE_ID + "-0-rescue"
ROOT_ARG = "root=UUID=" + fakes.SysfsBuilder.ROOT_UUID
ENTRY_ARGS = [ROOT_ARG, "ro", "rootflags=subvol=root", "rhgb", "quiet"]
RTX = PCIAddress.from_string(fakes.SysfsBuilder.RTX)
RTX_AUDIO = PCIAddress.from_string(fakes.SysfsBuilder.RTX_AUDIO)
IGPU = PCIAddress.from_string(fakes.SysfsBuilder.IGPU)

CALLER = "system_u:system_r:virtqemud_t:s0"
HOOK = "system_u:object_r:virt_hook_t:s0"
NEEDS_ROOT_ENVIRON = "Needs root to check: the environment of process 1 in /proc/1/environ."
# A domain that a policy with a transition could enter; the name is made up
DOMAIN = "system_u:system_r:demo_hook_t:s0"


###########
# Helpers #
###########


def _host(tmp_path, fresh=True, **kwargs):
    """make_env() over reference_host(): (env, builder)"""
    env = fakes.make_env(tmp_path, **kwargs)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.reference_host(fresh=fresh)
    return env, builder


def _tree(tmp_path, **kwargs):
    """make_env() over an empty fake root: (env, builder)"""
    env = fakes.make_env(tmp_path, **kwargs)
    return env, fakes.SysfsBuilder(env.root, env)


@pytest.fixture(autouse=True)
def log_warnings(caplog):
    """The test suite lets the logger drop warnings, but here they are a result"""
    caplog.set_level(logging.WARNING, logger="virtinst")


def _warnings(caplog):
    """The warnings logged since the last call"""
    found = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    return found


def _proc_link(builder, hostpath, target):
    """A procfs link: its text is the absolute host path, whatever the root is"""
    builder.mkdir(os.path.dirname(hostpath))
    os.symlink(target, builder.local(hostpath))


def _process(builder, pid, comm, exe=None, fds=(), inner=()):
    """A process; ``inner``: its numbers in the PID namespaces of a container"""
    if comm is not None:
        builder.write("/proc/%d/comm" % pid, comm + "\n")
        pids = "".join("\t%d" % number for number in (pid, *inner))
        lines = ["Name:\t" + comm, "Pid:\t%d" % pid, "NStgid:" + pids, "NSpid:" + pids]
        builder.write("/proc/%d/status" % pid, "\n".join(lines) + "\n", mode=0o444)
    if exe:
        _proc_link(builder, "/proc/%d/exe" % pid, exe)
    for number, target in enumerate(fds):
        _proc_link(builder, "/proc/%d/fd/%d" % (pid, number), target)


def _must_not_run(argv, _input_bytes):
    """A simulator for a tool that the code under test must not run"""
    fakes.record_violation("simulator", argv[0])
    raise AssertionError("%s must not run" % argv[0])


def _owner(env, name):
    """Let rpm name ``name``, or each one of a list, as the package of grubby; None: no package"""
    files = {} if name is None else {"/usr/bin/grubby": name}
    fakes.FakeRpm(env).state.save({"packages": {}, "files": files})


def _grub_defaults(builder, text):
    builder.write("/etc/default/grub", text)


def _entry_options(builder, kver, options):
    """Replace the options of the BLS entry of ``kver``"""
    path = "/boot/loader/entries/%s-%s.conf" % (fakes.MACHINE_ID, kver)
    with open(builder.local(path), encoding="utf-8") as f:
        lines = f.read().splitlines()
    lines = ["options " + options if line.startswith("options ") else line for line in lines]
    builder.write(path, "\n".join(lines) + "\n")


###########
# The API #
###########


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_hostinspect_read_only(tmp_path, euid):
    # Every public function, as root and without root: nothing on the host
    # changes, and every command is a read-only one
    env, _builder = _host(tmp_path, euid=euid)
    calls = {
        "valid_kver": (NEWEST,),
        "cpu_vendor": (env.hostfs,),
        "iommu_state": (env.hostfs,),
        "parse_cmdline": ("a b",),
        "kernel_cmdline": (env.hostfs,),
        "etc_cmdline": (env.hostfs,),
        "grub_cmdline": (env.hostfs,),
        "mkconfig_cmdline": (env.hostfs,),
        "link_problem": (env.hostfs, "entry-format", "/boot"),
        "damaged_args_problem": (env.hostfs, "entry-format", "/boot", {"entry": "a=*"}),
        "write_cmdline_advice": (),
        "cmdline_problems": (env.hostfs,),
        "parse_grubby_info": ("index=0\n",),
        "kernel_present": (env.hostfs, NEWEST),
        "installed_kernels": (env.hostfs,),
        "rescue_entries": (env.hostfs, None),
        "boot_snapshot": (env,),
        "unreadable_defaults": (hostinspect.boot_snapshot(env),),
        "pci_devices": (env.hostfs,),
        "function_state": (env.hostfs, RTX),
        "drm_connectors": (env.hostfs,),
        "holders": (env, ["/dev/dri/card1"]),
        "selinux_state": (env.hostfs,),
        "hook_exec_access": (env,),
        "secure_boot_state": (env.hostfs,),
        "container_state": (env,),
        "package_managers": (env,),
        "service_state": (env, "virtqemud.socket"),
        "libvirt_version": (env,),
        "libvirt_packages": (env,),
        "libvirt_group": (env,),
        "boot_time": (env.hostfs,),
    }
    functions = {
        name: value
        for name, value in vars(hostinspect).items()
        if inspect.isfunction(value) and value.__module__ == hostinspect.__name__
    }
    assert set(calls) == {name for name in functions if not name.startswith("_")}
    env.faults.record = True
    before = fakes.tree_snapshot(tmp_path)
    for name, args in calls.items():
        functions[name](*args)
    assert fakes.tree_snapshot(tmp_path) == before
    # Only a mutating call passes this point
    assert "runner:before" not in {item["point"] for item in env.faults.passed}
    assert env.runner.calls


#################
# CPU and IOMMU #
#################


@pytest.mark.parametrize(
    ("vendor", "expected"),
    [
        ("AuthenticAMD", "amd"),
        ("HygonGenuine", "amd"),
        ("GenuineIntel", "intel"),
        ("CentaurHauls", "other"),
    ],
)
def test_bluevm_hostinspect_cpu_vendor(tmp_path, vendor, expected):
    env, builder = _tree(tmp_path, euid=1000)
    assert hostinspect.cpu_vendor(env.hostfs) == "other"
    builder.cpu(vendor)
    assert hostinspect.cpu_vendor(env.hostfs) == expected


def test_bluevm_hostinspect_iommu_state(tmp_path):
    # Without root: the tables are 0400, but their names can be seen
    env, builder = _host(tmp_path, euid=1000)
    state = hostinspect.iommu_state(env.hostfs)
    assert (state.vendor, state.firmware_table, state.table_present) == ("amd", "IVRS", True)
    assert state.group_count == 11
    assert state.domain_types == {"DMA-FQ": 11}
    assert state.units == []

    builder.symlink("/sys/class/iommu/ivhd0", "/sys/devices/pci0000:00/0000:00:00.2/iommu/ivhd0")
    builder.write("/sys/kernel/iommu_groups/9/type", "identity\n")
    builder.write("/sys/kernel/iommu_groups/10/type", "identity\n")
    # A kernel without type files, and a name that is no group
    builder.remove("/sys/kernel/iommu_groups/0/type")
    builder.mkdir("/sys/kernel/iommu_groups/junk")
    state = hostinspect.iommu_state(env.hostfs)
    assert state.units == ["ivhd0"]
    assert state.group_count == 11
    assert state.domain_types == {"DMA-FQ": 8, "identity": 2}

    # VFIO needs more than the groups (owner-04)
    assert state.remaps_interrupts is True
    builder.interrupts(remapped=False)
    state = hostinspect.iommu_state(env.hostfs)
    assert (state.group_count, state.remaps_interrupts) == (11, False)
    builder.remove("/proc/interrupts")
    assert hostinspect.iommu_state(env.hostfs).remaps_interrupts is None


@pytest.mark.parametrize(
    ("vendor", "tables", "expected"),
    [
        ("AuthenticAMD", (), ("amd", "IVRS", False)),
        # The table of the other vendor does not count
        ("AuthenticAMD", ("DMAR",), ("amd", "IVRS", False)),
        ("GenuineIntel", ("DMAR",), ("intel", "DMAR", True)),
        ("GenuineIntel", ("IVRS",), ("intel", "DMAR", False)),
        ("CentaurHauls", ("DMAR",), ("other", "DMAR", True)),
        ("CentaurHauls", (), ("other", None, False)),
    ],
)
def test_bluevm_hostinspect_iommu_state_tables(tmp_path, vendor, tables, expected):
    env, builder = _tree(tmp_path)
    builder.cpu(vendor)
    for name in tables:
        builder.acpi_table(name)
    state = hostinspect.iommu_state(env.hostfs)
    assert (state.vendor, state.firmware_table, state.table_present) == expected
    assert state.group_count == 0
    assert state.domain_types == {}


#######################
# Kernel command line #
#######################


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, []),
        ("", []),
        (" \n", []),
        ("ro  quiet\tsplash\n", ["ro", "quiet", "splash"]),
        ("a=1 b= c", ["a=1", "b=", "c"]),
        # Quotes keep the spaces and are not part of the value
        ('dyndbg="file a.c +p; file b.c +p" quiet', ["dyndbg=file a.c +p; file b.c +p", "quiet"]),
        ('"dyndbg=file a.c +p" quiet', ["dyndbg=file a.c +p", "quiet"]),
        ('a="" b', ["a=", "b"]),
        # Like the kernel: no closing quote, and quotes inside a value
        ('a="b c', ["a=b c"]),
        ('"a b', ["a b"]),
        ('a=b"c d"e f', ['a=b"c d"e', "f"]),
        # Only ASCII spaces separate arguments
        ("a\u00a0b c", ["a\u00a0b", "c"]),
    ],
)
def test_bluevm_hostinspect_parse_cmdline(text, expected):
    assert hostinspect.parse_cmdline(text) == expected


def test_bluevm_hostinspect_cmdline_files(tmp_path, caplog):
    env, builder = _host(tmp_path, euid=1000)
    booted = hostinspect.kernel_cmdline(env.hostfs)
    assert booted == ["BOOT_IMAGE=(hd0,gpt2)/vmlinuz-" + NEWEST] + ENTRY_ARGS
    assert hostinspect.etc_cmdline(env.hostfs) == ENTRY_ARGS
    # A missing file is None, an empty one is []
    builder.remove("/etc/kernel/cmdline")
    assert hostinspect.etc_cmdline(env.hostfs) is None
    builder.write("/etc/kernel/cmdline", "\n")
    assert hostinspect.etc_cmdline(env.hostfs) == []
    builder.write("/etc/kernel/cmdline", "ro iommu=pt\n")
    assert hostinspect.etc_cmdline(env.hostfs) == ["ro", "iommu=pt"]

    cases = [
        ('GRUB_CMDLINE_LINUX="rhgb quiet"\n', ["rhgb", "quiet"]),
        ("GRUB_CMDLINE_LINUX='rhgb quiet'\n", ["rhgb", "quiet"]),
        ("GRUB_CMDLINE_LINUX=quiet # a comment\n", ["quiet"]),
        ("# Don't edit\nGRUB_CMDLINE_LINUX=quiet\n# GRUB_CMDLINE_LINUX=old\n", ["quiet"]),
        ("GRUB_CMDLINE_LINUX=old\nexport GRUB_CMDLINE_LINUX=new\n", ["new"]),
        ('GRUB_CMDLINE_LINUX="rhgb \\\nquiet"\n', ["rhgb", "quiet"]),
        # A shell appends with +=, and adds no space
        ('GRUB_CMDLINE_LINUX=rhgb\nGRUB_CMDLINE_LINUX+=" iommu=off"\n', ["rhgb", "iommu=off"]),
        ("GRUB_CMDLINE_LINUX+=iommu=o\nGRUB_CMDLINE_LINUX+=ff\n", ["iommu=off"]),
        ("GRUB_CMDLINE_LINUX+=old\nGRUB_CMDLINE_LINUX=new\n", ["new"]),
        ('#GRUB_CMDLINE_LINUX="rhgb"\nGRUB_CMDLINE_LINUX_DEFAULT="x"\n', []),
        ("GRUB_TIMEOUT=5\n", []),
    ]
    for text, expected in cases:
        _grub_defaults(builder, text)
        assert hostinspect.grub_cmdline(env.hostfs) == expected, text
    # grub2-mkconfig writes one more variable into the boot entries
    text = 'GRUB_CMDLINE_LINUX_DEFAULT="quiet x=1"\n'
    _grub_defaults(builder, text)
    assert hostinspect.mkconfig_cmdline(env.hostfs) == ["quiet", "x=1"]
    _grub_defaults(builder, text + "GRUB_CMDLINE_LINUX=rhgb\n")
    assert hostinspect.mkconfig_cmdline(env.hostfs) == ["rhgb", "quiet", "x=1"]
    assert _warnings(caplog) == []
    _grub_defaults(builder, 'GRUB_CMDLINE_LINUX="no end\n')
    assert hostinspect.grub_cmdline(env.hostfs) is None
    assert _warnings(caplog) == ["Could not parse /etc/default/grub: No closing quotation"]
    assert hostinspect.mkconfig_cmdline(env.hostfs) == []
    builder.remove("/etc/default/grub")
    assert hostinspect.grub_cmdline(env.hostfs) is None
    assert hostinspect.mkconfig_cmdline(env.hostfs) == []


######################
# Boot configuration #
######################


GRUBBY_INFO = """\
index=0
kernel="/boot/vmlinuz-6.18.1-300.fc45.x86_64"
args="ro rootflags=subvol=root rhgb quiet $tuned_params"
root="UUID=5f1d0b8e"
initrd="/boot/initramfs-6.18.1-300.fc45.x86_64.img $tuned_initrd"
title="Fedora Linux (6.18.1-300.fc45.x86_64) 45 (Workstation Edition)"
id="b1e0-6.18.1-300.fc45.x86_64"
index=1
kernel="/boot/vmlinuz-6.17.7-300.fc45.x86_64"
args="root=/dev/sda3 ro dyndbg="file a.c +p" quiet"
initrd="/boot/initramfs-6.17.7-300.fc45.x86_64.img"
title="A "quoted" title"
id="b1e0-6.17.7-300.fc45.x86_64"
index=2
title="No kernel"
"""


def test_bluevm_hostinspect_parse_grubby_info():
    entries = hostinspect.parse_grubby_info(GRUBBY_INFO)
    assert [entry.index for entry in entries] == [0, 1, 2]
    first, second, third = entries[0], entries[1], entries[2]
    # root= has a line of its own; it is one of the arguments again
    assert first.args == [
        "root=UUID=5f1d0b8e",
        "ro",
        "rootflags=subvol=root",
        "rhgb",
        "quiet",
        "$tuned_params",
    ]
    assert first.kernel == "/boot/vmlinuz-6.18.1-300.fc45.x86_64"
    assert first.initrd == "/boot/initramfs-6.18.1-300.fc45.x86_64.img $tuned_initrd"
    assert first.title == "Fedora Linux (6.18.1-300.fc45.x86_64) 45 (Workstation Edition)"
    assert first.entry_id == "b1e0-6.18.1-300.fc45.x86_64"
    # Without a root line: the arguments stay as they are
    assert second.args == ["root=/dev/sda3", "ro", "dyndbg=file a.c +p", "quiet"]
    assert second.title == 'A "quoted" title'
    assert (third.kernel, third.args, third.initrd, third.entry_id) == (None, [], None, None)

    # Of two root= arguments the first one has the line, and none gets lost;
    # other lines are ignored
    text = 'junk\nkernel="/boot/lost"\nindex=4\nargs="ro root=/dev/b"\nroot="/dev/a"\nnon linux\n'
    entries = hostinspect.parse_grubby_info(text)
    assert [(entry.index, entry.args) for entry in entries] == [
        (4, ["root=/dev/a", "ro", "root=/dev/b"])
    ]
    # Only the whole line counts
    assert not hostinspect.parse_grubby_info("index=0x\n index=1\nindex=1234567\n")
    for text in (None, "", "\n"):
        assert not hostinspect.parse_grubby_info(text)


def test_bluevm_hostinspect_boot_snapshot_root(tmp_path, caplog):
    env, builder = _host(tmp_path)
    boot = hostinspect.boot_snapshot(env)
    assert boot.backend == hostinspect.BACKEND_GRUBBY_BLS == "grubby-bls"
    assert not boot.reasons
    assert not boot.notes
    assert boot.complete
    assert boot.uki is False
    kernels = ["/boot/vmlinuz-" + kver for kver in (NEWEST, MIDDLE, OLDEST)]
    assert [entry.kernel for entry in boot.entries] == kernels + [RESCUE_KERNEL]
    assert [entry.args for entry in boot.entries] == [ENTRY_ARGS] * 4
    assert [entry.index for entry in boot.entries] == [0, 1, 2, 3]
    assert boot.entries[0].initrd == "/boot/initramfs-%s.img $tuned_initrd" % NEWEST
    assert (boot.default_index, boot.default_error, boot.default_advice) == (0, None, None)
    assert boot.etc_kernel_cmdline == ENTRY_ARGS
    assert boot.grub_cmdline_linux == ["rhgb", "quiet"]
    assert [kernel.kver for kernel in boot.kernels] == [NEWEST, MIDDLE, OLDEST]
    rescue = boot.rescue
    assert (rescue.kernel, rescue.image_exists, rescue.entry_id) == (RESCUE_KERNEL, True, RESCUE_ID)
    # Nothing on the reference host is worth a warning
    assert _warnings(caplog) == []

    builder.remove("/etc/kernel/cmdline")
    assert hostinspect.boot_snapshot(env).etc_kernel_cmdline is None


def test_bluevm_hostinspect_boot_snapshot_unprivileged(tmp_path):
    # The denying HostFS makes every lenient read of a root-only path a
    # violation; grubby and lsinitrd fail the test when they run (T-NF-02)
    env, _builder = _host(tmp_path, euid=1000)
    env.runner.handlers.update(grubby=_must_not_run, lsinitrd=_must_not_run)
    boot = hostinspect.boot_snapshot(env)
    assert boot.backend == "grubby-bls"
    assert not boot.reasons
    assert (boot.uki, boot.entries, boot.default_index) == (None, None, None)
    assert boot.default_error == "needs root"
    assert boot.notes == [
        "Needs root to check: unified kernel images in /boot/efi/EFI/Linux.",
        "Needs root to check: the boot entries in /boot/loader/entries.",
    ]
    assert not boot.complete
    assert boot.etc_kernel_cmdline == ENTRY_ARGS
    assert boot.grub_cmdline_linux == ["rhgb", "quiet"]
    # lstat() works without root: the images and the rescue entry's kernel
    assert [kernel.size for kernel in boot.kernels] == [len(b"fake initramfs")] * 3
    rescue = boot.rescue
    assert (rescue.kernel, rescue.image_exists, rescue.entry_id) == (RESCUE_KERNEL, True, None)
    tools = {os.path.basename(argv[0]) for argv in env.runner.calls}
    assert tools == {"rpm"}


def _write_layout(value):
    return lambda env, builder: builder.write(
        "/etc/kernel/install.conf", "# comment\nlayout=%s\n" % value
    )


def _set_grub(text):
    return lambda env, builder: _grub_defaults(builder, text)


def _sdubby(env, builder):
    """What the package sdubby installs instead of grubby"""
    _owner(env, "sdubby")
    builder.write("/etc/kernel/install.conf", "BOOT_ROOT=/boot/efi\n")


def _broken_rpm(env, _builder):
    """An rpm that prints the right name, but fails"""
    env.runner.handlers["rpm"] = lambda argv, _input: fakes.command_result(argv, 1, "grubby")


# name: (prepare(env, builder), reasons as root, reasons without root)
BACKENDS = {
    "ostree": (
        lambda env, builder: builder.write("/run/ostree-booted", ""),
        ["ostree"],
        ["ostree"],
    ),
    "ostree-layout": (_write_layout("ostree"), ["ostree"], ["ostree"]),
    "sdubby": (_sdubby, ["sdubby"], ["sdubby"]),
    "sdubby-layout": (_write_layout("bls"), ["sdubby"], ["sdubby"]),
    "unknown-layout": (_write_layout("efistub"), ["sdubby"], ["sdubby"]),
    "auto-layout": (_write_layout("auto"), [], []),
    "other-layout": (_write_layout("other"), [], []),
    "uki-layout": (_write_layout("uki"), ["uki"], ["uki"]),
    "uki-file": (
        lambda env, builder: builder.write("/boot/efi/EFI/Linux/fedora.efi", ""),
        ["uki"],
        [],
    ),
    "uki-file-upper": (
        lambda env, builder: builder.write("/boot/efi/EFI/Linux/FEDORA.EFI", ""),
        ["uki"],
        [],
    ),
    "no-uki-file": (
        lambda env, builder: builder.write("/boot/efi/EFI/Linux/readme.txt", ""),
        [],
        [],
    ),
    "kernelopts": (
        lambda env, builder: _entry_options(builder, MIDDLE, "$kernelopts"),
        ["kernelopts"],
        [],
    ),
    "no-bls": (_set_grub("GRUB_ENABLE_BLSCFG=false\n"), ["no-bls"], ["no-bls"]),
    "no-bls-empty": (_set_grub("GRUB_ENABLE_BLSCFG=\n"), ["no-bls"], ["no-bls"]),
    "no-bls-other": (_set_grub("GRUB_ENABLE_BLSCFG=True\n"), ["no-bls"], ["no-bls"]),
    "no-bls-broken-file": (
        _set_grub('GRUB_ENABLE_BLSCFG=true\nGRUB_CMDLINE_LINUX="no end\n'),
        ["no-bls"],
        ["no-bls"],
    ),
    # Fedora's GRUB uses the BLS entries unless the file says otherwise
    "bls-unset": (_set_grub("GRUB_TIMEOUT=5\n"), [], []),
    "bls-comment": (_set_grub("# GRUB_ENABLE_BLSCFG=false\n"), [], []),
    "bls-no-file": (lambda env, builder: builder.remove("/etc/default/grub"), [], []),
    "bls-quoted": (_set_grub('GRUB_ENABLE_BLSCFG="true"\n'), [], []),
    "no-grubby": (
        lambda env, builder: builder.remove("/usr/bin/grubby"),
        ["no-grubby"],
        ["no-grubby"],
    ),
    "untrusted-grubby": (
        lambda env, builder: os.chmod(builder.local("/usr/bin/grubby"), 0o777),
        ["no-grubby"],
        ["no-grubby"],
    ),
    "not-rpm": (lambda env, builder: _owner(env, None), ["not-rpm"], ["not-rpm"]),
    "other-package": (lambda env, builder: _owner(env, "mytools"), ["not-rpm"], ["not-rpm"]),
    "two-packages": (
        lambda env, builder: _owner(env, ["grubby", "mytools"]),
        ["not-rpm"],
        ["not-rpm"],
    ),
    "sdubby-and-grubby": (
        lambda env, builder: _owner(env, ["grubby", "sdubby"]),
        ["sdubby"],
        ["sdubby"],
    ),
    "no-rpm": (lambda env, builder: builder.remove("/usr/bin/rpm"), ["not-rpm"], ["not-rpm"]),
    "broken-rpm": (_broken_rpm, ["not-rpm"], ["not-rpm"]),
}


@pytest.mark.parametrize("euid", [0, 1000])
@pytest.mark.parametrize("name", sorted(BACKENDS))
def test_bluevm_hostinspect_boot_backends(tmp_path, name, euid):
    prepare, as_root, unprivileged = BACKENDS[name]
    env, builder = _host(tmp_path, euid=euid)
    prepare(env, builder)
    boot = hostinspect.boot_snapshot(env)
    reasons = unprivileged if euid else as_root
    assert boot.reasons == reasons
    assert boot.backend == (reasons[0] if reasons else "grubby-bls")
    assert boot.complete is not bool(euid)
    if euid:
        assert boot.uki is (True if name == "uki-layout" else None)
        assert boot.default_error == "needs root"
    else:
        assert boot.uki is name.startswith("uki")


def test_bluevm_hostinspect_boot_backend_order(tmp_path):
    env, builder = _host(tmp_path)
    builder.write("/run/ostree-booted", "")
    _write_layout("uki")(env, builder)
    _owner(env, "sdubby")
    _grub_defaults(builder, "'")
    boot = hostinspect.boot_snapshot(env)
    assert boot.reasons == ["ostree", "sdubby", "uki", "no-bls"]
    assert boot.backend == "ostree"
    assert boot.grub_cmdline_linux is None
    # Every code is one that check "boot-backend" explains
    assert set(boot.reasons) <= set(hostinspect.BACKEND_REASONS)


def test_bluevm_hostinspect_boot_kernelopts(tmp_path):
    env, builder = _host(tmp_path)
    _entry_options(builder, OLDEST, "$kernelopts $tuned_params")
    boot = hostinspect.boot_snapshot(env)
    assert boot.entries[2].args == ["$kernelopts", "$tuned_params"]
    assert boot.reasons == ["kernelopts"]
    # grubby prints the value when grubenv has one, so the entry file decides
    fakes.FakeGrubby(env).script(kernelopts="root=/dev/a ro")
    boot = hostinspect.boot_snapshot(env)
    assert boot.entries[2].args == ["root=/dev/a", "ro", "$tuned_params"]
    assert boot.reasons == ["kernelopts"]
    # A word that only contains the name, or a file that is no entry
    _entry_options(builder, OLDEST, "ro x$kernelopts")
    builder.write("/boot/loader/entries/old.conf.bak", "options $kernelopts\n")
    assert not hostinspect.boot_snapshot(env).reasons


def test_bluevm_hostinspect_boot_unreadable(tmp_path):
    # Root, but the ESP and an entry file cannot be read: a note, no guess
    env, builder = _host(tmp_path)
    builder.write("/boot/efi/EFI/Linux", "a file")
    boot = hostinspect.boot_snapshot(env)
    assert boot.uki is None
    assert not boot.reasons
    assert not boot.complete
    assert len(boot.notes) == 1
    assert boot.notes[0].startswith("Could not check for unified kernel images: ")
    builder.remove("/boot/efi/EFI/Linux")

    entries = hostinspect.parse_grubby_info(fakes.FakeGrubby.info_text([]))
    env.runner.handlers["grubby"] = lambda argv, _input: fakes.command_result(argv, 0, "")
    builder.mkdir("/boot/loader/entries/broken.conf")
    boot = hostinspect.boot_snapshot(env)
    assert boot.entries == entries == []
    assert boot.reasons == ["no-boot-entries"]
    assert not boot.complete
    assert len(boot.notes) == 1
    assert boot.notes[0].startswith("Could not check the boot entries for $kernelopts: ")
    assert boot.default_error == "the saved default entry names no boot entry"


def test_bluevm_hostinspect_boot_order(tmp_path):
    # grubby sorts the entries by file name, and not by their age: entry 0
    # is one of an older installation here
    env, builder = _host(tmp_path)
    old = "/boot/loader/entries/c0ffee00c0ffee00c0ffee00c0ffee00-6.1.0.conf"
    builder.write(old, "title Old\nlinux /vmlinuz-6.1.0\noptions root=/dev/a ro\n")
    boot = hostinspect.boot_snapshot(env)
    assert boot.entries[0].kernel == "/boot/vmlinuz-6.1.0"
    # Without a saved entry GRUB starts this one, but the newest kernel is another one
    assert boot.default_index == 0
    assert boot.kernels[0].kver == NEWEST
    builder.default_entry(NEWEST)
    assert hostinspect.boot_snapshot(env).default_index == 1


# name: (prepare(env, builder), default_error)
GRUB_DEFAULTS = {
    "number": (
        lambda env, builder: builder.grub_defaults(GRUB_DEFAULT="1"),
        "GRUB_DEFAULT is '1' in /etc/default/grub, so GRUB does not start the saved entry",
    ),
    "title": (
        lambda env, builder: builder.grub_defaults(GRUB_DEFAULT="'Fedora \x1b'"),
        "GRUB_DEFAULT is 'Fedora \\x1b' in /etc/default/grub, so GRUB does not start the saved "
        "entry",
    ),
    "empty": (
        lambda env, builder: builder.grub_defaults(GRUB_DEFAULT=""),
        "GRUB_DEFAULT is '' in /etc/default/grub, so GRUB does not start the saved entry",
    ),
    "unset": (
        lambda env, builder: builder.grub_defaults(GRUB_DEFAULT=None),
        "GRUB_DEFAULT is not set in /etc/default/grub, so GRUB starts the first entry, not the "
        "saved one",
    ),
    "no-file": (
        lambda env, builder: builder.remove("/etc/default/grub"),
        "GRUB_DEFAULT is not set in /etc/default/grub, so GRUB starts the first entry, not the "
        "saved one",
    ),
    "broken-file": (_set_grub('GRUB_DEFAULT="saved\n'), "/etc/default/grub could not be read"),
}
SAVED_ADVICE = (
    "Set GRUB_DEFAULT=saved in /etc/default/grub, and check that GRUB_CMDLINE_LINUX there has "
    "all kernel parameters that you need, because the next command writes those of every boot "
    "entry anew from this file. Then run 'sudo grub2-mkconfig -o /etc/grub2.cfg'."
)


@pytest.mark.parametrize("name", sorted(GRUB_DEFAULTS))
def test_bluevm_hostinspect_grub_default(tmp_path, name):
    # grubby names the saved entry whatever GRUB_DEFAULT is, so its answer
    # says nothing about the next start then
    prepare, error = GRUB_DEFAULTS[name]
    env, builder = _host(tmp_path)
    builder.default_entry(MIDDLE)
    prepare(env, builder)
    boot = hostinspect.boot_snapshot(env)
    assert (boot.default_index, boot.default_error) == (None, error)
    # Nor does it show the reason, so the advice must not be to call it
    repair = "Repair /etc/default/grub: a shell cannot read it."
    assert boot.default_advice == (repair if name == "broken-file" else SAVED_ADVICE)
    # The entries are read all the same, and grubby is not asked for the index
    assert [entry.kernel for entry in boot.entries][-1] == RESCUE_KERNEL
    assert ["/usr/bin/grubby", "--default-index"] not in env.runner.calls
    # Without root the reason is another one
    user = hostinspect.boot_snapshot(fakes.make_env(tmp_path, euid=1000))
    assert (user.default_error, user.default_advice) == ("needs root", None)
    # Whoever follows the advice has a default entry
    builder.grub_defaults(GRUB_DEFAULT="saved")
    boot = hostinspect.boot_snapshot(env)
    assert (boot.default_index, boot.default_error, boot.default_advice) == (1, None, None)


def test_bluevm_hostinspect_grub_savedefault(tmp_path):
    env, builder = _host(tmp_path)
    builder.default_entry(MIDDLE)
    for value, notes in (("true", 1), ("false", 0), ("", 0), ("True", 0)):
        builder.grub_defaults(GRUB_SAVEDEFAULT=value)
        boot = hostinspect.boot_snapshot(env)
        assert boot.default_index == 1
        assert len(boot.notes) == notes, value
        # The note is about the default entry, and hides no reason
        assert boot.complete
    builder.grub_defaults(GRUB_SAVEDEFAULT="true")
    assert hostinspect.boot_snapshot(env).notes == [
        "GRUB_SAVEDEFAULT is true in /etc/default/grub: an entry that is started by hand in the "
        "boot menu becomes the default entry."
    ]
    # GRUB does not start the saved entry then, so nothing changes
    builder.grub_defaults(GRUB_SAVEDEFAULT="true", GRUB_DEFAULT="0")
    assert not hostinspect.boot_snapshot(env).notes


@pytest.mark.parametrize(
    ("default", "index"), [(None, 0), (NEWEST, 0), (MIDDLE, 1), (OLDEST, 2), ("rescue", 3)]
)
def test_bluevm_hostinspect_default_entry(tmp_path, default, index):
    env, builder = _host(tmp_path)
    if default:
        builder.default_entry(default)
    boot = hostinspect.boot_snapshot(env)
    assert (boot.default_index, boot.default_error) == (index, None)
    kver = RESCUE_KVER if default == "rescue" else default or NEWEST
    assert boot.entries[boot.default_index].kernel == "/boot/vmlinuz-" + kver
    assert not boot.reasons


def _grubby_answers(answer):
    """A grubby whose --default-index prints ``answer``"""

    def prepare(env, _builder):
        def grubby(argv, input_bytes):
            if argv[1:] == ["--default-index"]:
                return fakes.command_result(argv, 0, answer)
            return fakes.FakeGrubby(env)(argv, input_bytes)

        env.runner.handlers["grubby"] = grubby

    return prepare


def _grubby_hangs(call, stderr=""):
    """A grubby that is stopped by its time limit in ``call``"""

    def prepare(env, _builder):
        def grubby(argv, input_bytes):
            if argv[1:] == [call]:
                raise hostrun.CommandTimeout(fakes.command_result(argv, -15, "", stderr))
            return fakes.FakeGrubby(env)(argv, input_bytes)

        env.runner.handlers["grubby"] = grubby

    return prepare


# name: (prepare(env, builder), entries are read, default_error)
DEFAULT_ERRORS = {
    "default-index-fails": (
        lambda env, builder: fakes.FakeGrubby(env).script(fail=["default-index"]),
        True,
        "/usr/bin/grubby --default-index exited with status 1: "
        "fake grubby: --default-index failed",
    ),
    "info-fails": (
        lambda env, builder: fakes.FakeGrubby(env).script(fail=["info"]),
        False,
        "/usr/bin/grubby --info=ALL exited with status 1: fake grubby: --info=ALL failed",
    ),
    # The failed call is the reason, so nothing is said about GRUB_DEFAULT
    "info-fails-not-saved": (
        lambda env, builder: (
            builder.grub_defaults(GRUB_DEFAULT="0"),
            fakes.FakeGrubby(env).script(fail=["info"]),
        ),
        False,
        "/usr/bin/grubby --info=ALL exited with status 1: fake grubby: --info=ALL failed",
    ),
    "info-hangs": (
        _grubby_hangs("--info=ALL", "slow \x1b\n"),
        False,
        "/usr/bin/grubby --info=ALL did not finish in time: slow \\x1b",
    ),
    "default-index-hangs": (
        _grubby_hangs("--default-index"),
        True,
        "/usr/bin/grubby --default-index did not finish in time",
    ),
    "names-no-entry": (
        lambda env, builder: builder.default_entry("6.1.0-gone"),
        True,
        "the saved default entry names no boot entry",
    ),
    "past-the-end": (_grubby_answers("4\n"), True, "index 4 names no entry"),
    "negative": (
        _grubby_answers("-1\n"),
        True,
        "grubby --default-index printed no index: '-1'",
    ),
    "empty": (_grubby_answers(""), True, "the saved default entry names no boot entry"),
    "junk": (
        _grubby_answers("0\nx\x1b"),
        True,
        "grubby --default-index printed no index: '0\\x0ax\\x1b'",
    ),
    "no-grubby": (
        lambda env, builder: builder.remove("/usr/bin/grubby"),
        False,
        "grubby is missing, or it is not a file in /usr/bin or /usr/sbin that only root can "
        "change.",
    ),
    "sdubby": (
        lambda env, builder: _owner(env, "sdubby"),
        False,
        "grubby was not run on this boot setup (sdubby)",
    ),
    "ostree": (
        lambda env, builder: builder.write("/run/ostree-booted", ""),
        False,
        "grubby was not run on this boot setup (ostree)",
    ),
    "not-rpm": (
        lambda env, builder: _owner(env, None),
        False,
        "grubby was not run on this boot setup (not-rpm)",
    ),
}


@pytest.mark.parametrize("name", sorted(DEFAULT_ERRORS))
def test_bluevm_hostinspect_default_error(tmp_path, name):
    # As root default_index None always comes with its reason (R7-T-02)
    prepare, readable, error = DEFAULT_ERRORS[name]
    env, builder = _host(tmp_path)
    prepare(env, builder)
    boot = hostinspect.boot_snapshot(env)
    assert boot.default_index is None
    assert boot.default_error == error
    # Nothing in /etc/default/grub is the reason
    assert boot.default_advice is None
    assert (boot.entries is not None) is readable
    # The world-readable facts are there all the same
    assert [kernel.kver for kernel in boot.kernels] == [NEWEST, MIDDLE, OLDEST]
    assert boot.rescue.entry_id == (RESCUE_ID if readable else None)


@pytest.mark.parametrize("name", ["no-grubby", "sdubby", "ostree", "not-rpm"])
def test_bluevm_hostinspect_foreign_grubby_not_run(tmp_path, name):
    env, builder = _host(tmp_path)
    DEFAULT_ERRORS[name][0](env, builder)
    env.runner.handlers["grubby"] = _must_not_run
    assert hostinspect.boot_snapshot(env).entries is None


def test_bluevm_hostinspect_rescue(tmp_path):
    env, builder = _host(tmp_path)
    builder.remove("/boot/initramfs-%s.img" % RESCUE_KVER)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kernel, rescue.image_exists, rescue.entry_id) == (
        RESCUE_KERNEL,
        False,
        RESCUE_ID,
    )
    # An older rescue kernel without an entry, but with an image
    old = "0-rescue-0000"
    builder.write("/boot/vmlinuz-" + old, "")
    builder.write("/boot/initramfs-%s.img" % old, "", mode=0o600)
    assert hostinspect.boot_snapshot(env).rescue.kernel == RESCUE_KERNEL
    builder.remove("/boot/loader/entries/%s.conf" % RESCUE_ID)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kernel, rescue.image_exists, rescue.entry_id) == (
        "/boot/vmlinuz-" + old,
        True,
        None,
    )
    for name in ("/boot/vmlinuz-" + old, RESCUE_KERNEL):
        builder.remove(name)
    assert hostinspect.boot_snapshot(env).rescue is None


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_hostinspect_rescue_starts(tmp_path, euid):
    # The rescue kernel is a copy of the kernel that was installed first.
    # When dnf has removed that one, the entry ends in emergency mode
    env, builder = _host(tmp_path, euid=euid)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kver, rescue.modules_exist, rescue.starts) == (OLDEST, True, True)
    builder.remove("/boot/initramfs-%s.img" % RESCUE_KVER)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.image_exists, rescue.modules_exist, rescue.starts) == (False, True, False)

    builder.rescue()
    builder.remove("/usr/lib/modules/%s/modules.dep" % OLDEST)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kver, rescue.image_exists) == (OLDEST, True)
    assert (rescue.modules_exist, rescue.starts) == (False, False)
    # Made again by hand, from the running kernel
    builder.rescue(kver=NEWEST)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kver, rescue.starts) == (NEWEST, True)


def test_bluevm_hostinspect_rescue_prefers_one_that_starts(tmp_path):
    # Neither has an entry; "0-rescue-0000" comes first in the directory
    env, builder = _host(tmp_path)
    builder.remove("/boot/loader/entries/%s.conf" % RESCUE_ID)
    builder.write("/boot/vmlinuz-0-rescue-0000", fakes.kernel_head("6.1.0-1.fc45.x86_64"))
    builder.write("/boot/initramfs-0-rescue-0000.img", "", mode=0o600)
    assert hostinspect.boot_snapshot(env).rescue.kernel == RESCUE_KERNEL
    # An entry counts more: the other cannot be chosen in the boot menu
    builder.remove(RESCUE_KERNEL)
    builder.rescue(kver="6.1.0-1.fc45.x86_64")
    builder.write("/boot/vmlinuz-0-rescue-0000", fakes.kernel_head(NEWEST))
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kernel, rescue.starts) == (RESCUE_KERNEL, False)


KERNEL_HEADS = {
    "a text at the start of the second sector's range": (fakes.kernel_head(NEWEST, 0x210), NEWEST),
    "a text that starts at the last place": (fakes.kernel_head(NEWEST, 0x200 + 0xFFFF), NEWEST),
    "nothing behind the version": (fakes.kernel_head("")[:0x300] + NEWEST.encode(), NEWEST),
    "an empty file": (b"", None),
    "another kind of file": (b"\x7fELF" + bytes(0x10400), None),
    "no magic number": (fakes.kernel_head(NEWEST).replace(b"HdrS", b"HdrT"), None),
    "no place for the text": (
        fakes.kernel_head(NEWEST)[:0x20E] + bytes(2) + fakes.kernel_head(NEWEST)[0x210:],
        None,
    ),
    "a file that ends before the text": (fakes.kernel_head(NEWEST)[:0x300], None),
    "a file that ends in the header": (fakes.kernel_head(NEWEST)[:0x20F], None),
    "an empty text": (fakes.kernel_head(NEWEST)[:0x300] + b"\0" + NEWEST.encode(), None),
    "a path": (fakes.kernel_head("../../tmp/x"), None),
    "an option": (fakes.kernel_head("-r"), None),
    "a control character": (fakes.kernel_head("6.18.1\x1b[2J"), None),
    "no ASCII": (fakes.kernel_head("6.18.1\u00e9"), None),
}


@pytest.mark.parametrize("name", KERNEL_HEADS)
def test_bluevm_hostinspect_rescue_header(tmp_path, caplog, name):
    head, kver = KERNEL_HEADS[name]
    env, builder = _host(tmp_path, euid=1000)
    builder.write(RESCUE_KERNEL, head, mode=0o755)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kver, rescue.modules_exist, rescue.starts) == (kver, bool(kver), bool(kver))
    assert rescue.image_exists
    unusual = name in ("a path", "an option", "a control character", "no ASCII", "an empty text")
    unusual = unusual or name == "a file that ends before the text"
    warnings = _warnings(caplog)
    assert len(warnings) == unusual
    assert not unusual or "of the header of " + RESCUE_KERNEL in warnings[0]
    assert "\x1b" not in "".join(warnings)


def test_bluevm_hostinspect_rescue_header_read(tmp_path, monkeypatch):
    # The real file has 19 MB: only its start is read, once per snapshot
    env, builder = _host(tmp_path)
    read = env.hostfs.read_bytes
    seen = []

    def read_bytes(hostpath, limit=None):
        data = read(hostpath, limit)
        if hostpath == RESCUE_KERNEL:
            seen.append(len(data))
        return data

    monkeypatch.setattr(env.hostfs, "read_bytes", read_bytes)
    builder.write(RESCUE_KERNEL, fakes.kernel_head(NEWEST) + bytes(1 << 20), mode=0o755)
    assert hostinspect.boot_snapshot(env).rescue.kver == NEWEST
    assert len(seen) == 1
    assert seen[0] < 1 << 17

    def failing(hostpath, limit=None):
        if hostpath == RESCUE_KERNEL:
            raise OSError(errno.EIO, os.strerror(errno.EIO), hostpath)
        return read(hostpath, limit)

    monkeypatch.setattr(env.hostfs, "read_bytes", failing)
    rescue = hostinspect.boot_snapshot(env).rescue
    assert (rescue.kver, rescue.modules_exist, rescue.starts) == (None, False, False)


def test_bluevm_hostinspect_installed_kernels(tmp_path, caplog):
    env, builder = _tree(tmp_path, euid=1000)
    assert hostinspect.installed_kernels(env.hostfs) == []
    builder.symlink("/lib", "/usr/lib")
    # Newest first by the mtime of vmlinuz; equal ones by version, as numbers
    builder.kernel("6.17.4-300.fc45.x86_64", mtime=2000)
    builder.kernel("6.9.12-200.fc45.x86_64", mtime=2000)
    builder.kernel("6.17.4-301.fc45.x86_64", mtime=2000)
    builder.kernel("6.2.0-1.fc45.x86_64", mtime=3000, image=False)
    builder.kernel("6.18.1-300.fc45.x86_64", mtime=1000)
    builder.rescue()
    # Not installed: no modules, or no kernel image
    builder.write("/boot/vmlinuz-6.30.0-1", "")
    builder.write("/usr/lib/modules/6.31.0-1/modules.dep", "")
    # Other files, and an image that is not a regular file
    builder.write("/boot/.vmlinuz-6.17.4-300.fc45.x86_64.hmac", "")
    builder.write("/boot/xvmlinuz-6.17.4-300.fc45.x86_64", "")
    builder.remove("/boot/initramfs-6.18.1-300.fc45.x86_64.img")
    builder.symlink("/boot/initramfs-6.18.1-300.fc45.x86_64.img", "/boot/elsewhere")
    found = hostinspect.installed_kernels(env.hostfs)
    size = len(b"fake initramfs")
    assert [(kernel.kver, kernel.image_exists, kernel.size) for kernel in found] == [
        ("6.2.0-1.fc45.x86_64", False, None),
        ("6.17.4-301.fc45.x86_64", True, size),
        ("6.17.4-300.fc45.x86_64", True, size),
        ("6.9.12-200.fc45.x86_64", True, size),
        ("6.18.1-300.fc45.x86_64", False, None),
    ]
    assert found[1].image == "/boot/initramfs-6.17.4-301.fc45.x86_64.img"
    assert _warnings(caplog) == []


def test_bluevm_hostinspect_kernel_names(tmp_path, caplog):
    # Names that could be an option or leave a path are reported and never
    # passed on (T-19)
    env, builder = _tree(tmp_path)
    for kver in ("-6.1.0", "6.1.0 x", "6.1.0\x1b", "x" * 129, ".", ".."):
        builder.write("/boot/vmlinuz-" + kver, "")
        if kver not in (".", ".."):
            builder.write("/lib/modules/%s/modules.dep" % kver, "")
        assert not hostinspect.valid_kver(kver)
        assert not hostinspect.kernel_present(env.hostfs, kver)
    builder.write("/boot/vmlinuz-0-rescue-a b", "")
    assert hostinspect.installed_kernels(env.hostfs) == []
    reported = _warnings(caplog)
    assert len(reported) == 6
    assert "Ignoring the unexpected value '-6.1.0' of /boot/vmlinuz-*" in reported
    assert "Ignoring the unexpected value '6.1.0\\x1b' of /boot/vmlinuz-*" in reported
    assert hostinspect.boot_snapshot(env).rescue is None
    assert "Ignoring the unexpected value '0-rescue-a b' of /boot/vmlinuz-*" in _warnings(caplog)
    for kver in ("6.18.1-300.fc45.x86_64", "6.18.0~rc1+debug^20261201", "x" * 128, "a-b_c"):
        assert hostinspect.valid_kver(kver)


def test_bluevm_hostinspect_kernel_present(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    assert hostinspect.kernel_present(env.hostfs, MIDDLE)
    assert not hostinspect.kernel_present(env.hostfs, "6.1.0-1")
    builder.remove("/usr/lib/modules/%s/modules.dep" % MIDDLE)
    assert not hostinspect.kernel_present(env.hostfs, MIDDLE)
    builder.remove("/boot/vmlinuz-" + OLDEST)
    assert not hostinspect.kernel_present(env.hostfs, OLDEST)


###############
# PCI devices #
###############


def _facts(info):
    """The fields of a PCIDeviceInfo that sysfs and libvirt both know"""
    return (
        info.name,
        str(info.address),
        info.vendor_id,
        info.product_id,
        info.pci_class,
        info.iommu_group,
        info.iommu_members,
    )


def test_bluevm_hostinspect_pci_devices(tmp_path, caplog):
    env, _builder = _host(tmp_path, euid=1000)
    devices = hostinspect.pci_devices(env.hostfs)
    assert list(devices) == sorted(devices)
    # The reference host and bluevm-ref.xml are the same machine (T-20)
    conn = fakes.reference_connect()()
    from_libvirt = detect.read_pci_devices(conn)
    assert {a: _facts(info) for a, info in devices.items()} == {
        a: _facts(info) for a, info in from_libvirt.items()
    }
    rtx = devices[RTX]
    assert (rtx.vendor_id, rtx.product_id, rtx.pci_class) == (0x10DE, 0x2482, 0x030000)
    assert (rtx.driver, rtx.driver_known) == ("nouveau", True)
    assert [str(address) for address in rtx.iommu_members] == [
        "0000:00:01.0",
        "0000:00:01.1",
        "0000:01:00.0",
        "0000:01:00.1",
    ]
    gpus = {gpu.address: gpu for gpu in detect.gpus_from_devices(devices)}
    assert sorted(gpus) == [RTX, IGPU]
    assert (gpus[RTX].kind, gpus[RTX].iommu_status) == (detect.GPU_NVIDIA, detect.IOMMU_READY)
    assert [func.address for func in gpus[RTX].functions] == [RTX, RTX_AUDIO]
    assert gpus[IGPU].kind == detect.GPU_IGPU
    assert _warnings(caplog) == []


def test_bluevm_hostinspect_pci_devices_no_driver(tmp_path, monkeypatch):
    monkeypatch.setattr(fakes, "CONFIGURED_STATE", [])
    env, _builder = _host(tmp_path, fresh=False)
    info = hostinspect.pci_devices(env.hostfs)[RTX_AUDIO]
    # "no driver", not "unknown"
    assert (info.driver, info.driver_known) == (None, True)
    # A host without PCI devices
    empty, _unused = _tree(tmp_path / "empty")
    assert not hostinspect.pci_devices(empty.hostfs)


def test_bluevm_hostinspect_pci_devices_real_pc(tmp_path):
    # The devices of the real reference PC, rebuilt in sysfs from their node
    # device XML, give the same facts and GPUs as libvirt
    path = os.path.join(utils.DATADIR, "testdriver", "bluevm-b550.xml")
    env, builder = _tree(tmp_path)
    groups = {}
    for device in ET.parse(path).getroot().iter("device"):
        cap = device.find("capability[@type='pci']")
        if cap is None:
            continue
        numbers = [int(cap.findtext(name)) for name in ("domain", "bus", "slot", "function")]
        bdf = str(PCIAddress(*numbers))
        builder.pci(
            bdf,
            int(cap.find("vendor").get("id"), 16),
            int(cap.find("product").get("id"), 16),
            int(cap.findtext("class"), 16),
            driver=device.findtext("driver/name"),
        )
        group = cap.find("iommuGroup")
        if group is not None:
            groups.setdefault(int(group.get("number")), []).append(bdf)
    for number, bdfs in groups.items():
        builder.iommu_group(number, bdfs)
    devices = hostinspect.pci_devices(env.hostfs)
    assert len(devices) == 35
    from_libvirt = detect.read_pci_devices(utils.URIs.openconn("test://" + path))
    assert {a: _facts(info) for a, info in devices.items()} == {
        a: _facts(info) for a, info in from_libvirt.items()
    }
    gpus = detect.gpus_from_devices(devices)
    assert [(str(gpu.address), gpu.kind, gpu.iommu_status) for gpu in gpus] == [
        (str(gpu.address), gpu.kind, gpu.iommu_status)
        for gpu in detect.gpus_from_devices(from_libvirt)
    ]
    assert (gpus[0].address, gpus[0].iommu_status) == (RTX, detect.IOMMU_READY)


def test_bluevm_hostinspect_pci_values(tmp_path, caplog):
    # Values without the expected form are reported and never passed on (T-19)
    env, builder = _host(tmp_path)
    devdir = builder.devpaths[fakes.SysfsBuilder.RTX]
    names = ["junk", "01:00.0", "0000:01:00.8", "0000:01:20.0", "0000:01:00.0x"]
    for name in names:
        builder.mkdir("/sys/bus/pci/devices/" + name)
    before = len(hostinspect.pci_devices(env.hostfs))
    assert before == len(builder.devpaths)
    reported = _warnings(caplog)
    assert sorted(reported) == sorted(
        "Ignoring the unexpected value '%s' of /sys/bus/pci/devices" % name for name in names
    )
    for name in names:
        builder.remove("/sys/bus/pci/devices/" + name)

    for text in ("10de", "0x10DE", "0x10de0", "0x10d", "0x10de 0x1", "", "-0x10de"):
        builder.write(devdir + "/vendor", text + "\n")
        builder.write(devdir + "/device", text + "\n")
        builder.write(devdir + "/class", text + "\n")
        info = hostinspect.pci_devices(env.hostfs)[RTX]
        assert (info.vendor_id, info.product_id, info.pci_class) == (None, None, None), text
        assert len(_warnings(caplog)) == 3
        state = hostinspect.function_state(env.hostfs, RTX)
        assert (state.vendor_id, state.device_id, state.pci_class) == (None, None, None), text
        assert len(_warnings(caplog)) == 3
    builder.write(devdir + "/class", "0x030000\n")
    assert hostinspect.pci_devices(env.hostfs)[RTX].pci_class == 0x030000
    for name in ("vendor", "device", "class"):
        builder.remove(devdir + "/" + name)
    caplog.clear()
    assert hostinspect.pci_devices(env.hostfs)[RTX].vendor_id is None
    assert _warnings(caplog) == []


def test_bluevm_hostinspect_pci_groups(tmp_path, caplog):
    env, builder = _host(tmp_path)
    # A platform device can share a group with PCI devices; it is no warning
    builder.symlink(
        "/sys/kernel/iommu_groups/1/devices/AMDI0095:00", "/sys/devices/platform/AMDI0095:00"
    )
    devices = hostinspect.pci_devices(env.hostfs)
    assert len(devices[RTX].iommu_members) == 4
    assert _warnings(caplog) == []
    # A device without a group, or with a link that names none
    devdir = builder.devpaths[fakes.SysfsBuilder.RTX]
    for target in (None, "/sys/kernel/iommu_groups/x"):
        builder.remove(devdir + "/iommu_group")
        if target:
            builder.symlink(devdir + "/iommu_group", target)
        info = hostinspect.pci_devices(env.hostfs)[RTX]
        assert (info.iommu_group, info.iommu_members) == (None, [])
        assert hostinspect.function_state(env.hostfs, RTX).iommu_group is None


def test_bluevm_hostinspect_function_state(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    state = hostinspect.function_state(env.hostfs, RTX)
    assert state.address == RTX
    assert (state.vendor_id, state.device_id, state.pci_class) == (0x10DE, 0x2482, 0x030000)
    assert (state.driver, state.module) == ("nouveau", "nouveau")
    assert state.boot_vga is False
    assert state.drm_nodes == ["card1", "renderD129"]
    assert state.dev_nodes == ["/dev/dri/card1", "/dev/dri/renderD129"]
    assert state.iommu_group == 1
    assert state.modalias == "pci:v000010DEd00002482sv00000000sd00000000bc03sc00i00"
    igpu = hostinspect.function_state(env.hostfs, IGPU)
    assert (igpu.boot_vga, igpu.driver, igpu.module) == (True, "amdgpu", "amdgpu")
    # The audio function: no boot_vga file, no DRM node
    audio = hostinspect.function_state(env.hostfs, "01:00.1")
    assert audio.address == RTX_AUDIO
    assert (audio.boot_vga, audio.drm_nodes, audio.dev_nodes) == (None, [], [])
    # A driver without a module directory is built in
    bridge = hostinspect.function_state(env.hostfs, "0000:00:01.1")
    assert (bridge.driver, bridge.module) == ("pcieport", None)
    # A DRM node without a device file, and other names below drm/
    builder.remove("/dev/dri/card1")
    devdir = builder.devpaths[fakes.SysfsBuilder.RTX]
    builder.mkdir(devdir + "/drm/controlD64")
    state = hostinspect.function_state(env.hostfs, RTX)
    assert state.drm_nodes == ["card1", "renderD129"]
    assert state.dev_nodes == ["/dev/dri/renderD129"]
    # Not in sysfs, and not an address
    assert hostinspect.function_state(env.hostfs, "0000:05:00.0") is None
    with pytest.raises(ValueError, match="Invalid PCI address"):
        hostinspect.function_state(env.hostfs, "../../etc")


def test_bluevm_hostinspect_function_state_unbound(tmp_path, monkeypatch):
    monkeypatch.setattr(fakes, "CONFIGURED_STATE", [])
    env, _builder = _host(tmp_path, fresh=False)
    state = hostinspect.function_state(env.hostfs, RTX)
    assert (state.driver, state.module, state.drm_nodes, state.dev_nodes) == (None, None, [], [])


def test_bluevm_hostinspect_function_state_names(tmp_path, caplog):
    # modprobe gets the modalias, and the configuration files the module name
    env, builder = _host(tmp_path)
    devdir = builder.devpaths[fakes.SysfsBuilder.RTX]
    for modalias in (
        "usb:v046DpC52B",
        "pci:v000010DE d0",
        "-R",
        "pci:",
        "pci:v1;x",
        "x pci:v1",
        "pci:v1\npci:v2",
    ):
        builder.write(devdir + "/modalias", modalias + "\n")
        assert hostinspect.function_state(env.hostfs, RTX).modalias is None, modalias
        assert len(_warnings(caplog)) == 1
    builder.write(devdir + "/modalias", "pci:v000010DEd*sv*\n")
    assert hostinspect.function_state(env.hostfs, RTX).modalias == "pci:v000010DEd*sv*"
    for module in ("Nouveau", "a b", "x" * 65, "nou.veau"):
        builder.bind(fakes.SysfsBuilder.RTX, "nouveau", module)
        assert hostinspect.function_state(env.hostfs, RTX).module is None, module
        assert len(_warnings(caplog)) == 1
    builder.bind(fakes.SysfsBuilder.RTX, "nouveau", "snd_hda-1")
    assert hostinspect.function_state(env.hostfs, RTX).module == "snd_hda-1"
    builder.write(devdir + "/boot_vga", "2\n")
    assert hostinspect.function_state(env.hostfs, RTX).boot_vga is None


def test_bluevm_hostinspect_drm_connectors(tmp_path):
    env, builder = _host(tmp_path, euid=1000)

    def found():
        return [
            (item.card, item.name, item.status, item.address)
            for item in hostinspect.drm_connectors(env.hostfs)
        ]

    assert found() == [
        ("card0", "HDMI-A-1", "connected", IGPU),
        ("card1", "DP-1", "disconnected", RTX),
    ]
    # A display that is not a PCI device, one without a status file, and one
    # whose card is gone
    platform = "/sys/devices/platform/simple-framebuffer.0/drm/card2"
    builder.write(platform + "/card2-Unknown-1/status", "connected\n")
    builder.symlink("/sys/class/drm/card2", platform)
    builder.symlink("/sys/class/drm/card2-Unknown-1", platform + "/card2-Unknown-1")
    builder.drm_connector("card1", "HDMI-A-2", "unknown", fakes.SysfsBuilder.RTX)
    builder.remove(builder.devpaths[fakes.SysfsBuilder.RTX] + "/drm/card1/card1-DP-1/status")
    builder.symlink("/sys/class/drm/card7-DP-9", "/sys/devices/gone")
    builder.write("/sys/class/drm/version", "drm 1.1.0\n")
    assert found() == [
        ("card0", "HDMI-A-1", "connected", IGPU),
        ("card1", "DP-1", "unknown", RTX),
        ("card1", "HDMI-A-2", "unknown", RTX),
        ("card2", "Unknown-1", "connected", None),
        ("card7", "DP-9", "unknown", None),
    ]


def test_bluevm_hostinspect_holders(tmp_path):
    env, builder = _host(tmp_path)
    nodes = ["/dev/dri/card1", "/dev/dri/renderD129"]
    assert hostinspect.holders(env, nodes) == []
    _process(builder, 1200, "gnome-shell", fds=["/dev/null", "/dev/dri/card1", "/dev/dri/card1"])
    _process(builder, 90, "Xorg", fds=["/x", "/dev/dri/renderD129", "/dev/dri/card1"])
    _process(builder, 300, "other", fds=["/dev/dri/card0", "socket:[123]", "/dev/dri/card11"])
    # Ended between the listing and the read: no fd directory, no comm
    _process(builder, 301, "gone")
    _process(builder, 302, None, fds=["/dev/dri/card1"])
    # The first descriptor was closed since the listing: no readable link
    builder.remove("/proc/90/fd/0")
    builder.write("/proc/90/fd/0", "")
    # Not processes
    builder.write("/proc/self/fd/0", "")
    found = hostinspect.holders(env, nodes)
    assert [(holder.pid, holder.comm, holder.path) for holder in found] == [
        (90, "Xorg", "/dev/dri/card1"),
        (90, "Xorg", "/dev/dri/renderD129"),
        (302, None, "/dev/dri/card1"),
        (1200, "gnome-shell", "/dev/dri/card1"),
    ]
    assert hostinspect.holders(env, []) == []


def test_bluevm_hostinspect_holders_unprivileged(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    _process(builder, 90, "Xorg", fds=["/dev/dri/card1"])
    assert hostinspect.holders(env, ["/dev/dri/card1"]) is None


###########
# SELinux #
###########


@pytest.mark.parametrize(
    ("content", "expected", "reported"),
    [
        ("1", "enforcing", False),
        ("1\n", "enforcing", False),
        ("0", "permissive", False),
        ("", "enforcing", True),
        ("2", "enforcing", True),
        ("disabled", "enforcing", True),
        (b"\xff0", "enforcing", True),
    ],
)
def test_bluevm_hostinspect_selinux_state(tmp_path, caplog, content, expected, reported):
    env, builder = _tree(tmp_path, euid=1000)
    builder.write("/sys/fs/selinux/enforce", content)
    assert hostinspect.selinux_state(env.hostfs) == expected
    assert bool(_warnings(caplog)) is reported


def test_bluevm_hostinspect_selinux_state_missing(tmp_path, caplog):
    # Only a missing file means "disabled" (R5-S-09)
    env, builder = _tree(tmp_path)
    assert hostinspect.selinux_state(env.hostfs) == "disabled"
    builder.mkdir("/sys/fs/selinux")
    assert hostinspect.selinux_state(env.hostfs) == "disabled"
    assert _warnings(caplog) == []
    builder.mkdir("/sys/fs/selinux/enforce")
    assert hostinspect.selinux_state(env.hostfs) == "enforcing"
    assert "assuming enforcing" in _warnings(caplog)[0]
    builder.remove("/sys/fs/selinux")
    builder.write("/sys/fs/selinux", "")
    assert hostinspect.selinux_state(env.hostfs) == "enforcing"


class _Policy:
    """
    A scripted policy: the domain that exec enters, and per
    (source, target, class) the denied permissions; ``permissive`` holds the
    permissive source contexts, and ``silent`` the (source, class) or
    (source, class, permission) without an answer. Every query is recorded.
    """

    def __init__(self, domain=CALLER, denied=None, permissive=(), silent=()):
        self.domain = domain
        self.denied = denied or {}
        self.permissive = permissive
        self.silent = silent
        self.queries = []

    def create(self, scon, tcon, tclass):
        self.queries.append((scon, tcon, tclass))
        return self.domain

    def access(self, scon, tcon, tclass, perms):
        self.queries.append((scon, tcon, tclass, tuple(perms)))
        if {(scon, tclass), (scon, tclass, *perms)} & set(self.silent):
            return None
        denied = self.denied.get((scon, tcon, tclass), ())
        denied = [perm for perm in perms if perm in denied]
        return hostrun.AccessDecision(denied, permissive=scon in self.permissive)

    def decide(self, tmp_path):
        env = fakes.make_env(
            tmp_path, euid=1000, selinux_access=self.access, selinux_create=self.create
        )
        decision = hostinspect.hook_exec_access(env)
        if decision is not None:
            # A denial that nobody asked for would prove nothing
            for query, denied in self.denied.items():
                asked = [perm for item in self.queries if item[:3] == query for perm in item[3]]
                assert set(denied) <= set(asked), "the check never asks for %s" % (denied,)
        return decision


def _as_tuple(decision):
    """What the decision says; exec_map and exec_selinuxfs test "unneeded" """
    return (
        decision.allowed,
        decision.denied,
        decision.permissive,
        decision.domain,
        decision.verified,
    )


def test_bluevm_hostinspect_exec_no_transition(tmp_path):
    policy = _Policy()
    assert _as_tuple(policy.decide(tmp_path)) == (True, [], False, "virtqemud_t", True)
    assert policy.queries == [
        (CALLER, HOOK, "process"),
        (CALLER, HOOK, "file", ("execute", "execute_no_trans", "read", "open", "getattr")),
        (CALLER, HOOK, "file", ("map",)),
    ]
    # Every permission counts, execute_no_trans as well (S-NF-06)
    for perm in policy.queries[1][3]:
        denied = {(CALLER, HOOK, "file"): (perm,)}
        decision = _Policy(denied=denied).decide(tmp_path)
        assert _as_tuple(decision) == (False, ["file:" + perm], False, "virtqemud_t", True)
        decision = _Policy(denied=denied, permissive=[CALLER]).decide(tmp_path)
        assert _as_tuple(decision) == (False, ["file:" + perm], True, "virtqemud_t", True)
    # A permissive domain without a denial changes nothing
    decision = _Policy(permissive=[CALLER]).decide(tmp_path)
    assert _as_tuple(decision) == (True, [], False, "virtqemud_t", True)


def test_bluevm_hostinspect_exec_transition(tmp_path):
    policy = _Policy(domain=DOMAIN)
    assert _as_tuple(policy.decide(tmp_path)) == (True, [], False, "demo_hook_t", False)
    assert policy.queries == [
        (CALLER, HOOK, "process"),
        (CALLER, HOOK, "file", ("execute", "read", "open", "getattr")),
        (CALLER, DOMAIN, "process", ("transition",)),
        (DOMAIN, HOOK, "file", ("entrypoint", "read", "open", "getattr")),
        (DOMAIN, CALLER, "fd", ("use",)),
        (DOMAIN, CALLER, "fifo_file", ("read", "write")),
        (DOMAIN, HOOK, "file", ("map",)),
    ]
    # Each single denial counts, and only its own source domain excuses it
    for scon, tcon, tclass, perms in policy.queries[1:-1]:
        other = DOMAIN if scon == CALLER else CALLER
        for perm in perms:
            denied = {(scon, tcon, tclass): (perm,)}
            name = "%s:%s" % (tclass, perm)
            for permissive, runs in (((), False), ([other], False), ([scon], True)):
                decision = _Policy(DOMAIN, denied, permissive).decide(tmp_path)
                expected = (False, [name], runs, "demo_hook_t", False)
                assert _as_tuple(decision) == expected, (name, permissive)


def test_bluevm_hostinspect_exec_mixed(tmp_path):
    # One enforcing denial is enough; a permission of both domains is named once
    denied = {
        (CALLER, HOOK, "file"): ("open", "getattr"),
        (DOMAIN, HOOK, "file"): ("entrypoint", "open"),
        (DOMAIN, CALLER, "fifo_file"): ("read",),
    }
    names = ["file:open", "file:getattr", "file:entrypoint", "fifo_file:read"]
    for permissive, runs in (([CALLER], False), ([DOMAIN], False), ([CALLER, DOMAIN], True)):
        decision = _Policy(DOMAIN, denied, permissive).decide(tmp_path)
        assert _as_tuple(decision) == (False, names, runs, "demo_hook_t", False)


@pytest.mark.parametrize("domain", [CALLER, DOMAIN])
def test_bluevm_hostinspect_exec_map(tmp_path, domain):
    # Fedora 45 denies "map", and the kernel never asks for it: the decision
    # names it and stays the same, also without an answer to that query
    name = domain.split(":")[2]
    query = (domain, HOOK, "file")
    for permissive in ([], [domain]):
        decision = _Policy(domain, {query: ("map",)}, permissive).decide(tmp_path)
        assert _as_tuple(decision) == (True, [], False, name, domain == CALLER)
        assert decision.unneeded == ["file:map"]
        assert "unneeded=['file:map']" in repr(decision)
        decision = _Policy(domain, {query: ("map", "open")}, permissive).decide(tmp_path)
        expected = (False, ["file:open"], bool(permissive), name, domain == CALLER)
        assert _as_tuple(decision) == expected
        assert decision.unneeded == ["file:map"]
    for silent in ([], [(domain, "file", "map")]):
        decision = _Policy(domain, silent=silent).decide(tmp_path)
        assert _as_tuple(decision) == (True, [], False, name, domain == CALLER)
        assert not decision.unneeded


def test_bluevm_hostinspect_exec_undetermined(tmp_path):
    # No answer from the policy is None, never "allowed"
    for domain in (None, "", "junk", "a:b", "a:b::s0"):
        policy = _Policy(domain=domain)
        assert policy.decide(tmp_path) is None
        assert len(policy.queries) == 1
    assert _Policy(silent=[(CALLER, "file")]).decide(tmp_path) is None
    for silent in ((CALLER, "file"), (CALLER, "process"), (DOMAIN, "file"), (DOMAIN, "fifo_file")):
        assert _Policy(DOMAIN, silent=[silent]).decide(tmp_path) is None
    # Also after a denial
    denied = {(CALLER, HOOK, "file"): ("open",)}
    assert _Policy(DOMAIN, denied, silent=[(DOMAIN, "fd")]).decide(tmp_path) is None


def test_bluevm_hostinspect_exec_selinuxfs(tmp_path):
    # The whole way through SelinuxfsAccess, with scripted selinuxfs answers
    builder = fakes.SysfsBuilder(tmp_path / "root")
    classes = {
        "process": (2, {"transition": 2}),
        # The numbers of the policy of Fedora 45, but for "entrypoint"
        "file": (
            6,
            {
                "read": 2,
                "getattr": 5,
                "map": 11,
                "execute": 15,
                "open": 20,
                "entrypoint": 27,
                "execute_no_trans": 28,
            },
        ),
        "fd": (25, {"use": 1}),
        "fifo_file": (10, {"read": 2, "write": 3}),
    }
    for name, (index, perms) in classes.items():
        base = "/sys/fs/selinux/class/" + name
        builder.write(base + "/index", "%d\n" % index)
        for perm, bit in perms.items():
            builder.write("%s/perms/%s" % (base, perm), "%d\n" % bit)
    scripted = {}

    def transact(path, request):
        scon, _tcon, index = request.decode("ascii").split()
        if path == "/sys/fs/selinux/create":
            assert index == "2"
            return scripted["domain"].encode("ascii") + b"\0"
        assert path == "/sys/fs/selinux/access"
        if "recorded" in scripted:
            return scripted["recorded"]
        allowed = 0xFFFFFFFF & ~scripted.get((scon, int(index)), 0)
        flags = 1 if scon == CALLER else 0
        return ("%x ffffffff 0 ffffffff 3 %x" % (allowed, flags)).encode("ascii")

    query = hostrun.SelinuxfsAccess(HostFS(builder.root), transact)
    env = fakes.make_env(tmp_path, selinux_access=query.access, selinux_create=query.create)

    def decide(domain, **denied):
        scripted.clear()
        scripted["domain"] = domain
        for name, (scon, bit) in denied.items():
            scripted[(scon, classes[name][0])] = 1 << (bit - 1)
        return _as_tuple(hostinspect.hook_exec_access(env))

    assert decide(CALLER) == (True, [], False, "virtqemud_t", True)
    # virtqemud_t is permissive here, as on Fedora 45
    denied = ["file:execute_no_trans"]
    assert decide(CALLER, file=(CALLER, 28)) == (False, denied, True, "virtqemud_t", True)
    assert decide(DOMAIN) == (True, [], False, "demo_hook_t", False)
    assert decide(DOMAIN, fd=(DOMAIN, 1)) == (False, ["fd:use"], False, "demo_hook_t", False)
    # A class that the loaded policy does not define
    builder.remove("/sys/fs/selinux/class/fifo_file")
    scripted.clear()
    scripted["domain"] = DOMAIN
    assert hostinspect.hook_exec_access(env) is None
    # What Fedora 45 answers for the hook, and for a program in /usr/bin
    scripted["domain"] = CALLER
    scripted["recorded"] = b"a0053 ffffffff 0 ffffffff 1 1"
    decision = hostinspect.hook_exec_access(env)
    denied = ["file:execute", "file:execute_no_trans"]
    assert _as_tuple(decision) == (False, denied, True, "virtqemud_t", True)
    assert decision.unneeded == ["file:map"]
    scripted["recorded"] = b"80a4453 ffffffff 0 ffffffff 1 1"
    decision = hostinspect.hook_exec_access(env)
    assert _as_tuple(decision) == (True, [], False, "virtqemud_t", True)
    assert not decision.unneeded


#############################
# Secure Boot and container #
#############################


def test_bluevm_hostinspect_secure_boot_state(tmp_path, caplog):
    env, builder = _tree(tmp_path, euid=1000)

    def state():
        found = hostinspect.secure_boot_state(env.hostfs)
        return found.enabled, found.lockdown

    assert state() == (None, None)
    for enabled in (True, False):
        for mode in ("none", "integrity", "confidentiality"):
            builder.secure_boot(enabled, mode)
            assert state() == (enabled, mode)
    assert _warnings(caplog) == []
    # Only 5 bytes with 0 or 1 at the end are an answer
    variable = "/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
    for data in (b"", b"\x01", b"\x06\0\0\0", b"\x06\0\0\0\x02", b"\x06\0\0\0\x01\x01"):
        builder.write(variable, data)
        assert state() == (None, "confidentiality")
        assert len(_warnings(caplog)) == 1
    builder.remove(variable)
    builder.mkdir(variable)
    builder.write("/sys/kernel/security/lockdown", "none integrity\n")
    assert state() == (None, None)
    assert _warnings(caplog) == []


@pytest.mark.parametrize("euid", [0, 1000])
@pytest.mark.parametrize(
    "marker", ["/run/.containerenv", "/run/.toolboxenv", "/.dockerenv", "/run/systemd/container"]
)
def test_bluevm_hostinspect_container_markers(tmp_path, marker, euid):
    env, builder = _host(tmp_path, euid=euid)
    notes = [NEEDS_ROOT_ENVIRON] if euid else []
    state = hostinspect.container_state(env)
    assert (state.inside, state.evidence, state.notes) == (False, [], notes)
    builder.container_marker(marker)
    state = hostinspect.container_state(env)
    assert (state.inside, state.evidence, state.notes) == (True, [marker], notes)


def test_bluevm_hostinspect_container_environ(tmp_path, monkeypatch):
    env, builder = _host(tmp_path)
    cases = [
        (b"PATH=/bin\0container=podman\0HOME=/\0", ["container=podman in /proc/1/environ"]),
        (b"container=", []),
        (b"PATH=/bin\0xcontainer=lxc\0Container=lxc\0", []),
        (b"", []),
    ]
    for data, evidence in cases:
        builder.write("/proc/1/environ", data, mode=0o400)
        state = hostinspect.container_state(env)
        assert (state.inside, state.evidence, state.notes) == (bool(evidence), evidence, []), data
    # Without root the file is not read, which the denying HostFS would
    # tell, and a note says so
    builder.write("/proc/1/environ", b"container=podman\0", mode=0o400)
    state = hostinspect.container_state(fakes.make_env(tmp_path, euid=1000))
    assert (state.inside, state.notes) == (False, [NEEDS_ROOT_ENVIRON])
    # The evidence is part of a message, so it is translated too
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "_", "<{}>".format)
        assert hostinspect.container_state(env).evidence == [
            "<container=podman in /proc/1/environ>"
        ]
    # As root an error is no "needs root"
    builder.remove("/proc/1/environ")
    builder.mkdir("/proc/1/environ")
    state = hostinspect.container_state(env)
    assert (state.inside, state.evidence, len(state.notes)) == (False, [], 1)
    assert state.notes[0].startswith("Could not check the environment of process 1: ")


##########################
# Processes and services #
##########################


def test_bluevm_hostinspect_package_managers(tmp_path):
    env, builder = _host(tmp_path)
    found = hostinspect.package_managers(env)
    assert (found.busy, found.daemons, found.commands) == ([], [], [])
    # What works on boot files outside the rpm lock; two of them are scripts
    busy = {"kernel-install": "kernel-install", "dracut": "bash", "grubby": "bash"}
    for pid, (comm, program) in enumerate(busy.items(), start=100):
        _process(builder, pid, comm, exe="/usr/bin/" + program)
    # rpm's lock decides about these: the timer of Fedora runs a dnf5
    # several times a day that changes nothing
    commands = {"dnf": "dnf5", "dnf5": "dnf5", "yum": "dnf5", "dnf-3": "python3.15", "rpm": "rpm"}
    for pid, (comm, program) in enumerate(commands.items(), start=150):
        _process(builder, pid, comm, exe="/usr/bin/" + program)
    _process(builder, 200, "packagekitd", exe="/usr/libexec/packagekitd")
    # The kernel cuts comm to 15 characters
    _process(builder, 201, "dnf5daemon-serv", exe="/usr/bin/dnf5daemon-server")
    # Names that only look similar
    for pid, comm in enumerate(["dnf-automatic", "rpmdb", "grub", "packagekit"], start=300):
        _process(builder, pid, comm, exe="/usr/bin/" + comm)
    for euid in (0, 1000):
        found = hostinspect.package_managers(fakes.make_env(tmp_path, euid=euid))
        exe = (lambda path: path) if euid == 0 else (lambda path: None)
        assert found.busy == [
            (pid, comm, exe("/usr/bin/" + program))
            for pid, (comm, program) in enumerate(busy.items(), start=100)
        ]
        assert found.commands == [
            (pid, comm, exe("/usr/bin/" + program))
            for pid, (comm, program) in enumerate(commands.items(), start=150)
        ]
        assert found.daemons == [
            (200, "packagekitd", exe("/usr/libexec/packagekitd")),
            (201, "dnf5daemon-serv", exe("/usr/bin/dnf5daemon-server")),
        ]


def test_bluevm_hostinspect_package_managers_exe(tmp_path):
    # A process can rename itself: root also looks at the executable
    env, builder = _host(tmp_path)
    _process(builder, 8, "worker", exe="/usr/bin/kernel-install")
    _process(builder, 9, "worker", exe="/usr/bin/kernel-install (deleted)")
    _process(builder, 10, "worker", exe="/usr/bin/dnf5")
    _process(builder, 11, "worker", exe="/usr/bin/rpm (deleted)")
    _process(builder, 12, "worker", exe="/usr/bin/dnf5daemon-server")
    _process(builder, 13, "worker", exe="/usr/bin/bash")
    # A kernel thread has no executable; this one ended before the read
    _process(builder, 14, "kworker/0:1")
    builder.mkdir("/proc/15")
    found = hostinspect.package_managers(env)
    assert found.busy == [
        (8, "worker", "/usr/bin/kernel-install"),
        (9, "worker", "/usr/bin/kernel-install (deleted)"),
    ]
    assert found.commands == [
        (10, "worker", "/usr/bin/dnf5"),
        (11, "worker", "/usr/bin/rpm (deleted)"),
    ]
    assert found.daemons == [(12, "worker", "/usr/bin/dnf5daemon-server")]
    # Without root only comm counts, and exe is never read
    _process(builder, 16, "dracut", exe="/usr/bin/bash")
    user = fakes.make_env(tmp_path, euid=1000)
    found = hostinspect.package_managers(user)
    assert (found.busy, found.daemons, found.commands) == ([(16, "dracut", None)], [], [])


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_hostinspect_package_managers_containers(tmp_path, euid):
    # A container has its own files and its own rpm lock. Its processes have
    # a number in each PID namespace below that of the host.
    env, builder = _host(tmp_path, euid=euid)
    names = ["dracut", "grubby", "kernel-install", "dnf5", "rpm", "packagekitd"]
    for pid, comm in enumerate(names, start=500):
        _process(builder, pid, comm, exe="/usr/bin/" + comm, inner=(pid - 499,))
        # A container in a container
        _process(builder, pid + 100, comm, exe="/usr/bin/" + comm, inner=(pid - 300, 7))
    found = hostinspect.package_managers(env)
    assert (found.busy, found.daemons, found.commands) == ([], [], [])
    # The same programs on the host; the last one ended before the read
    for pid, comm in enumerate(names, start=700):
        _process(builder, pid, comm)
    builder.remove("/proc/702/status")
    found = hostinspect.package_managers(env)
    assert found.busy == [(pid, comm, None) for pid, comm in enumerate(names[:3], start=700)]
    assert found.commands == [(703, "dnf5", None), (704, "rpm", None)]
    assert found.daemons == [(705, "packagekitd", None)]


def test_bluevm_hostinspect_package_managers_forged_status(tmp_path):
    # The kernel escapes only line feeds in the name of a process
    env, builder = _host(tmp_path)
    _process(builder, 20, "x\rNSpid:\t1 2", exe="/usr/bin/kernel-install")
    found = hostinspect.package_managers(env)
    assert [pid for pid, _comm, _exe in found.busy] == [20]


def test_bluevm_hostinspect_service_state(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    assert hostinspect.service_state(env, "virtqemud.socket") == (True, True, "")
    assert hostinspect.service_state(env, "libvirtd.service") == (False, False, "")
    assert hostinspect.service_state(env, "nothing.service") == (False, False, "")
    for enabled, active, expected in (
        ("enabled", "inactive", (True, False, "")),
        ("disabled", "active", (False, True, "")),
        ("masked", "inactive", (False, False, "masked")),
        # Its socket stays open until somebody stops it
        ("masked", "active", (False, True, "masked")),
        # Until the next restart only, which ends it by itself
        ("masked-runtime", "inactive", (False, False, "masked-runtime")),
    ):
        units = {"virtqemud.socket": {"enabled": enabled, "active": active}}
        fakes.FakeSystemctl(env).state.save({"units": units, "reloads": []})
        assert hostinspect.service_state(env, "virtqemud.socket") == expected
    # Read-only calls only
    assert {tuple(argv[1:2]) for argv in env.runner.calls} == {("is-enabled",), ("is-active",)}
    builder.remove("/usr/bin/systemctl")
    assert hostinspect.service_state(env, "virtqemud.socket") == (None, None, None)


def test_bluevm_hostinspect_libvirt_version(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    text = fakes.FakeVirtqemud.test_driver_version()
    version = tuple(int(part) for part in text.split("."))
    assert hostinspect.libvirt_version(env) == version
    assert version >= (6, 5, 0)
    fake = fakes.FakeVirtqemud(env)
    fake.set_version("6.4.10")
    assert hostinspect.libvirt_version(env) == (6, 4, 10)
    # The monolithic daemon answers when virtqemud does not
    fake.set_version("7.0.0", daemon="libvirtd")
    assert hostinspect.libvirt_version(env) == (6, 4, 10)
    fake.set_version("missing")
    assert hostinspect.libvirt_version(env) is None
    builder.tool("libvirtd")
    assert hostinspect.libvirt_version(env) == (7, 0, 0)
    fake.set_version("missing", daemon="libvirtd")
    assert hostinspect.libvirt_version(env) is None
    for answer in ("", "virtqemud (libvirt) 12.6\n", "virtqemud 12.6.0\n", "(libvirt) a.b.c"):
        env.runner.handlers["virtqemud"] = lambda argv, _input, text=answer: fakes.command_result(
            argv, 0, text
        )
        assert hostinspect.libvirt_version(env) is None


def test_bluevm_hostinspect_libvirt_packages(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    names = ["libvirt-daemon-kvm", "libvirt-daemon-config-network", "edk2-ovmf", "swtpm-tools"]
    assert hostinspect.libvirt_packages(env) == dict.fromkeys(names, True)
    packages = {"edk2-ovmf": "edk2-ovmf-1-1.noarch"}
    fakes.FakeRpm(env).state.save({"packages": packages, "files": {}})
    assert hostinspect.libvirt_packages(env) == {
        "libvirt-daemon-kvm": False,
        "libvirt-daemon-config-network": False,
        "edk2-ovmf": True,
        "swtpm-tools": False,
    }
    builder.remove("/usr/bin/rpm")
    assert hostinspect.libvirt_packages(env) is None


def test_bluevm_hostinspect_libvirt_group(tmp_path):
    users = {0: ("root", 0), 1000: ("alice", 1000), 1001: ("bob", 980)}
    groups = {"libvirt": (980, ["alice"])}

    def check(expected, nss=None, **kwargs):
        nss = nss or fakes.FakeNSS(users, groups)
        env = fakes.make_env(tmp_path, nss=nss, **kwargs)
        assert hostinspect.libvirt_group(env) == expected

    check((True, True), euid=1000)
    # The primary group counts too
    check((True, True), euid=1001)
    check((True, False), euid=1002)
    check((True, False), euid=0)
    # As root: the user who asked for the run
    check((True, True), environ={"PKEXEC_UID": "1000"})
    check((True, True), environ={"SUDO_UID": "1001"})
    check((True, False), environ={"SUDO_UID": "1002"})
    check((False, False), nss=fakes.FakeNSS(users, {"kvm": (36, [])}), euid=1000)


def test_bluevm_hostinspect_boot_time(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    assert hostinspect.boot_time(env.hostfs) == int(fakes.FIXED_NOW.timestamp()) - 3600
    builder.simulate_reboot(fakes.FIXED_NOW)
    assert hostinspect.boot_time(env.hostfs) == int(fakes.FIXED_NOW.timestamp())
    for text in ("", "cpu 1 2\n", "btime\n", "btime x\n", "btime -5\n", "xbtime 5\n"):
        builder.write("/proc/stat", text)
        assert hostinspect.boot_time(env.hostfs) is None, text
    builder.remove("/proc/stat")
    assert hostinspect.boot_time(env.hostfs) is None


#########################
# The fakes of slice S2 #
#########################


def _grubby(env, *args):
    """Run a changing fake grubby call as a step does"""
    env.active_step = "test"
    try:
        return env.runner.run(["/usr/bin/grubby", *args], mutating=True, check=False)
    finally:
        env.active_step = None


def _options(env):
    """The arguments of every boot entry, without the common ones"""
    entries = hostinspect.boot_snapshot(env).entries
    return [[arg for arg in entry.args if arg not in ENTRY_ARGS] for entry in entries]


def _host_text(builder, hostpath):
    with open(builder.local(hostpath), encoding="utf-8") as f:
        return f.read()


def _entry_text(builder, kver):
    name = "0-rescue" if kver == RESCUE_KVER else kver
    return _host_text(builder, "/boot/loader/entries/%s-%s.conf" % (fakes.MACHINE_ID, name))


def test_bluevm_hostinspect_fake_boot_files(tmp_path):
    # The boot files of a clean Fedora 45: only root can enter the directory,
    # but the files in it are world-readable
    _env, builder = _host(tmp_path)
    directory = "/boot/loader/entries"
    assert stat.S_IMODE(os.stat(builder.local(directory)).st_mode) == 0o700
    for name in os.listdir(builder.local(directory)):
        mode = os.stat(builder.local(directory + "/" + name)).st_mode
        assert stat.S_IMODE(mode) == 0o644, name
    common = ["grub_users $grub_users", "grub_arg --unrestricted", "grub_class fedora", "", ""]
    options = "options " + " ".join(ENTRY_ARGS) + " "
    assert _entry_text(builder, NEWEST).split("\n") == [
        "title Fedora Linux (%s) 45 (Workstation Edition)" % NEWEST,
        "version " + NEWEST,
        "linux /vmlinuz-" + NEWEST,
        "initrd /initramfs-%s.img $tuned_initrd" % NEWEST,
        options,
        *common,
    ]
    rescue = _entry_text(builder, RESCUE_KVER).split("\n")
    assert rescue[3:] == ["initrd /initramfs-%s.img" % RESCUE_KVER, options, *common]
    assert _host_text(builder, "/etc/kernel/cmdline") == " ".join(ENTRY_ARGS) + " \n"
    text = _host_text(builder, "/etc/default/grub")
    assert text.startswith("GRUB_TIMEOUT=5\nGRUB_DISTRIBUTOR=\"$(sed 's, release .*$,,g' ")
    for line in (
        "GRUB_DEFAULT=saved",
        'GRUB_CMDLINE_LINUX="rhgb quiet"',
        "GRUB_ENABLE_BLSCFG=true",
    ):
        assert line in text.split("\n")


def test_bluevm_hostinspect_fake_kernel_update(tmp_path):
    env, builder = _host(tmp_path)
    old = _entry_text(builder, OLDEST)
    rescue = _entry_text(builder, RESCUE_KVER)
    _grubby(env, "--update-kernel=ALL", "--args=x=1")
    # A new builder, like in a test that starts from a recovered tree
    fakes.SysfsBuilder(env.root).simulate_kernel_update("6.18.10-300.fc45.x86_64")
    boot = hostinspect.boot_snapshot(env)
    assert [entry.args[5:] for entry in boot.entries] == [
        ["x=1", "$tuned_params"],
        ["x=1", "$tuned_params"],
        ["x=1", "$tuned_params"],
        ["x=1", "$tuned_params"],
        ["x=1"],
    ]
    # The new kernel is the newest one and the default one
    assert [kernel.kver for kernel in boot.kernels][:2] == ["6.18.10-300.fc45.x86_64", NEWEST]
    assert boot.entries[boot.default_index].kernel == "/boot/vmlinuz-6.18.10-300.fc45.x86_64"
    assert "$tuned_initrd\n" in _entry_text(builder, "6.18.10-300.fc45.x86_64")
    args = " ".join(ENTRY_ARGS) + " x=1"
    assert _entry_text(builder, OLDEST) == old.replace(
        " ".join(ENTRY_ARGS) + " ", args + " $tuned_params"
    )
    assert _entry_text(builder, RESCUE_KVER) == rescue.replace(" ".join(ENTRY_ARGS) + " ", args)
    # The next update leaves the older entries as they are; without
    # /etc/kernel/cmdline its arguments are those of the running kernel
    before = _entry_text(builder, OLDEST)
    builder.remove("/etc/kernel/cmdline")
    builder.simulate_kernel_update("6.18.11-300.fc45.x86_64")
    assert _entry_text(builder, OLDEST) == before
    boot = hostinspect.boot_snapshot(env)
    assert boot.entries[0].args == ENTRY_ARGS + ["$tuned_params"]
    assert boot.etc_kernel_cmdline is None


def test_bluevm_hostinspect_fake_grubby_info(tmp_path):
    # The form of "grubby --info=ALL" (fact F2.5): root= has its own line
    env, _builder = _host(tmp_path)
    lines = env.runner.run(["/usr/bin/grubby", "--info=ALL"]).stdout.split("\n")
    assert lines[:8] == [
        "index=0",
        'kernel="/boot/vmlinuz-%s"' % NEWEST,
        'args="ro rootflags=subvol=root rhgb quiet"',
        'root="UUID=%s"' % fakes.SysfsBuilder.ROOT_UUID,
        'initrd="/boot/initramfs-%s.img $tuned_initrd"' % NEWEST,
        'title="Fedora Linux (%s) 45 (Workstation Edition)"' % NEWEST,
        'id="%s-%s"' % (fakes.MACHINE_ID, NEWEST),
        "index=1",
    ]


def test_bluevm_hostinspect_fake_grubby_args():
    # update_args() of grubby-bls (fact F2.2)
    update = fakes.FakeGrubby.update_args
    assert update(["a=1", "b", "a=2", "a=1"], ["a=1"], []) == ["b", "a=2", "a=1"]
    assert update(["a=1", "b", "a=2", "a"], ["a"], []) == ["b"]
    assert update(["a=1", "b"], ["a=2", "c"], []) == ["a=1", "b"]
    assert update(["a=1", "b", "a=2"], [], ["a=3", "c"]) == ["b", "a=3", "c"]
    assert update(["ab=1", "b"], ["a"], ["b=2"]) == ["ab=1", "b=2"]
    # Removal runs first
    assert update(["a=1", "b"], ["a"], ["a=1"]) == ["b", "a=1"]


def test_bluevm_hostinspect_fake_grubby_update_all(tmp_path):
    env, builder = _host(tmp_path)
    result = _grubby(env, "--update-kernel=ALL", "--args=intel_iommu=on iommu=pt")
    assert (result.returncode, result.stderr) == (0, "")
    assert _options(env) == [["intel_iommu=on", "iommu=pt"]] * 4
    boot = hostinspect.boot_snapshot(env)
    assert boot.etc_kernel_cmdline == ENTRY_ARGS + ["intel_iommu=on", "iommu=pt"]
    assert boot.grub_cmdline_linux == ["rhgb", "quiet", "intel_iommu=on", "iommu=pt"]
    # The other variables and the modes stay
    text = _host_text(builder, "/etc/default/grub")
    assert text.replace(" intel_iommu=on iommu=pt", "") == _defaults_text(builder)
    entry = "/boot/loader/entries/%s-%s.conf" % (fakes.MACHINE_ID, NEWEST)
    assert stat.S_IMODE(os.stat(builder.local(entry)).st_mode) == 0o644
    # The inverse call brings back all arguments
    _grubby(env, "--update-kernel=ALL", "--remove-args=intel_iommu=on iommu=pt")
    assert _options(env) == [[]] * 4
    assert hostinspect.etc_cmdline(env.hostfs) == ENTRY_ARGS
    assert _host_text(builder, "/etc/default/grub") == _defaults_text(builder)
    # An update without arguments changes nothing
    before = fakes.host_tree(env.root)
    assert _grubby(env, "--update-kernel=ALL").returncode == 0
    assert fakes.host_tree(env.root) == before


def _defaults_text(builder):
    """/etc/default/grub of the reference host"""
    return "".join("%s=%s\n" % item for item in builder.GRUB_DEFAULTS.items())


def test_bluevm_hostinspect_fake_grubby_seed(tmp_path):
    # A missing /etc/kernel/cmdline is created from the last entry, root=
    # included: that is the rescue entry, or without it the oldest kernel
    env, builder = _host(tmp_path)
    builder.simulate_kernel_update("6.18.10-300.fc45.x86_64")
    _entry_options(builder, OLDEST, "root=/dev/oldest ro $tuned_params")
    _entry_options(builder, "0-rescue", "root=/dev/rescue ro")
    for root in (["root=/dev/rescue", "ro"], ["root=/dev/oldest", "ro", "$tuned_params"]):
        builder.remove("/etc/kernel")
        _grubby(env, "--update-kernel=ALL", "--args=x=1")
        assert _host_text(builder, "/etc/kernel/cmdline") == " ".join([*root, "x=1"]) + "\n"
        path = builder.local("/etc/kernel/cmdline")
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
        _grubby(env, "--update-kernel=ALL", "--remove-args=x=1")
        builder.remove("/boot/loader/entries/%s-0-rescue.conf" % fakes.MACHINE_ID)
    # Without any entry the file holds only the new arguments
    builder.remove("/etc/kernel")
    builder.remove("/boot/loader/entries")
    result = _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert (result.returncode, "bad array subscript" in result.stderr) == (0, True)
    assert _host_text(builder, "/etc/kernel/cmdline") == "x=1\n"
    assert hostinspect.grub_cmdline(env.hostfs) == ["rhgb", "quiet", "x=1"]


@pytest.mark.parametrize("value", ['""', '"  "', None])
def test_bluevm_hostinspect_fake_grubby_empty_value(tmp_path, value):
    # GRUB_CMDLINE_LINUX changes only when it holds something
    env, builder = _host(tmp_path)
    builder.grub_defaults(GRUB_CMDLINE_LINUX=value)
    before = _host_text(builder, "/etc/default/grub")
    assert _grubby(env, "--update-kernel=ALL", "--args=x=1").returncode == 0
    assert _options(env) == [["x=1"]] * 4
    assert _host_text(builder, "/etc/default/grub") == before


def test_bluevm_hostinspect_fake_grubby_cmdline_lines(tmp_path):
    env, builder = _host(tmp_path)
    for text, expected in (
        ("root=/dev/a ro\nquiet\n# a comment\n", "root=/dev/a ro x=1\n"),
        ("", "x=1\n"),
        ("\nquiet\n", "x=1\n"),
        ("ro", "ro x=1\n"),
    ):
        builder.write("/etc/kernel/cmdline", text)
        _grubby(env, "--update-kernel=ALL", "--args=x=1")
        assert _host_text(builder, "/etc/kernel/cmdline") == expected, text


def test_bluevm_hostinspect_fake_grubby_update_one(tmp_path):
    env, builder = _host(tmp_path)
    result = _grubby(env, "--update-kernel=" + RESCUE_KERNEL, "--args=x=1", "--remove-args=quiet")
    assert result.returncode == 0
    assert _options(env) == [[], [], [], ["x=1"]]
    # Only an ALL update touches the files
    assert hostinspect.etc_cmdline(env.hostfs) == ENTRY_ARGS
    assert hostinspect.grub_cmdline(env.hostfs) == ["rhgb", "quiet"]
    builder.remove("/etc/kernel/cmdline")
    _grubby(env, "--update-kernel=" + RESCUE_KERNEL, "--args=x=2")
    assert hostinspect.etc_cmdline(env.hostfs) is None
    result = _grubby(env, "--update-kernel=/boot/vmlinuz-none", "--args=x")
    assert (result.returncode, result.stderr) == (
        1,
        "The param /boot/vmlinuz-none is incorrect\n",
    )
    for args in (["--args=x"], ["--update-kernel=ALL", "--args=x", "--y=1"], ["--set-default=0"]):
        assert _grubby(env, *args).stderr.startswith("Unknown fake grubby call"), args
    # Without /etc/default/grub the update goes on
    builder.remove("/etc/default/grub")
    assert _grubby(env, "--update-kernel=ALL", "--args=z").returncode == 0
    assert not os.path.exists(builder.local("/etc/default/grub"))
    # Entries for one kernel change together
    text = _entry_text(builder, NEWEST)
    path = "/boot/loader/entries/%s-%s~debug.conf" % (fakes.MACHINE_ID, NEWEST)
    builder.write(path, text)
    _grubby(env, "--update-kernel=/boot/vmlinuz-" + NEWEST, "--args=y")
    entries = fakes.FakeGrubby(env).entries()
    assert [entry["id"][33:] for entry in entries][:2] == [NEWEST, NEWEST + "~debug"]
    assert [entry["options"].endswith(" z y") for entry in entries] == [True, True] + [False] * 3


def test_bluevm_hostinspect_fake_grubby_kernelopts(tmp_path):
    env, builder = _host(tmp_path)
    fake = fakes.FakeGrubby(env)
    _entry_options(builder, NEWEST, "$kernelopts $tuned_params")
    line = "options $kernelopts $tuned_params\n"
    # An ALL update leaves the entry alone
    _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert line in _entry_text(builder, NEWEST)
    assert hostinspect.boot_snapshot(env).entries[0].args == ["$kernelopts", "$tuned_params"]
    # It changes the variable when grubenv has it, and --info prints that
    fake.script(kernelopts="root=/dev/a ro")
    _grubby(env, "--update-kernel=ALL", "--args=x=2")
    assert line in _entry_text(builder, NEWEST)
    args = ["root=/dev/a", "ro", "x=2", "$tuned_params"]
    assert hostinspect.boot_snapshot(env).entries[0].args == args
    # A call for this entry writes the value into it
    _grubby(env, "--update-kernel=/boot/vmlinuz-" + NEWEST, "--args=y=3")
    assert "options %s y=3\n" % " ".join(args) in _entry_text(builder, NEWEST)


def test_bluevm_hostinspect_fake_grubby_failures(tmp_path):
    env, _builder = _host(tmp_path)
    fake = fakes.FakeGrubby(env)
    fake.script(update_failures=[0, 2, None])
    before = fakes.host_tree(env.root)
    args = ("--update-kernel=ALL", "--args=x=1")
    result = _grubby(env, *args)
    assert (result.returncode, result.stderr) == (1, "fake grubby: failed before any change\n")
    assert fakes.host_tree(env.root) == before
    # A full /boot: grubby goes on with the other files and exits 0
    result = _grubby(env, *args)
    error = "sed: couldn't flush <unknown>: No space left on device\n"
    assert (result.returncode, result.stdout, result.stderr) == (0, "", error * 2)
    assert _options(env) == [["x=1"], ["x=1"], [], []]
    assert hostinspect.etc_cmdline(env.hostfs)[-1] == "x=1"
    assert hostinspect.grub_cmdline(env.hostfs)[-1] == "x=1"
    # The script is used up: the next calls work
    for _call in range(2):
        assert _grubby(env, *args).stderr == ""
    assert _options(env) == [["x=1"]] * 4
    with pytest.raises(AssertionError, match="unknown modes"):
        fake.script(update_fail=1)


def test_bluevm_hostinspect_fake_grubby_unwritable(tmp_path):
    # Every write can fail alone, in the order of the real tool
    env, builder = _host(tmp_path)
    fake = fakes.FakeGrubby(env)
    entries = "/boot/loader/entries/"
    middle = "%s%s-%s.conf" % (entries, fakes.MACHINE_ID, MIDDLE)
    places = ["/etc/default/grub", middle, "/etc/kernel/cmdline"]
    before = [_host_text(builder, place) for place in places]
    fake.script(unwritable=places)
    result = _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert result.returncode == 0
    assert result.stderr == (
        "sed: cannot rename /etc/default/sedXXXXXX to /etc/default/grub: Operation not permitted\n"
        "sed: cannot rename %ssedXXXXXX to %s: Operation not permitted\n"
        "/usr/bin/grubby: line 546: /etc/kernel/cmdline: Operation not permitted\n"
        % (entries, middle)
    )
    assert [_host_text(builder, place) for place in places] == before
    assert _options(env) == [["x=1"], [], ["x=1"], ["x=1"]]
    fake.script(unwritable=[entries + "*"])
    assert _grubby(env, "--update-kernel=ALL", "--args=x=2").stderr.count("\n") == 4
    assert _options(env) == [["x=1"], [], ["x=1"], ["x=1"]]
    assert hostinspect.etc_cmdline(env.hostfs)[-1] == "x=2"
    assert hostinspect.grub_cmdline(env.hostfs)[-1] == "x=2"


def test_bluevm_hostinspect_fake_grubby_default(tmp_path):
    env, builder = _host(tmp_path)
    fake = fakes.FakeGrubby(env)

    def default_index():
        return hostinspect.boot_snapshot(env).default_index

    # An update keeps the stored default entry, except in the scripted mode
    builder.default_entry(MIDDLE)
    _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert default_index() == 1
    fake.script(update_default="rescue", update_failures=[0])
    _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert default_index() == 1
    _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert default_index() == 3
    builder.default_entry(NEWEST)
    _grubby(env, "--update-kernel=ALL", "--args=x=1")
    assert default_index() == 0
    # Like saved_entry: an index, an id or a title; one that names no entry
    # gives an empty line, and so does a host without entries
    title = "Fedora Linux (%s) 45 (Workstation Edition)" % OLDEST
    names = {"3": 3, RESCUE_ID: 3, title: 2, "4": None, "gone": None}
    for name, index in names.items():
        builder.default_entry(name)
        assert default_index() == index, name
    call = ["/usr/bin/grubby", "--default-index"]
    assert env.runner.run(call).stdout == "\n"
    builder.remove(fake.DEFAULT_ENTRY)
    assert env.runner.run(call).stdout == "0\n"
    builder.remove("/boot/loader/entries")
    assert env.runner.run(call).stdout == "\n"


def test_bluevm_hostinspect_fake_modprobe(tmp_path):
    env, _builder = _host(tmp_path, euid=1000)
    modprobe = hostrun.resolve_tool(env, "modprobe")

    def modules(address):
        modalias = hostinspect.function_state(env.hostfs, address).modalias
        return env.runner.run([modprobe, "-R", modalias]).stdout

    assert modules(RTX) == "nouveau\n"
    assert modules(RTX_AUDIO) == "snd_hda_intel\n"
    assert modules(IGPU) == "amdgpu\n"
    assert modules(fakes.SysfsBuilder.USB) == "xhci_pci\n"
    message = "Module pci:.* not found in directory /lib/modules/%s" % NEWEST
    with pytest.raises(hostrun.CommandError, match=message):
        modules(fakes.SysfsBuilder.NIC)
    # Scripted: two modules, and a name that no module has
    aliases = [["pci:*bc03*", "nouveau"], ["pci:*", "Bad Name"]]
    fakes.FakeModprobe(env).state.save({"aliases": aliases})
    assert modules(RTX) == "nouveau\nBad Name\n"
    assert env.runner.run([modprobe, "vfio-pci"], check=False).returncode == 1


def test_bluevm_hostinspect_fake_rpm(tmp_path):
    env, _builder = _host(tmp_path, euid=1000)
    rpm = hostrun.resolve_tool(env, "rpm")

    def run(*args):
        result = env.runner.run([rpm, *args], check=False)
        return result.returncode, result.stdout

    names = ("-qf", "--qf", "%{NAME}\\n")
    assert run(*names, "/usr/bin/grubby") == (0, "grubby\n")
    text = "file /usr/bin/dracut is not owned by any package\n"
    assert run(*names, "/usr/bin/dracut") == (1, text)
    assert run(*names, "/usr/bin/x") == (1, "")
    # The names of two owners run together without the newline of the format
    _owner(env, ["grubby", "sdubby"])
    assert run(*names, "/usr/bin/grubby") == (0, "grubby\nsdubby\n")
    assert run("-qf", "--qf", "%{NAME}", "/usr/bin/grubby") == (0, "grubbysdubby")
    # The queries of S1 stay as they are
    assert run("-qf", "/usr/bin/grubby") == (0, "grubby\nsdubby\n")
    assert run("-qf", "--qf", "%{VERSION}", "/usr/bin/grubby")[0] == 1


def test_bluevm_hostinspect_fake_virtqemud(tmp_path):
    env, _builder = _host(tmp_path)
    virtqemud = hostrun.resolve_tool(env, "virtqemud")
    text = env.runner.run([virtqemud, "--version"]).stdout
    # libvirt prints the path that started it
    version = fakes.FakeVirtqemud.test_driver_version()
    assert text == "/usr/bin/virtqemud (libvirt) %s\n" % version
    assert env.runner.run([virtqemud, "--help"], check=False).returncode == 1
    fakes.FakeVirtqemud(env).set_version("missing")
    with pytest.raises(FileNotFoundError):
        env.runner.run([virtqemud, "--version"])
