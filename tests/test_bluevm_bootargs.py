# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/bootargs.py, "bluevm-host setup-iommu": the
planner and its agreement with check "iommu-params", KernelArgsStep over
the simulator of grubby, and what grubby damages or does not say (section
6.1 of docs/rancangan/FASE4-BLUEVM-HOST.md).
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison
# The tables and helpers of the tests of check "iommu-params"
# pylint: disable=protected-access

import contextlib
import errno
import hashlib
import itertools
import json
import logging
import os
import random
import re
import shlex
import sys

import pytest

from tests import bluevm_fakes as fakes
from tests import test_bluevm_setupcheck as checks
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import bootargs, hostcli, hostinspect, hostrun, hostwrite, txn

ON = "intel_iommu=on"
OFF = "intel_iommu=off"
IGFX_OFF = "intel_iommu=igfx_off"
ON_IGFX_OFF = "intel_iommu=on,igfx_off"
PT = "iommu=pt"

GRUB_DEFAULTS = "/etc/default/grub"
CMDLINE = "/etc/kernel/cmdline"
ENTRIES = "/boot/loader/entries"
BASE = fakes.SysfsBuilder.BOOT_ARGS
KERNELS = fakes.SysfsBuilder.KERNELS
NEW_KERNELS = ("6.18.2-300.fc45.x86_64", "6.18.3-300.fc45.x86_64")
RESCUE = "0-rescue"
RESCUE_KERNEL = "/boot/vmlinuz-0-rescue-" + fakes.MACHINE_ID
RESCUE_TITLE = "Fedora Linux (0-rescue-%s) 45 (Workstation Edition)" % fakes.MACHINE_ID

SETUP = ("setup-iommu", "--yes")
OTHER_CHANGE = ("test-other", "--yes")
SHOW_ENTRIES = " 'sudo grubby --info=ALL' shows the boot entries."
# What a plan says to a normal user
NEEDS_ROOT = (
    "Needs root to check: unified kernel images in /boot/efi/EFI/Linux.\n"
    "Needs root to check: the boot entries in /boot/loader/entries.\n"
)


#########################
# Hosts and other tools #
#########################


def _entry_path(name):
    return "%s/%s-%s.conf" % (ENTRIES, fakes.MACHINE_ID, name)


def _entry_id(name):
    return "%s-%s" % (fakes.MACHINE_ID, name)


def _read(env, hostpath):
    """The text of a host file, or None without it"""
    try:
        with open(os.path.join(env.root, hostpath[1:]), encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _set_options(builder, name, options):
    """Write the options line of the boot entry ``name``, a kernel version or RESCUE"""
    path = _entry_path(name)
    text = re.sub(r"(?m)^options .*$", lambda _match: "options " + options, _read(builder, path))
    builder.write(path, text)


def _build(path, args="", cmdline=None, grub=None, vendor="GenuineIntel", kernels=KERNELS):
    """
    The builder of a small host at ``path``/root whose IOMMU is off. args:
    the last arguments of this boot, of every boot entry, the rescue entry
    included, and of GRUB_CMDLINE_LINUX. cmdline: the same for
    /etc/kernel/cmdline, None for no such file. grub: another value for
    GRUB_CMDLINE_LINUX, as it stands in the file.
    """
    build = fakes.SysfsBuilder(path / "root")
    # An empty code directory: make_env() need not copy the code
    build.mkdir(fakes.CODE_DIR)
    for name in ("/etc/kernel", "/etc/libvirt", "/etc/modprobe.d", "/run", "/var/lib"):
        build.mkdir(name)
    for name in ("grubby", "rpm", "restorecon"):
        build.tool(name)
    build.rpm_lock_file()
    build.cpu(vendor)
    build.acpi_table("DMAR" if vendor == "GenuineIntel" else "IVRS")
    build.selinux("enforcing")
    build.btime(int(fakes.FIXED_NOW.timestamp()) - 3600)
    line = " ".join((BASE + " " + args).split())
    build.cmdline("BOOT_IMAGE=(hd0,gpt2)/vmlinuz-%s %s" % (kernels[-1], line))
    for kver in kernels:
        build.kernel(kver, options=line)
    build.rescue()
    _set_options(build, RESCUE, line)
    if cmdline is not None:
        build.write(CMDLINE, " ".join((BASE + " " + cmdline).split()) + "\n")
    value = '"%s"' % " ".join(("rhgb quiet " + args).split()) if grub is None else grub
    build.grub_defaults(GRUB_CMDLINE_LINUX=value)
    return build


class Hosts:
    """Makes hosts, each in a directory of its own"""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.count = 0

    def __call__(self, *args, **kwargs):
        """(env, builder) of _build(*args, **kwargs)"""
        self.count += 1
        path = self.tmp_path / ("host%d" % self.count)
        path.mkdir()
        _build(path, *args, **kwargs)
        env = fakes.make_env(path)
        return env, fakes.SysfsBuilder(env.root, env)


@pytest.fixture(name="hosts")
def _hosts(tmp_path, monkeypatch):
    # A simulated crash copies the files as they are, synced or not
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    return Hosts(tmp_path)


def _as_user(env):
    """The same host for a normal user"""
    return fakes.make_env(os.path.dirname(env.root), euid=1000)


def _run(env, *argv, wanted=hostcli.EXIT_OK):
    """Run bluevm-host and return its standard output"""
    code, out, err = fakes.run_cli(env, argv)
    assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
    return out


def _json(env, *argv, wanted=hostcli.EXIT_OK):
    return json.loads(_run(env, *argv, "--json", wanted=wanted))


def _plan(env, *options, wanted=hostcli.EXIT_OK):
    """The "plan" of "setup-iommu --dry-run", which changes nothing"""
    argv = ["setup-iommu", "--dry-run", *options, "--json"]
    code, out, err = fakes.assert_read_only(env, argv)
    assert code == wanted, "exit %s\n%s%s" % (code, out, err)
    return json.loads(out)["plan"]


def _only(items):
    """The member of a list that must have exactly one"""
    assert len(items) == 1, items
    return items[0]


def _refusal(env, *options):
    """(code, message, advice) of the only refusal of the plan"""
    [refusal] = _plan(env, *options, wanted=hostcli.EXIT_REFUSED)["refusals"]
    return refusal["code"], refusal["message"], refusal["advice"]


def _setup(env, *options):
    """Run setup-iommu and return the id of its transaction"""
    known = fakes.txid_dirs(env.root)
    _run(env, *SETUP, *options)
    [txid] = [name for name in fakes.txid_dirs(env.root) if name not in known]
    return txid


def _record(env, txid):
    return json.loads(_read(env, "%s/%s" % (txn.TxStore.txdir(txid), txn.RECORD_NAME)))


def _args(env):
    """{place: sorted arguments} of every boot entry and of the two files"""
    entries = {
        entry["id"][len(fakes.MACHINE_ID) + 1 :]: sorted(entry["options"].split())
        for entry in fakes.FakeGrubby(env).entries()
    }
    for name, args in (
        (CMDLINE, hostinspect.etc_cmdline(env.hostfs)),
        (GRUB_DEFAULTS, hostinspect.grub_cmdline(env.hostfs)),
    ):
        entries[name] = None if args is None else sorted(args)
    return entries


def _files(env):
    """host_tree() without what a restart changes"""
    tree = fakes.host_tree(env.root).items()
    return {path: state for path, state in tree if not path.startswith(("/proc/", "/sys/"))}


def _grubby(env, *options):
    """Run the simulator of grubby as the user would"""
    result = fakes.FakeGrubby(env)(["/usr/bin/grubby", *options], None)
    assert result.returncode == 0, result.stderr
    return result


def _updates(env):
    """The options of every grubby call so far that changes something"""
    calls = [call[1:] for call in env.runner.calls if call[0] == "/usr/bin/grubby"]
    return [call for call in calls if call[0].startswith("--update-kernel=")]


def _by_hand(env, commands):
    """Do what the printed commands say, on the fake host, whose grubby always runs in /"""
    for command in commands:
        words = shlex.split(command.removeprefix("cd / && "))
        if words[0] == "printf":
            assert words[1:2] + words[3:6] == ["%s\\n", "|", "sudo", "tee"], command
            fakes.SysfsBuilder(env.root).write(words[6], words[2] + "\n")
            continue
        assert words[0] == "sudo", command
        del words[0]
        if words[1].startswith("--set-default=/boot/vmlinuz-"):
            assert len(words) == 2, command
            assert words[0] == "grubby", command
            fakes.SysfsBuilder(env.root).default_entry(words[1].partition("vmlinuz-")[2])
        elif words[0] == "grubby":
            _grubby(env, *words[1:])
        elif words[0] == "rm":
            assert words[1] == "-f", command
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(env.root, words[2][1:]))
        elif words[0] == "restorecon":
            for path in words[1:]:
                assert fakes.FakeRestorecon(env)(["restorecon", path], None).returncode == 0
        else:
            assert words[:2] == ["bluevm-host", "rollback"], command
            _run(env, *words[1:], "--yes")


def _follow(env, builder, advice):
    """Run the grubby command that ``advice`` names, and restart"""
    [command] = re.findall(r"Run '((?:cd / && )?sudo grubby [^']*)'", advice)
    _by_hand(env, [command])
    _restart(env, builder)


def _restart(env, builder):
    """Start the default boot entry, and with it the IOMMU when its arguments let it"""
    grubby = fakes.FakeGrubby(env)
    entries = grubby.entries()
    booted = entries[grubby.default_index(entries)]["options"]
    builder.cmdline(booted)
    builder.remove("/sys/kernel/iommu_groups")
    if checks._turned_on(hostinspect.cpu_vendor(env.hostfs), booted.split()):
        builder.iommu_group(0, [])


def _other_operation():
    """A change that has nothing to do with boot entries"""
    path = "/etc/modprobe.d/bluevm-vfio.conf"

    def plan(env, _args):
        step = txn.FileStep(path, "# Managed by bluevm-host\n")
        changes = [] if env.hostfs.exists(path) else [step.change()]
        return txn.Plan("test-other", changes, [step] if changes else [])

    return hostcli.Operation(
        "test-other", "Test operation", inspect=lambda env, _args: env, plan=plan
    )


@pytest.fixture(name="other_operation")
def _register_other(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "OTHER_OPERATION", _other_operation, raising=False)
    monkeypatch.setitem(hostcli.SUBCOMMANDS, "test-other", (__name__, "OTHER_OPERATION"))
    monkeypatch.setitem(txn.OPERATION_CHANGE_IDS, "test-other", ("file:*",))


###############
# The planner #
###############


def _snapshot(vendor, booted="", etc=None, grub="", entries=None, **kwargs):
    """
    An IOMMUSnapshot of a host whose IOMMU is off. The arguments are texts,
    and the first one of ``entries`` is the default boot entry.
    """
    if entries is not None:
        kwargs.setdefault("default_index", 0)
        kwargs["entries"] = [
            hostinspect.BootEntry(
                number,
                "/boot/vmlinuz-%d" % number,
                args.split(),
                None,
                "Entry %d" % number,
                "e%d" % number,
            )
            for number, args in enumerate(entries)
        ]
    grub = (grub or "").split()
    kwargs.setdefault("mkconfig", grub)
    return bootargs.IOMMUSnapshot(
        vendor,
        booted=booted.split(),
        etc_kernel_cmdline=None if etc is None else etc.split(),
        grub_cmdline_linux=grub,
        **kwargs,
    )


def _decide(vendor, *places, iommu_pt=False, **kwargs):
    """
    What the planner says, in short: the arguments to (add, remove,
    replace), the code of its only refusal, or its notes
    """
    plan = bootargs.plan_setup_iommu(_snapshot(vendor, *places, **kwargs), iommu_pt)
    assert plan.operation == "setup-iommu"
    if plan.refusals:
        [refusal] = plan.refusals
        assert refusal.message
        return refusal.code
    if not plan.changes:
        assert not plan.steps
        assert not plan.reboot_required
        assert not plan.warnings
        return plan.notes
    change = _only(plan.changes)
    step = _only(plan.steps)
    assert (change.change_id, change.kind, change.action) == ("kernel-args",) * 2 + ("update",)
    assert (step.add, step.remove, step.replaced) == tuple(
        change.params[name] for name in ("add", "remove", "replaced")
    )
    assert plan.reboot_required
    return tuple(" ".join(change.params[name]) for name in ("add", "remove", "replaced"))


ACTIVE = {
    "amd": ["The IOMMU is on. No kernel parameter is needed."],
    "intel": ["The IOMMU is on. The kernel parameters need no change."],
}
AMD_RESTART = (
    "Restart to apply the kernel parameters: this boot still uses %s, which turns the IOMMU off."
)
INTEL_RESTART = (
    "Restart to apply the kernel parameters: intel_iommu=on is configured, but this boot was "
    "started with other parameters."
)
PT_RESTART = (
    "Restart to apply the kernel parameters: iommu=pt is configured, but this boot was started "
    "without it."
)

# The table of section 6.1, row by row: (the CPU, (the arguments of this
# boot, of /etc/kernel/cmdline and of GRUB_CMDLINE_LINUX), other facts, what
# the planner decides). None is a file that is not there.
PLANNER = {
    "amd-no-table": (
        "amd",
        ("iommu=off", None, "iommu=off"),
        {"firmware_table_present": False},
        "firmware-iommu-off",
    ),
    "amd-active": ("amd", ("", None, "a"), {"group_count": 9}, ACTIVE["amd"]),
    "amd-lost": (
        "amd",
        ("", None, "iommu=off"),
        {"group_count": 9},
        [
            checks.LOST % "/proc/cmdline: none; GRUB_CMDLINE_LINUX: iommu=off",
            checks.RESTART_AND_SETUP,
        ],
    ),
    "amd-inactive": ("amd", ("iommu=pt", "", "amd_iommu=fullflush"), {}, "iommu-inactive"),
    "amd-restart": ("amd", ("iommu=off", "", ""), {}, [AMD_RESTART % "iommu=off"]),
    "amd-restart-both": (
        "amd",
        ("quiet iommu=off amd_iommu=off", None, "quiet"),
        {},
        [AMD_RESTART % "amd_iommu=off iommu=off"],
    ),
    # Without a file as a place, nothing shows that a restart is enough
    "amd-no-files": ("amd", ("iommu=off", None, None), {}, ("", "iommu=off", "")),
    "amd-remove": (
        "amd",
        ("amd_iommu=off", "amd_iommu=off", "rhgb amd_iommu=off"),
        {},
        ("", "amd_iommu=off", ""),
    ),
    "amd-remove-both": (
        "amd",
        ("iommu=off amd_iommu=off", None, "rhgb amd_iommu=off iommu=off"),
        {},
        ("", "amd_iommu=off iommu=off", ""),
    ),
    # Another key may occur twice
    "amd-other-key-twice": (
        "amd",
        ("amd_iommu=off console=a console=b iommu=pt iommu=pt", None, "rhgb amd_iommu=off"),
        {},
        ("", "amd_iommu=off", ""),
    ),
    "amd-twice": ("amd", ("iommu=off iommu=off", None, "a iommu=off"), {}, "duplicate-args"),
    "amd-two-values": ("amd", ("iommu=off iommu=pt", None, "a iommu=off"), {}, "duplicate-args"),
    "amd-bare-key": ("amd", ("iommu=off iommu", None, "a iommu=off"), {}, "duplicate-args"),
    "amd-missing": ("amd", ("iommu=off", "", "a iommu=off"), {}, "entries-differ"),
    "amd-another-value": ("amd", ("iommu=off", "iommu=pt", "a iommu=off"), {}, "entries-differ"),
    "amd-one-of-two": (
        "amd",
        ("iommu=off amd_iommu=off", None, "a iommu=off"),
        {},
        "entries-differ",
    ),
    "intel-no-table": (
        "intel",
        ("", None, ON),
        {"firmware_table_present": False},
        "firmware-iommu-off",
    ),
    # Whatever it was that turned it on, a restart does not change it
    "intel-active": ("intel", (OFF, None, OFF), {"group_count": 1}, ACTIVE["intel"]),
    "intel-lost": (
        "intel",
        (ON, "iommu=off " + ON, ""),
        {"group_count": 1},
        [
            checks.LOST
            % "/proc/cmdline: intel_iommu=on; /etc/kernel/cmdline: iommu=off intel_iommu=on",
            checks.RESTART_AND_SETUP,
        ],
    ),
    # Without a file as a place nothing says so, and grub2-mkconfig writes
    # what GRUB_CMDLINE_LINUX_DEFAULT has into the boot entries
    "intel-active-no-files": (
        "intel",
        (ON, None, None),
        {"group_count": 1, "mkconfig": [ON]},
        ACTIVE["intel"],
    ),
    "intel-active-mkconfig": (
        "intel",
        (ON, None, "a"),
        {"group_count": 1, "mkconfig": ["a", ON]},
        ACTIVE["intel"],
    ),
    "intel-inactive": ("intel", ("intel_iommu=on,sm_on", None, OFF), {}, "iommu-inactive"),
    "intel-restart": ("intel", ("", ON, "intel_iommu=sm_on,on"), {}, [INTEL_RESTART]),
    "intel-restart-igfx-off": ("intel", (IGFX_OFF, None, ON_IGFX_OFF), {}, [INTEL_RESTART]),
    "intel-restart-no-igfx-off": ("intel", (IGFX_OFF, None, ON), {}, "existing-value"),
    "intel-restart-iommu-off": ("intel", ("", ON, ON + " iommu=off"), {}, "existing-value"),
    "intel-one-file": ("intel", ("", ON, "quiet"), {}, "existing-value"),
    "intel-no-files": ("intel", ("", None, None), {}, (ON, "", "")),
    "intel-add": ("intel", ("quiet", "", "quiet"), {}, (ON, "", "")),
    "intel-igfx-off": ("intel", (IGFX_OFF,) * 3, {}, (ON_IGFX_OFF, "", IGFX_OFF)),
    "intel-off": ("intel", (OFF, None, OFF), {}, (ON, "", OFF)),
    "intel-twice": ("intel", (OFF, None, OFF + " " + OFF), {}, "duplicate-args"),
    "intel-on-twice": ("intel", ("", ON + " " + ON, ON), {}, "duplicate-args"),
    "intel-other-value": (
        "intel",
        ("intel_iommu=sm_on", None, "intel_iommu=sm_on"),
        {},
        "existing-value",
    ),
    "intel-bare-key": ("intel", ("intel_iommu", None, "intel_iommu"), {}, "existing-value"),
    "intel-mixed": ("intel", (OFF, None, IGFX_OFF), {}, "existing-value"),
    "intel-iommu-off": (
        "intel",
        ("iommu=off " + OFF, None, OFF + " iommu=off"),
        {},
        (ON, "iommu=off", OFF),
    ),
    "intel-iommu-off-missing": ("intel", ("iommu=off", None, "quiet"), {}, "entries-differ"),
    "intel-iommu-off-twice": (
        "intel",
        ("iommu=off",) * 2 + ("iommu=off a iommu=off",),
        {},
        "duplicate-args",
    ),
    # No key of another CPU counts
    "intel-amd-key": ("intel", ("amd_iommu=off", None, "a"), {}, (ON, "", "")),
    "other": ("other", ("iommu=off", None, OFF), {"group_count": 3}, "cpu-unsupported"),
}


@pytest.mark.parametrize("name", sorted(PLANNER))
def test_bluevm_bootargs_planner(name):
    vendor, places, facts, decision = PLANNER[name]
    assert _decide(vendor, *places, **facts) == decision
    # Boot entries like this boot change nothing about it
    if isinstance(decision, tuple):
        entries = [places[0], places[0]]
        assert _decide(vendor, *places, entries=entries, **facts) == decision


def _asks_restart(notes):
    """Those of ``notes`` that a restart applies the kernel parameters"""
    return [note for note in notes if note.startswith("Restart to apply the kernel parameters: ")]


BOTH = ON + " " + PT
# Hosts whose files are right, but whose default boot entry is not: (the CPU,
# the places, the arguments of the entry, the option, the notes of a normal
# user, who sees no boot entry, and those that a refused plan still has)
STALE = {
    "amd": ("amd", ("iommu=off", "", "a"), "iommu=off", False, [AMD_RESTART % "iommu=off"], []),
    "intel": ("intel", ("", ON, ON), "", False, [INTEL_RESTART], []),
    "both": ("intel", ("", BOTH, BOTH), "", True, [INTEL_RESTART, PT_RESTART], []),
    # What the second parameter refuses counts for the note of the first one
    "passthrough": ("intel", ("", BOTH, BOTH), ON, True, [INTEL_RESTART, PT_RESTART], []),
    "passthrough-booted": (
        "intel",
        (PT, BOTH, BOTH),
        ON,
        True,
        [INTEL_RESTART, "iommu=pt is already set."],
        ["iommu=pt is already set."],
    ),
}


@pytest.mark.parametrize("name", sorted(STALE))
def test_bluevm_bootargs_refused_asks_no_restart(name):
    vendor, places, stale, iommu_pt, notes, left = STALE[name]

    def decide(**facts):
        plan = bootargs.plan_setup_iommu(_snapshot(vendor, *places, **facts), iommu_pt)
        assert not plan.changes
        return [refusal.code for refusal in plan.refusals], plan.notes

    assert _asks_restart(notes)
    assert decide() == decide(entries=[places[1]]) == ([], notes)
    assert decide(entries=[stale]) == (["entries-differ"], left)
    # Something else comes first, also where a restart would help. The refusal
    # for the records of other runs is the engine's.
    refusal = txn.Refusal("elsewhere", "message", "advice")
    for entries in (None, [places[1]], [stale]):
        assert decide(entries=entries, general=[refusal]) == (["elsewhere"], left)
        assert decide(entries=entries, unfinished=[refusal]) == ([], left)
    reasons = [hostinspect.REASON_NO_ENTRIES]
    assert decide(reasons=reasons) == (reasons, left)


def test_bluevm_bootargs_firmware():
    for vendor, message, advice in (
        (
            "amd",
            "The firmware provides no IVRS table, so the IOMMU (AMD-Vi) is off.",
            'Enable the IOMMU in the firmware settings; "Auto" may not be enough.',
        ),
        (
            "intel",
            "The firmware provides no DMAR table, so the IOMMU (VT-d) is off.",
            "Enable VT-d in the firmware settings.",
        ),
    ):
        plan = bootargs.plan_setup_iommu(_snapshot(vendor, firmware_table_present=False))
        assert (plan.refusals[0].message, plan.refusals[0].advice) == (message, advice)
    for vendor, word in (("amd", "AMD-Vi"), ("intel", "DMAR")):
        plan = bootargs.plan_setup_iommu(_snapshot(vendor, "" if vendor == "amd" else ON))
        assert plan.refusals[0].advice == (
            "Read the kernel messages about it: sudo journalctl -k -b | grep '%s'" % word
        )


##############
# --iommu-pt #
##############

PASSTHROUGH = {
    "active": ("amd", ("quiet", "", "quiet"), {"group_count": 9}, (PT, "", "")),
    "intel-active": ("intel", (ON, None, ON), {"group_count": 9}, (PT, "", "")),
    "no-files": ("amd", ("quiet", None, None), {"group_count": 9}, (PT, "", "")),
    "with-intel": ("intel", ("quiet", None, "quiet"), {}, (ON + " " + PT, "", "")),
    "with-off": (
        "intel",
        ("iommu=off " + OFF, None, "iommu=off " + OFF),
        {},
        (ON + " " + PT, "iommu=off", OFF),
    ),
    "with-igfx-off": (
        "intel",
        (IGFX_OFF, None, IGFX_OFF),
        {},
        (ON_IGFX_OFF + " " + PT, "", IGFX_OFF),
    ),
    "amd-off": ("amd", ("iommu=off",) * 3, {}, (PT, "iommu=off", "")),
    "amd-other-off": ("amd", ("amd_iommu=off",) * 3, {}, (PT, "amd_iommu=off", "")),
    # The other change still waits for its restart
    "restart": ("intel", ("", None, ON), {}, (PT, "", "")),
    # Already there
    "set": (
        "amd",
        (PT, PT, PT),
        {"group_count": 9},
        ACTIVE["amd"] + ["iommu=pt is already set."],
    ),
    "set-only-booted": (
        "amd",
        (PT, None, None),
        {"group_count": 9, "mkconfig": ["iommu=pt"]},
        ACTIVE["amd"] + ["iommu=pt is already set."],
    ),
    "pending": (
        "amd",
        ("", PT, PT),
        {"group_count": 9},
        ACTIVE["amd"] + [PT_RESTART],
    ),
    "set-with-intel": ("intel", (PT, None, PT), {}, (ON, "", "")),
    # Another value, or not everywhere the same one
    "soft": ("amd", ("iommu=soft", None, "iommu=soft"), {"group_count": 9}, "existing-value"),
    "bare-key": ("amd", ("iommu", None, "iommu"), {"group_count": 9}, "existing-value"),
    "only-file": ("amd", ("", PT, "quiet"), {"group_count": 9}, "existing-value"),
    "mixed": (
        "amd",
        ("iommu=soft", None, PT + " a"),
        {"group_count": 9, "entries": None},
        ACTIVE["amd"] + [PT_RESTART],
    ),
    "off-in-file": ("amd", ("", None, "iommu=off a"), {"group_count": 9}, "entries-differ"),
    "twice": ("amd", (PT + " " + PT, None, PT + " " + PT), {"group_count": 9}, "duplicate-args"),
    # What the first change refuses comes first
    "first-change": ("amd", ("iommu=off", "", "iommu=off"), {}, "entries-differ"),
}


@pytest.mark.parametrize("name", sorted(PASSTHROUGH))
def test_bluevm_bootargs_iommu_pt(name):
    vendor, places, facts, decision = PASSTHROUGH[name]
    assert _decide(vendor, *places, iommu_pt=True, **facts) == decision
    plan = bootargs.plan_setup_iommu(_snapshot(vendor, *places, **facts), iommu_pt=True)
    warning = (
        "iommu=pt maps host devices 1:1 and weakens DMA isolation for the host; VFIO devices are "
        "still isolated"
    )
    added = isinstance(decision, tuple) and PT in decision[0].split()
    assert plan.warnings == ([warning] if added else [])
    # It is never added without being asked for
    plan = bootargs.plan_setup_iommu(_snapshot(vendor, *places, **facts))
    assert plan.warnings == []
    for change in plan.changes:
        assert PT not in change.params["add"]


def test_bluevm_bootargs_iommu_pt_refused():
    # The way out of a refusal that only the option causes is to leave it out
    without = (
        "Run 'sudo bluevm-host setup-iommu' without --iommu-pt. bluevm-host sets iommu=pt only "
        "when no place has another iommu= value than off."
    )
    for args, code in (("iommu=soft", "existing-value"), (PT + " " + PT, "duplicate-args")):
        snapshot = _snapshot("amd", args, None, args, group_count=9)
        refusal = _only(bootargs.plan_setup_iommu(snapshot, iommu_pt=True).refusals)
        assert (refusal.code, refusal.advice) == (code, without)
        assert "/proc/cmdline: %s; GRUB_CMDLINE_LINUX: %s" % (args, args) in refusal.message
        assert bootargs.plan_setup_iommu(snapshot).refusals == []
    # An older entry has a value of its own, which the undo could not give back
    entries = ["quiet", "iommu=soft"]
    snapshot = _snapshot("intel", "quiet", "quiet", "quiet", entries=entries)
    assert not bootargs.plan_setup_iommu(snapshot).refusals
    refusal = _only(bootargs.plan_setup_iommu(snapshot, iommu_pt=True).refusals)
    assert (refusal.code, refusal.advice) == ("entry-value", without + SHOW_ENTRIES)
    assert refusal.message.endswith("could not give back: e1: iommu=soft")
    # A restart does not bring it to a default entry that does not have it
    for args, shown in (("quiet", "none"), ("iommu=soft", "iommu=soft")):
        snapshot = _snapshot("amd", "", PT, PT, entries=[args, PT], group_count=9)
        refusal = _only(bootargs.plan_setup_iommu(snapshot, iommu_pt=True).refusals)
        assert refusal.code == "entries-differ"
        assert refusal.message == "The kernel parameters are not the same everywhere: e0: " + shown
        assert refusal.advice == (
            "Run 'sudo grubby --update-kernel=ALL --args=\"iommu=pt\"', then restart the "
            "computer." + SHOW_ENTRIES
        )
        assert not bootargs.plan_setup_iommu(snapshot).refusals
    # Only this boot has it. After a restart the option works when the files
    # agree and have nothing in its way.
    for etc, grub, advice in (
        ("", "a", "Restart the computer." + _then_setup("--iommu-pt")),
        ("iommu=off", "a", without),
        ("iommu=soft", "iommu=soft", without),
    ):
        snapshot = _snapshot("amd", PT, etc, grub, group_count=9)
        refusal = _only(bootargs.plan_setup_iommu(snapshot, iommu_pt=True).refusals)
        assert (refusal.code, refusal.advice) == ("existing-value", advice), etc


############################
# The planner and check #4 #
############################

ARGUMENT_CODES = ("duplicate-args", "existing-value", "entries-differ", "entry-value")
# The rows of IOMMU_RULES that a plan refuses because of the arguments
REFUSED = {
    "amd-not-in-etc": "entries-differ",
    "amd-not-in-grub": "entries-differ",
    "amd-not-booted": "entries-differ",
    "amd-only-etc": "entries-differ",
    "amd-only-grub": "entries-differ",
    "amd-one-of-two": "entries-differ",
    "amd-twice": "duplicate-args",
    "amd-twice-in-grub": "duplicate-args",
    "amd-two-values": "duplicate-args",
    "intel-only-etc": "existing-value",
    "intel-not-in-etc": "existing-value",
    "intel-bare-key": "existing-value",
    "intel-other-value": "existing-value",
    "intel-whole-word": "existing-value",
    "intel-off-booted": "existing-value",
    "intel-off-configured": "existing-value",
    "intel-off-twice": "duplicate-args",
    "intel-on-and-off": "duplicate-args",
    "intel-on-iommu-off": "existing-value",
    "intel-iommu-off-booted": "entries-differ",
    "intel-iommu-off-not-in-etc": "entries-differ",
    "intel-iommu-off-twice": "duplicate-args",
    "intel-iommu-two-values": "duplicate-args",
    "intel-igfx-off-booted": "existing-value",
    "intel-igfx-off-dropped": "existing-value",
    "intel-igfx-off-one-file": "existing-value",
    "intel-igfx-off-other-flag": "existing-value",
    "intel-igfx-off-iommu-off-twice": "duplicate-args",
    "intel-no-grub-refused": "duplicate-args",
}


def _rule_host(hosts, vendor, places, finding):
    """The host of a row of IOMMU_RULES or ENTRY_RULES: (root, user, builder)"""
    env, builder = hosts()
    builder.iommu_group(0, [])
    builder.remove("/sys/firmware/acpi/tables/DMAR")
    checks._iommu(
        builder,
        vendor,
        table=finding not in ("firmware", "other"),
        groups=finding in ("active", "lost"),
        **dict(zip(("booted", "etc", "grub"), places)),
    )
    return env, _as_user(env), builder


def _mkconfig_note(args, root=True):
    """What a plan says when a later grub2-mkconfig drops ``args``"""
    command = 'sudo grubby --update-kernel=ALL --args="%s"' % args
    then = " Then run '%s'." % command if root else _then_setup()
    return checks.MKCONFIG % args + then


def _agreed(env):
    """
    The (code of the refusal or None, advice of the check, changes) of the
    plan for ``env``, after a comparison with what check "iommu-params" says
    there: the same command, reason and advice, and no grubby command that
    changes entries which this run could not read
    """
    result = checks._one(env, "iommu-params")
    code, out, _err = fakes.assert_read_only(env, ["setup-iommu", "--dry-run", "--json"])
    assert env.privileged or "--update-kernel" not in out + result.detail + (result.advice or "")
    plan = json.loads(out)["plan"]
    lines = result.detail.split("\n")
    refused = code == hostcli.EXIT_REFUSED
    assert refused == bool(plan["refusals"])
    boot = hostinspect.boot_snapshot(env)
    problems = [problem.code for problem in bootargs.boot_problems(env, boot)]
    # Every plan says what the run could not see
    assert set(boot.notes) <= set(plan["notes"])
    assert plan["complete_view"] == (boot.complete and "entries-unreadable" not in problems)
    # The check never offers what the command would refuse
    assert (result.action == "setup-iommu") == (bool(plan["changes"]) and not refused)
    if not refused:
        dropped = [line for line in lines if "grub2-mkconfig" in line]
        notes = [note for note in plan["notes"] if "grub2-mkconfig" in note]
        if plan["changes"]:
            assert result.advice == checks.RUN_SETUP_IOMMU
            # The plan also speaks of what it adds, the check only of what is there
            added = plan["changes"][0]["params"]["add"]
            assert bool(notes) == bool(added and not hostinspect.grub_cmdline(env.hostfs))
        else:
            # The plan also says how to repair that
            dropped = [line.split(" without ")[1][:-1] for line in dropped]
            assert notes == [_mkconfig_note(args, env.privileged) for args in dropped]
            assert plan["notes"][0] == lines[0]
            warned = lines[0].startswith("Restart to apply") or "may turn it off" in lines[0]
            assert result.status == (checks.WARNING if warned else checks.OK)
            if "may turn it off" in lines[0]:
                assert plan["notes"][1] == result.advice
        return None, result.advice, plan["changes"]
    assert _asks_restart(plan["notes"]) == []
    [refusal] = plan["refusals"]
    if refusal["code"] in problems:
        # The check leads back to itself, not to the command
        assert (lines[-1], result.status) == (refusal["message"], checks.ERROR)
        assert result.advice == refusal["advice"].replace("setup-iommu'.", "check' again.")
    elif plan["changes"]:
        # Not the places that every user can read, but something else is in the way
        assert result.status == checks.ERROR
        assert (lines[1:], result.advice) == ([refusal["message"]], refusal["advice"])
    elif refusal["code"] == "rescue-default":
        # The files are right, but a restart does not help
        assert (lines[0], result.status) == (checks.ENTRY_DIFFERS, checks.ERROR)
        assert (lines[-1], result.advice) == (refusal["message"], refusal["advice"])
    elif refusal["code"] in ARGUMENT_CODES:
        # Only root can look at the boot entries, and is told how
        assert refusal["advice"].removesuffix(SHOW_ENTRIES) == result.advice
    elif refusal["code"] != "cpu-unsupported":
        assert (refusal["message"], refusal["advice"]) == (lines[0], result.advice)
    return refusal["code"], result.advice, plan["changes"]


def _solve(env, builder, advice):
    """After the command of a refusal and a restart, setup-iommu has an answer, and that helps"""
    _follow(env, builder, advice)
    code, _advice, changes = _agreed(env)
    assert code is None
    if changes:
        _setup(env)
        _restart(env, builder)
    assert _plan(env)["notes"][0] in ACTIVE["amd"] + ACTIVE["intel"]


@pytest.mark.parametrize("name", sorted(checks.IOMMU_RULES))
def test_bluevm_bootargs_agrees_with_check(hosts, name):
    vendor, places, finding, change = checks.IOMMU_RULES[name]
    root, user, builder = _rule_host(hosts, vendor, places, finding)
    assert (finding == "refused") == (name in REFUSED)
    expected = {
        "firmware": "firmware-iommu-off",
        "other": "cpu-unsupported",
        "inactive": "iommu-inactive",
        "refused": REFUSED.get(name),
    }
    # The arguments of this boot are still those of its boot entry
    checks._boot_entries(builder, places[0], places[0])
    code, advice, changes = _agreed(user)
    assert code == expected.get(finding)
    assert bool(changes) == (finding == "setup")
    stale = None
    if finding == "restart":
        # Only root sees that a restart brings back what this boot has
        stale = _agreed(root)[:2]
        assert stale[0] == "entries-differ"
        checks._boot_entries(builder, places[1] if places[2] is None else places[2], places[0])
    found = _agreed(root)
    assert found[0] == code
    if changes:
        [mine], [other] = found[2], changes
        assert {**mine, "details": []} == other
        params = mine["params"]
        remove, add = change
        assert (params["remove"], params["add"]) == (remove.split(), add.split())
    if finding == "refused":
        # Root's check names the command
        assert advice == checks.ASK_ROOT
    if finding in ("refused", "lost"):
        # The boot entries have the arguments of this boot, so no restart helps
        _solve(root, builder, found[1])
    elif stale:
        checks._boot_entries(builder, places[0], places[0])
        _solve(root, builder, stale[1])


@pytest.mark.parametrize("name", sorted(checks.ENTRY_RULES))
def test_bluevm_bootargs_agrees_with_check_as_root(hosts, name):
    vendor, places, entries, finding, _change, others = checks.ENTRY_RULES[name]
    root, user, builder = _rule_host(hosts, vendor, places, finding)
    checks._boot_entries(builder, *entries)
    seen = _agreed(user)
    code, advice, changes = _agreed(root)
    assert changes == []
    if finding == "restart":
        assert (code, seen[0]) == (None, None)
        return
    # The files are right, so without root only a restart seems to be missing
    assert (code == "entries-differ", seen[0]) == (True, None) if finding == "stale" else code
    assert code == {"stale": "entries-differ"}.get(finding, seen[0])
    if others:
        assert "boot entries: " + others in checks._one(root, "iommu-params").detail
    _solve(root, builder, advice)


def _left_alone(args, change):
    """Those of ``args`` with another key than the (remove, add) of ``change``"""
    keys = {arg.partition("=")[0] for arg in (*change[0], *change[1])}
    return {arg for arg in args if arg.partition("=")[0] not in keys}


@pytest.mark.parametrize("vendor", ["amd", "intel"])
def test_bluevm_bootargs_agrees_everywhere(monkeypatch, vendor):
    check = checks._iommu_in_memory(monkeypatch, vendor)
    # As on a real host, the check asks the planner
    monkeypatch.setattr(bootargs, "setup_refusals", lambda _env: plan.refusals)
    lists = [text.split() for text in checks.IOMMU_ARGUMENTS[vendor]]
    offered = 0
    for places in itertools.product(lists, [None, *lists], [[], *filter(None, lists)]):
        texts = [None if args is None else " ".join(args) for args in places]
        user = bootargs.plan_setup_iommu(_snapshot(vendor, *texts))
        for entries in (None, [places[0]], [places[0], []], lists):
            found = None if entries is None else [" ".join(args) for args in entries]
            plan = bootargs.plan_setup_iommu(_snapshot(vendor, *texts, entries=found))
            # What root sees in addition can refuse the plan, not change it
            assert plan.digest() == user.digest(), (places, entries)
            result = check(*places, entries)
            wanted = checks._setup_iommu_plan(vendor, *places, entries or ())
            if wanted is None:
                assert plan.refusals or not plan.changes, (places, entries)
            else:
                # grubby makes a missing file from the last entry
                seeds = [_left_alone(args, wanted) for args in entries or [[]]]
                other = places[1] is None and seeds[0] != seeds[-1]
                codes = [refusal.code for refusal in plan.refusals]
                assert codes == ["kernel-cmdline-missing"] * other, (places, entries)
                change = _only(plan.changes)
                params = change.params
                assert params["add"] == wanted[1], (places, entries)
                assert sorted(params["remove"] + params["replaced"]) == sorted(wanted[0])
            offered += result.action is not None
            works = bool(plan.changes) and not plan.refusals
            assert result.action == ("setup-iommu" if works else None), (places, entries)
            if entries is None:
                assert not (plan.refusals and plan.changes), places
            for refusal in plan.refusals:
                if refusal.code in ARGUMENT_CODES:
                    advice = result.advice.removesuffix(SHOW_ENTRIES)
                    assert refusal.advice.removesuffix(SHOW_ENTRIES) == advice, places
    assert offered


def test_bluevm_bootargs_settings():
    # What stands in the way, printable, and only what a command covers
    snapshot = _snapshot(
        "intel",
        "intel_iommu=off\x1b[2J iommu=off quiet",
        "iommu.strict=1 amd_iommu=off",
        "intel_iommu=on iommu=pt",
        entries=["intel_iommu=off a", "intel_iommu=sm_on\u202e iommu=off"],
    )
    refusal = _only(bootargs.plan_setup_iommu(snapshot).refusals)
    assert refusal.code == "existing-value"
    assert refusal.message == (
        "The kernel parameters have a value that bluevm-host does not replace, or not the same "
        "one everywhere: /proc/cmdline: intel_iommu=off\\x1b[2J iommu=off; /etc/kernel/cmdline: "
        "none; GRUB_CMDLINE_LINUX: intel_iommu=on iommu=pt; boot entries: intel_iommu=off "
        "intel_iommu=sm_on\\u202e"
    )
    assert refusal.advice == (
        "Run 'sudo grubby --update-kernel=ALL --remove-args=\"intel_iommu iommu=off\"', restart "
        "the computer, then run 'sudo bluevm-host setup-iommu'."
    )
    # As often as the place or the entry with the most copies has it
    snapshot = _snapshot(
        "amd", "iommu=off", None, "iommu=off iommu=off", entries=["iommu=off " * 3]
    )
    refusal = _only(bootargs.plan_setup_iommu(snapshot).refusals)
    assert refusal.code == "duplicate-args"
    assert '--remove-args="iommu=off iommu=off iommu=off"' in refusal.advice


# What only root can see in the boot entries: (the CPU, the places, the
# entries, the options), the refusal, and the settings in its message
ENTRY_REFUSALS = {
    "older-igfx-off": (
        ("intel", ("quiet", "quiet", "quiet"), ["quiet", IGFX_OFF]),
        "entry-value",
        "e1: intel_iommu=igfx_off",
    ),
    "older-other-value": (
        ("intel", (OFF, None, OFF), [OFF, "intel_iommu=sm_on", ON]),
        "entry-value",
        "e1: intel_iommu=sm_on; e2: intel_iommu=on",
    ),
    "older-bare-key": (
        ("intel", ("quiet", None, "quiet"), ["quiet", "intel_iommu"]),
        "entry-value",
        "e1: intel_iommu",
    ),
    "older-soft": (
        ("amd", ("iommu=off", None, "iommu=off a"), ["iommu=off", "iommu=soft"]),
        "entry-value",
        "e1: iommu=soft",
    ),
    "older-missing": (
        ("amd", ("amd_iommu=off", None, "amd_iommu=off a"), ["amd_iommu=off", "quiet"]),
        "entries-differ",
        "e1: none",
    ),
    "older-off-missing": (("intel", (OFF, None, OFF), [OFF, ""]), "entries-differ", "e1: none"),
    "twice": (
        ("amd", ("iommu=off", None, "iommu=off a"), ["iommu=off", "iommu=off iommu=off"]),
        "duplicate-args",
        "e1: iommu=off iommu=off",
    ),
    # Twice comes before another value, and that before a missing one
    "all": (
        ("intel", (OFF, None, OFF), ["", ON, OFF + " " + ON]),
        "duplicate-args",
        "e2: intel_iommu=off intel_iommu=on",
    ),
    # Only this entry has it: the change would leave the IOMMU off
    "default-off": (
        ("intel", ("quiet", None, "quiet"), ["quiet iommu=off", "quiet"]),
        "entries-differ",
        "e0: iommu=off",
    ),
    "default-other-off": (
        ("amd", ("iommu=off", None, "iommu=off a"), ["iommu=off amd_iommu=off", "iommu=off"]),
        "entries-differ",
        "e0: iommu=off amd_iommu=off",
    ),
}


@pytest.mark.parametrize("name", sorted(ENTRY_REFUSALS))
def test_bluevm_bootargs_entries(name):
    (vendor, places, entries), code, settings = ENTRY_REFUSALS[name]
    user = bootargs.plan_setup_iommu(_snapshot(vendor, *places))
    assert user.changes
    assert not user.refusals
    refusal = _only(bootargs.plan_setup_iommu(_snapshot(vendor, *places, entries=entries)).refusals)
    assert refusal.code == code
    assert refusal.message.split(": ", 1)[1] == settings
    # The cause, and what to change (item 12 of the corrections)
    assert "sudo grubby --update-kernel=ALL" in refusal.advice
    assert refusal.advice.endswith(SHOW_ENTRIES)
    # Twice, or another value, but of a key that the change leaves alone
    entries = [places[0], places[0] + " console=a console=b iommu=pt iommu=soft", places[0]]
    if "iommu=off" not in places[0]:
        plan = bootargs.plan_setup_iommu(_snapshot(vendor, *places, entries=entries))
        assert plan.digest() == user.digest()
        assert not plan.refusals


def test_bluevm_bootargs_entries_not_used(hosts):
    # The host may not start these entries, so they say nothing about a restart
    env, builder = hosts(cmdline=ON)
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"quiet %s"' % ON)
    assert _agreed(env)[0] == "entries-differ"
    checks._uki(builder)
    assert _agreed(env)[0] is None
    assert _plan(env)["notes"][0] == INTEL_RESTART


def test_bluevm_bootargs_unknown_default_entry():
    # Nobody knows which entry starts next, so only a restart can show it
    snapshot = _snapshot("intel", "", None, ON, entries=["quiet", ON], default_index=None)
    plan = bootargs.plan_setup_iommu(snapshot)
    assert (plan.refusals, plan.notes) == ([], [INTEL_RESTART])
    snapshot = _snapshot("intel", "", None, "a", entries=["iommu=off", ""], default_index=None)
    assert bootargs.plan_setup_iommu(snapshot).changes


def _undo_table():
    """{(added, given back): the command to undo it} of the guide's appendix"""
    path = os.path.join(utils.TOPDIR, "docs/BLUEVM-HOST-LAMPIRAN.md")
    with open(path, encoding="utf-8") as f:
        rows = re.findall(r"(?m)^\| (.+?) \| (.+?) \| `(.+? grubby .+)` \|$", f.read())
    table = {tuple(re.sub("[`–]", "", cell) for cell in row[:2]): row[2] for row in rows}
    assert len(table) == len(rows) > 10
    return table


def test_bluevm_bootargs_undo_table():
    # The guide's table is for a host without bluevm-host: it has each change
    # that the planner can make, no other one, and the command that "history"
    # shows for it (S4N-4)
    words = {
        "amd": (("", "amd_iommu=off"), ("", "iommu=off", PT)),
        "intel": (("", ON, OFF, IGFX_OFF, ON_IGFX_OFF), ("", "iommu=off", PT)),
    }
    made = {}
    for vendor, choices in words.items():
        for *args, iommu_pt, groups in itertools.product(*choices, (False, True), (0, 9)):
            line = " ".join(["quiet", *args])
            snapshot = _snapshot(vendor, line, line, line, entries=[line], group_count=groups)
            plan = bootargs.plan_setup_iommu(snapshot, iommu_pt)
            if not plan.refusals and plan.changes:
                step = _only(plan.steps)
                added, given_back = " ".join(step.add), " ".join(step.given_back)
                made[added, given_back] = "cd / && " + _shown(_options("ALL", added, given_back))
    assert made == _undo_table()


def _random_args(rng, vendor):
    """Some kernel arguments, most of them about an IOMMU"""
    words = [
        "quiet",
        "console=a",
        "amd_iommu=on",
        "amd_iommu=off",
        "amd_iommu=fullflush",
        "iommu=off",
        "iommu=pt",
        "iommu=soft",
        "iommu",
        "iommu.strict=1",
        ON,
        OFF,
        IGFX_OFF,
        ON_IGFX_OFF,
        "intel_iommu=igfx_off,on",
        "intel_iommu=sm_on",
        "intel_iommu",
        "root=/dev/a",
    ]
    if rng.random() < 0.5:
        # Then many hosts have the same thing everywhere
        words = {"amd": ["iommu=off", "amd_iommu=off"], "intel": [OFF, "iommu=off", IGFX_OFF]}[
            vendor if vendor != "other" else "amd"
        ]
    return " ".join(rng.choice(words) for _number in range(rng.choice((0, 1, 1, 1, 2, 3))))


def test_bluevm_bootargs_tokens():
    # Whatever the host has: only the fixed arguments, never amd_iommu=on,
    # and only where the inverse call gives back what was there
    rng = random.Random(41)
    sets = {
        "add": {ON, ON_IGFX_OFF, PT},
        "remove": {"amd_iommu=off", OFF, "iommu=off"},
        "replaced": {OFF, IGFX_OFF},
    }
    assert "amd_iommu=on" not in set().union(*sets.values())
    table = _undo_table()
    decided = set()
    for _number in range(20000):
        vendor = rng.choice(("amd", "amd", "intel", "intel", "intel", "other"))
        same = _random_args(rng, vendor)

        def args(same=same, vendor=vendor):
            return same if rng.random() < 0.8 else _random_args(rng, vendor)

        places = (args(), rng.choice((None, args())), rng.choice(("", args(), args())))
        entries = rng.choice((None, [args(), args()]))
        iommu_pt = rng.random() < 0.3
        snapshot = _snapshot(
            vendor,
            *places,
            entries=entries,
            firmware_table_present=rng.random() < 0.95,
            group_count=rng.choice((0, 0, 0, 9)),
        )
        plan = bootargs.plan_setup_iommu(snapshot, iommu_pt)
        advice = [refusal.advice or "" for refusal in plan.refusals]
        # This one shows what is there
        advice += [note for note in plan.notes if not note.startswith(checks.LOST % "")]
        assert "amd_iommu=on" not in " ".join(advice), (vendor, places, entries)
        assert plan.refusals or plan.notes
        assert not (plan.refusals and _asks_restart(plan.notes)), (vendor, places, entries)
        decided.update(refusal.code for refusal in plan.refusals)
        # Every user gets this plan, and only the boot entries refuse a change
        snapshot.entries = snapshot.default_index = None
        user = bootargs.plan_setup_iommu(snapshot, iommu_pt)
        assert user.digest() == plan.digest(), (vendor, places, entries)
        assert not (user.refusals and user.changes)
        assert plan.refusals or not user.refusals
        for change in [] if plan.refusals else plan.changes:
            decided.add("change")
            params = change.params
            assert set(params) == set(sets)
            for name, allowed in sets.items():
                assert set(params[name]) <= allowed, (vendor, places, entries)
            assert "amd_iommu=on" not in change.summary
            assert (PT in params["add"]) <= iommu_pt
            given_back = params["remove"] + params["replaced"]
            assert (" ".join(params["add"]), " ".join(given_back)) in table
            lists = [places[0], places[1], *(entries or ())]
            for text in [text for text in lists if text is not None] + [places[2]] * bool(
                places[2]
            ):
                before = text.split()
                after = checks._grubby(before, params["remove"], params["add"])
                assert after != before
                assert not set(after) & set(given_back)
                for arg in params["add"]:
                    assert after.count(arg) == 1
                back = checks._grubby(after, params["add"], given_back)
                assert sorted(back) == sorted(before), (vendor, places, entries)
    assert decided == {"change", *ARGUMENT_CODES} | {
        "cpu-unsupported",
        "firmware-iommu-off",
        "iommu-inactive",
        "grub-default-empty",
        "kernel-cmdline-missing",
    }


def _kernel_turns_on(vendor, args):
    """What the kernel makes of ``args``: it reads every intel_iommu=, and the last word counts"""
    if vendor == "amd":
        return not {"amd_iommu=off", "iommu=off"} & set(args)
    values = [arg.partition("=")[2] for arg in args if arg.startswith("intel_iommu=")]
    states = [word for word in ",".join(values).split(",") if word in ("on", "off")]
    return states[-1:] == ["on"] and "iommu=off" not in args


def _follow_in_memory(vendor, host, iommu_pt):
    """
    Do what the plan for ``host`` says and restart from its default boot
    entry. places and entries hold lists of arguments, default is the number
    of that entry, and with rescue the last one is the rescue entry. Returns
    iommu_pt for the next plan, or None when nothing is left to do.
    """
    booted, etc, grub = (args if args is None else " ".join(args) for args in host["places"])
    snapshot = _snapshot(
        vendor,
        booted,
        etc,
        grub,
        entries=[" ".join(args) for args in host["entries"]],
        default_index=host["default"],
        group_count=int(_kernel_turns_on(vendor, host["places"][0])),
    )
    if host["rescue"]:
        snapshot.entries[-1].kernel = RESCUE_KERNEL
    if etc is None:
        seed = bootargs._seed_problem(snapshot.entries, host["default"], hostinspect.IOMMU_KEYS)
        snapshot.problems = [seed] if seed else []
    plan = bootargs.plan_setup_iommu(snapshot, iommu_pt)
    advice = _only(plan.refusals).advice if plan.refusals else " ".join(plan.notes)
    if "without --iommu-pt" in advice:
        return False
    booted, etc, grub = host["places"]
    if "Write one line into /etc/kernel/cmdline" in advice:
        host["places"] = (booted, booted, grub)
        return iommu_pt
    if "--set-default=/boot/vmlinuz-0'" in advice:
        host["default"] = 0
        return iommu_pt
    command = re.search(r"Run 'sudo grubby --update-kernel=ALL ([^']*)'", advice)
    kept = None
    if plan.steps and not plan.refusals:
        remove, add = plan.steps[0].given_back, plan.steps[0].add
        kept = host["entries"][-1] if host["rescue"] else None
    elif command:
        options = dict(word.split("=", 1) for word in shlex.split(command.group(1)))
        remove, add = (options.get(name, "").split() for name in ("--remove-args", "--args"))
    elif "Restart " in advice:
        host["places"] = (host["entries"][host["default"]], etc, grub)
        return iommu_pt
    else:
        return None
    etc = checks._grubby(host["entries"][-1] if etc is None else etc, remove, add)
    host["entries"] = [checks._grubby(args, remove, add) for args in host["entries"]]
    if kept is not None:
        host["entries"][-1] = kept
    grub = checks._grubby_defaults(grub, remove, add)
    host["places"] = (host["entries"][host["default"]], etc, grub)
    return iommu_pt


@pytest.mark.parametrize("vendor", ["amd", "intel"])
def test_bluevm_bootargs_advice_ends(vendor):
    # Whoever does what the plan says, and restarts, soon has an IOMMU that
    # is still there after the next start, whatever the host had before
    rng = random.Random(5)
    for _number in range(2000):
        same = _random_args(rng, vendor)

        def args(same=same):
            return (same if rng.random() < 0.6 else _random_args(rng, vendor)).split()

        places = (args(), rng.choice((None, args(), args())), rng.choice(([], args(), args())))
        host = {
            "places": places,
            "entries": [args(), args()],
            "default": rng.choice((0, 0, 1)),
            "rescue": rng.random() < 0.5,
        }
        before = dict(host)
        iommu_pt = rng.random() < 0.3
        for _round in range(8):
            iommu_pt = _follow_in_memory(vendor, host, iommu_pt)
            if iommu_pt is None:
                break
        else:
            raise AssertionError("no end: %s" % before)
        for found in (host["places"][0], host["entries"][host["default"]]):
            assert _kernel_turns_on(vendor, found), before


############################
# What grubby would damage #
############################

# /etc/default/grub with an argument that grubby breaks, loses or does not
# change right, although it exits 0
GRUB_DAMAGED = {
    "no-quotes": "GRUB_CMDLINE_LINUX=quiet",
    "escaped-quote": 'GRUB_CMDLINE_LINUX="quiet dyndbg=\\"file a.c +p\\""',
    "quote": "GRUB_CMDLINE_LINUX='quiet dyndbg=\"file a.c +p\"'",
    "backslashes": 'GRUB_CMDLINE_LINUX="quiet a\\\\b"',
    "ampersand": 'GRUB_CMDLINE_LINUX="quiet a&b"',
    "appended": 'GRUB_CMDLINE_LINUX="quiet"\nGRUB_CMDLINE_LINUX+=" a"',
    "only-appended": 'GRUB_CMDLINE_LINUX+="quiet"',
    "export": 'export GRUB_CMDLINE_LINUX="quiet"',
    "indented": '  GRUB_CMDLINE_LINUX="quiet"',
    "own-value": 'GRUB_CMDLINE_LINUX="quiet"\nGRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX a"',
    "continued": 'GRUB_CMDLINE_LINUX="quiet \\\n a"',
    "continues-another": 'A=b \\\nGRUB_CMDLINE_LINUX="quiet"',
    "two-lines": 'GRUB_CMDLINE_LINUX="quiet\na"',
    "twice": 'GRUB_CMDLINE_LINUX="a"\nGRUB_CMDLINE_LINUX="quiet"',
    "comment-behind": 'GRUB_CMDLINE_LINUX="quiet" # a',
    "more-behind": 'GRUB_CMDLINE_LINUX="quiet"" a"',
    "command-behind": 'GRUB_CMDLINE_LINUX="quiet"; A=b',
    "another-before": 'A=b GRUB_CMDLINE_LINUX="quiet"',
    "condition": 'if true; then GRUB_CMDLINE_LINUX="quiet"; fi',
    "carriage-return": 'GRUB_CMDLINE_LINUX="quiet"\r',
}
# The simulator does not expand these, but a shell does, and grubby writes
# the result back
GRUB_EXPANDED = {
    "variable": 'A=quiet\nGRUB_CMDLINE_LINUX="$A a"',
    "command": 'GRUB_CMDLINE_LINUX="`echo quiet`"',
    "unset": 'GRUB_CMDLINE_LINUX="quiet"\nunset GRUB_CMDLINE_LINUX',
}
GRUB_PLAIN = {
    "double": 'GRUB_CMDLINE_LINUX="quiet a"',
    "single": "GRUB_CMDLINE_LINUX='quiet a'",
    "single-inside": "GRUB_CMDLINE_LINUX=\"quiet a='b'\"",
    "blanks": 'GRUB_CMDLINE_LINUX=" quiet  a " \t',
    "comments": '# GRUB_CMDLINE_LINUX="b"\nGRUB_CMDLINE_LINUX="quiet a"\n  #GRUB_CMDLINE_LINUX=',
    "other-names": 'GRUB_CMDLINE_LINUX_DEFAULT="b"\nGRUB_CMDLINE_LINUX="quiet"\nA=GRUB_CMDLINE\n',
    "similar-name": 'GRUB_CMDLINE_LINUX="quiet"\nMY_GRUB_CMDLINE_LINUX=c',
    "references": 'GRUB_CMDLINE_LINUX="quiet"\nA="$GRUB_CMDLINE_LINUX b"\nB=${GRUB_CMDLINE_LINUX}',
    # Continued lines, but not this one
    "after-comment": '# a\nGRUB_CMDLINE_LINUX="quiet"\nA=b \\\n c=d',
    # Nothing that grubby would change
    "empty": 'GRUB_CMDLINE_LINUX=""',
    "blank": 'GRUB_CMDLINE_LINUX="  "',
    "bare": "GRUB_CMDLINE_LINUX=",
    "none": "GRUB_TIMEOUT=5",
    "nothing": "",
}
NOT_PLAIN = (
    "GRUB_CMDLINE_LINUX in /etc/default/grub is not one plain line with a quoted value, and "
    "grubby would damage it."
)
PLAIN_LINE = (
    'Write it in /etc/default/grub as one line, GRUB_CMDLINE_LINUX="...", without the characters '
    '" \\ $ ` and & between the quotes, and name the variable in no other line.'
)


BROKEN_DEFAULTS = (
    "A shell cannot read /etc/default/grub, for example because a quotation mark is missing.",
    "Repair /etc/default/grub.",
)


def _break_defaults(env):
    """A shell finds nothing in the file any more"""
    fakes.SysfsBuilder(env.root).write(GRUB_DEFAULTS, 'A="b\n' + _read(env, GRUB_DEFAULTS))


def _repair_defaults(env):
    _edit(env, GRUB_DEFAULTS, 'A="b\n', "")


def _then_setup(*options):
    """The end of an advice that names a repair"""
    return " Then run '%s'." % " ".join(["sudo bluevm-host setup-iommu", *options])


def _problems(env):
    return [
        (each.code, each.message, each.advice) for each in hostinspect.cmdline_problems(env.hostfs)
    ]


def _refused_format(env, *wanted):
    """
    The plan and check #4 both refuse with ``wanted``, a list of (code,
    message, advice), as root and as a normal user, and grubby is never
    asked to change anything
    """
    assert _problems(env) == list(wanted)
    for each in (env, _as_user(env)):
        for options in ((), ("--iommu-pt",)):
            refusals = _plan(each, *options, wanted=hostcli.EXIT_REFUSED)["refusals"]
            assert [(r["code"], r["message"], r["advice"]) for r in refusals] == [
                (code, message, advice + _then_setup(*options)) for code, message, advice in wanted
            ]
        result = checks._one(each, "iommu-params")
        assert (result.status, result.action) == (checks.ERROR, None)
        assert result.detail.split("\n")[1:] == [message for _code, message, _advice in wanted]
        assert result.advice == " ".join(
            [advice for _code, _message, advice in wanted]
            + ["Then run 'sudo bluevm-host check' again."]
        )
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert _updates(env) == []
    assert fakes.txid_dirs(env.root) == []


@pytest.mark.parametrize("name", sorted(GRUB_DAMAGED) + sorted(GRUB_EXPANDED))
def test_bluevm_bootargs_grub_format(hosts, name):
    env, builder = hosts(cmdline="")
    text = dict(GRUB_DAMAGED, **GRUB_EXPANDED)[name] + "\n"
    builder.write(GRUB_DEFAULTS, text)
    _refused_format(env, ("grub-default-format", NOT_PLAIN, PLAIN_LINE))
    # When nothing has to change, the form does not matter
    builder.iommu_group(0, [])
    assert _plan(env)["notes"] == ACTIVE["intel"]
    # This is what grubby would have done
    _grubby(env, "--update-kernel=ALL", "--args=" + ON)
    added = ON in fakes.FakeGrubby._sourced(_read(env, GRUB_DEFAULTS)).split()
    _grubby(env, "--update-kernel=ALL", "--remove-args=" + ON)
    assert (added and _read(env, GRUB_DEFAULTS) == text) == (name in GRUB_EXPANDED)


@pytest.mark.parametrize("name", sorted(GRUB_PLAIN))
def test_bluevm_bootargs_grub_plain(hosts, name):
    env, builder = hosts(cmdline="")
    builder.write(GRUB_DEFAULTS, GRUB_PLAIN[name] + "\n")
    assert _problems(env) == []
    assert checks._one(env, "iommu-params").action == "setup-iommu"
    before = _args(env)
    txid = _setup(env)
    if before[GRUB_DEFAULTS]:
        assert _args(env)[GRUB_DEFAULTS] == sorted(before[GRUB_DEFAULTS] + [ON])
    _run(env, "rollback", txid, "--yes")
    assert _args(env) == before
    # Only quotes and blanks can differ, and only in this one line
    after = _read(env, GRUB_DEFAULTS).split("\n")
    wanted = GRUB_PLAIN[name].split("\n") + [""]
    assert len(after) == len(wanted)
    for new, old in zip(after, wanted):
        if not old.startswith("GRUB_CMDLINE_LINUX="):
            assert new == old


def test_bluevm_bootargs_broken_defaults(hosts):
    # Not a file for a shell. Only that is in the way, and no tool of the
    # distribution could work with it either.
    env, builder = hosts(cmdline="")
    _break_defaults(env)
    message, advice = BROKEN_DEFAULTS
    _refused_format(env, ("grub-default-format", message, advice))
    for each in (env, _as_user(env)):
        backend = checks._one(each, "boot-backend")
        assert (backend.status, backend.advice) == (checks.WARNING, advice)
        assert message in backend.detail.split("\n")
        # Every read of the file prints this
        warnings = fakes.run_cli(each, SETUP)[2]
        assert warnings.count("Could not parse /etc/default/grub") == 1
    # With another reason a repair would not be enough
    builder.write("/run/ostree-booted", "")
    for each in (env, _as_user(env)):
        code, text, _advice = _refusal(each)
        assert (code, "(ostree, no-bls)" in text) == ("backend", True)
        backend = checks._one(each, "boot-backend")
        assert message not in backend.detail
        assert "the tool of the distribution" in backend.advice
    builder.remove("/run/ostree-booted")
    # No file at all is not in the way
    builder.remove(GRUB_DEFAULTS)
    assert _problems(env) == []
    assert checks._one(env, "iommu-params").action == "setup-iommu"


@pytest.mark.parametrize("active", [True, False])
def test_bluevm_bootargs_broken_defaults_in_the_check(hosts, caplog, active):
    # The check does not repeat that warning: it reads the file once, and
    # once more for the boot backend when the IOMMU is off
    env, builder = hosts(cmdline="")
    _break_defaults(env)
    if active:
        builder.iommu_group(0, [])
    for each in (env, _as_user(env)):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="virtinst"):
            checks._one(each, "iommu-params")
        reads = [record.getMessage().partition(": ")[0] for record in caplog.records]
        assert reads == ["Could not parse /etc/default/grub"] * (1 if active else 2)


NO_ROOT = (
    "kernel-cmdline-format",
    "/etc/kernel/cmdline has no root= parameter. The next installed kernel takes its parameters "
    "from this file and would not start.",
    "Write one line into /etc/kernel/cmdline with the parameters of the running system: those in "
    "/proc/cmdline without BOOT_IMAGE= and initrd=.",
)
MORE_LINES = (
    "kernel-cmdline-format",
    "/etc/kernel/cmdline has more than one line, and grubby would keep only the first one.",
    "Write all parameters of /etc/kernel/cmdline into its first line.",
)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("", NO_ROOT),
        ("\n", NO_ROOT),
        ("ro quiet\n", NO_ROOT),
        ("ro xroot=/dev/a root\n", NO_ROOT),
        (BASE + "\nquiet\n", MORE_LINES),
        ("ro\n" + BASE + "\n", MORE_LINES),
        ("\n" + BASE, MORE_LINES),
        ("# made by hand\n" + BASE + "\n", MORE_LINES),
    ],
)
def test_bluevm_bootargs_kernel_cmdline_format(hosts, text, problem):
    env, builder = hosts()
    builder.write(CMDLINE, text)
    _refused_format(env, problem)
    # This is what grubby would have done: a second line is lost, and a
    # kernel that is installed next starts without root=
    _grubby(env, "--update-kernel=ALL", "--args=" + ON)
    _grubby(env, "--update-kernel=ALL", "--remove-args=" + ON)
    after = _read(env, CMDLINE)
    assert after.split() == text.split("\n")[0].split()
    assert after.split() != text.split() or "root=" not in after.replace("xroot=", "")


def test_bluevm_bootargs_kernel_cmdline_plain(hosts):
    env, builder = hosts()
    for text in (BASE, BASE + "\n", "  %s \n\n \n" % BASE):
        builder.write(CMDLINE, text)
        assert _problems(env) == []
        assert checks._one(env, "iommu-params").action == "setup-iommu"
        before = _args(env)
        _run(env, "rollback", _setup(env), "--yes")
        assert _args(env) == before


def _make_link(env, path):
    """Move a file and leave a symbolic link to it"""
    builder = fakes.SysfsBuilder(env.root)
    builder.write(path + ".moved", _read(env, path))
    builder.symlink(path, path + ".moved")


def _link_problem(path):
    """(message, advice) about a symbolic link at ``path``"""
    return (
        path + " is a symbolic link, and bluevm-host changes only regular files.",
        "Replace the link %s with a copy of the file." % path,
    )


def test_bluevm_bootargs_links(hosts):
    # grubby writes through one of the links and replaces the other one
    env, builder = hosts(cmdline="")
    for path in (GRUB_DEFAULTS, CMDLINE):
        _make_link(env, path)
    wanted = [
        ("grub-default-format", *_link_problem(GRUB_DEFAULTS)),
        ("kernel-cmdline-format", *_link_problem(CMDLINE)),
    ]
    _refused_format(env, *wanted)
    # Also a link to a file without an argument that grubby could change, and
    # one to nothing
    builder.write(GRUB_DEFAULTS + ".moved", "GRUB_CMDLINE_LINUX=\n")
    builder.remove(CMDLINE + ".moved")
    _refused_format(env, *wanted)


@pytest.mark.parametrize("name", [KERNELS[0], RESCUE])
def test_bluevm_bootargs_linked_entry(hosts, name):
    # The change would end before its first grubby call every time
    env, builder = hosts(OFF, cmdline=OFF)
    path = _entry_path(name)
    text = _read(env, path)
    _make_link(env, path)
    message, advice = _link_problem(path)
    start = _files(env)
    for options in ((), ("--iommu-pt",)):
        assert _refusal(env, *options) == (
            "entry-format",
            message,
            advice + _then_setup(*options),
        )
        digest = _plan(_as_user(env), *options)["digest"]
        assert _plan(env, *options, wanted=hostcli.EXIT_REFUSED)["digest"] == digest
    assert _agreed(env)[0] == "entry-format"
    assert _agreed(_as_user(env))[0] is None
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert (_updates(env), _files(env)) == ([], start)
    builder.remove(path)
    builder.write(path, text)
    assert _agreed(env)[0] is None
    _setup(env)


##########################
# Hosts that are refused #
##########################

MOUNT_BOOT = "Mount /boot, so that 'sudo grubby --info=ALL' lists the boot entries."


def _unmount_boot(env):
    """Take the boot entries away; returns the function that brings them back"""
    path = os.path.join(env.root, ENTRIES[1:])
    os.rename(path, path + ".away")
    os.mkdir(path, 0o700)

    def mount():
        os.rmdir(path)
        os.rename(path + ".away", path)

    return mount


def test_bluevm_bootargs_no_entries(hosts):
    env, builder = hosts()
    user = _as_user(env)
    _unmount_boot(env)

    def refused():
        for options in ((), ("--iommu-pt",)):
            assert _refusal(env, *options) == (
                "no-boot-entries",
                "grubby lists no boot entry, so /boot is empty or not mounted.",
                MOUNT_BOOT + _then_setup(*options),
            )
            digests = [_json(user, "setup-iommu", "--dry-run", *options)["plan"]["digest"]]
            digests += [_plan(env, *options, wanted=hostcli.EXIT_REFUSED)["digest"]]
            assert digests[0] == digests[1]
        backend = checks._one(env, "boot-backend")
        assert (backend.status, backend.advice) == (checks.WARNING, MOUNT_BOOT)
        assert backend.detail.endswith(
            "\nno-boot-entries: grubby lists no boot entry, so /boot is empty or not mounted"
        )
        _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
        assert _updates(env) == []
        return checks._one(env, "iommu-params")

    result = refused()
    assert (result.action, "(no-boot-entries)" in result.detail) == (None, True)
    assert result.advice == MOUNT_BOOT
    # A normal user sees no entry in any case, and is told so
    needs_root = NEEDS_ROOT.splitlines()
    plan = _plan(user)
    assert plan["changes"]
    assert not plan["refusals"]
    assert plan["notes"][-2:] == needs_root
    assert checks._one(user, "iommu-params").action == "setup-iommu"
    # The files have the parameter, but no entry can bring it to a restart
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"quiet %s"' % ON)
    result = refused()
    assert (result.action, result.detail) == (None, INTEL_RESTART)
    assert result.advice == "Restart the computer. If the IOMMU stays off: " + MOUNT_BOOT
    plan = _plan(user)
    assert (plan["notes"], plan["complete_view"]) == ([INTEL_RESTART] + needs_root, False)
    # With an IOMMU that is on, nothing is missing
    builder.iommu_group(0, [])
    assert _plan(env)["notes"][0] == ACTIVE["intel"][0]


def test_bluevm_bootargs_no_entries_needed(hosts):
    # Unified kernel images need no boot entry, so nothing says that /boot
    # is not mounted
    env, builder = hosts()
    checks._uki(builder)
    _unmount_boot(env)
    code, message, advice = _refusal(env)
    assert (code, "(uki)" in message) == ("backend", True)
    assert advice == checks.BY_TOOL % ("Set " + ON)
    assert _agreed(env)[0] == "backend"
    backend = checks._one(env, "boot-backend")
    assert "no-boot-entries" not in backend.detail
    assert "the tool of the distribution" in backend.advice
    # Only a restart is missing
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"quiet %s"' % ON)
    for each in (env, _as_user(env)):
        assert _agreed(each)[0] is None
        assert _plan(each)["notes"][0] == INTEL_RESTART


class _Unmounting(fakes.FakeGrubby):
    """/boot goes away right after a change of every entry"""

    def _update_all(self, entries, data, remove, add, limit):
        errors = super()._update_all(entries, data, remove, add, limit)
        _unmount_boot(self.env)
        return errors


def test_bluevm_bootargs_entries_vanish(hosts, monkeypatch):
    # No entry is never a success, neither for the change nor for the undo
    env, _builder = hosts()
    start = fakes.host_tree(env.root)
    with monkeypatch.context() as patch:
        patch.setitem(fakes.SIMULATORS, "grubby", _Unmounting)
        out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    env = fakes.make_env(os.path.dirname(env.root))
    assert "grubby lists no boot entry, so /boot is empty or not mounted." in out
    [txid] = fakes.txid_dirs(env.root)
    assert _record(env, txid)["state"] == "restore-failed"
    result = _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_REFUSED)
    assert "grubby lists no boot entry" in result
    path = os.path.join(env.root, ENTRIES[1:])
    os.rmdir(path)
    os.rename(path + ".away", path)
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start


def test_bluevm_bootargs_entries_unreadable(hosts):
    env, builder = hosts()
    grubby = fakes.FakeGrubby(env)
    grubby.script(fail=["info"])
    for options in ((), ("--iommu-pt",)):
        code, message, advice = _refusal(env, *options)
        assert code == "entries-unreadable"
        assert message.startswith("The boot entries cannot be read: ")
        assert "fake grubby: --info=ALL failed" in message
        assert advice == "Find out why 'sudo grubby --info=ALL' fails." + _then_setup(*options)
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert _updates(env) == []
    # Every user gets the plan, and root adds only the refusal to it
    assert _plan(_as_user(env))["digest"] == _plan(env, wanted=hostcli.EXIT_REFUSED)["digest"]
    assert _agreed(env)[0] == "entries-unreadable"
    assert _agreed(_as_user(env))[0] is None
    # The default entry alone need not be known
    grubby.script(fail=["default-index"])
    plan = _plan(env)
    assert plan["changes"]
    assert plan["complete_view"] is True
    # A restart seems to be all that is missing. Whether it helps is in the
    # entries that root could not read either.
    grubby.script(fail=["info"])
    builder.write(CMDLINE, "%s %s\n" % (BASE, ON))
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"quiet %s"' % ON)
    plan = _plan(env)
    assert plan["notes"] == [INTEL_RESTART, message]
    assert (plan["changes"], plan["complete_view"]) == ([], False)
    assert message in _run(env, *SETUP)
    result = checks._one(env, "iommu-params")
    assert result.advice == (
        "Restart the computer. If the IOMMU stays off: Find out why 'sudo grubby --info=ALL' "
        "fails. Then run 'sudo bluevm-host check' again."
    )


MISREAD = (
    "grubby would damage these boot entries, because it does not read their arguments right: %s"
)
ONE_LINE = (
    "Compare 'sudo grubby --info=ALL' with the files in /boot/loader/entries. Each needs one line "
    "that starts with 'options', a space and all arguments, root= among them."
)


# Without /etc/kernel/cmdline the arguments of the last entry, the rescue one,
# count as well, but not when nobody knows them
@pytest.mark.parametrize("name", [KERNELS[0], RESCUE])
@pytest.mark.parametrize("form", ["tab", "two-lines", "word", "value", "indented", "no-root"])
def test_bluevm_bootargs_entry_format(hosts, form, name):
    env, builder = hosts()
    path = _entry_path(name)
    text = _read(env, path)
    [options] = [line for line in text.split("\n") if line.startswith("options ")]
    builder.write(
        path,
        {
            "tab": text.replace("options ", "options\t"),
            "two-lines": text + options + "\n",
            # sed replaces every line that starts with these letters
            "word": text + "options-old quiet\n",
            "value": text + "options=quiet\n",
            # GRUB reads it, but grubby does not
            "indented": text + "  options quiet\n",
            "no-root": text.replace("root=", "xroot="),
        }[form],
    )
    before = _read(env, path)
    code, message, advice = _refusal(env)
    assert code == "entry-format"
    assert message == MISREAD % _entry_id(name)
    assert advice == ONE_LINE + _then_setup()
    assert _agreed(env)[0] == code
    assert _agreed(_as_user(env))[0] is None
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert (_updates(env), _read(env, path)) == ([], before)
    assert _plan(_as_user(env))["digest"] == _plan(env, wanted=hostcli.EXIT_REFUSED)["digest"]
    if form not in ("indented", "no-root"):
        # This is what grubby would have done
        _grubby(env, "--update-kernel=ALL", "--args=" + ON)
        _grubby(env, "--update-kernel=ALL", "--remove-args=" + ON)
        assert _read(env, path) != before


def test_bluevm_bootargs_entry_id(hosts):
    # The id is the name of a file in the directory of the entries
    env, builder = hosts()
    builder.write("/boot/loader/other.conf", "options root=a\n")
    # grubby reads the arguments of this line, because "[ \t]" is no tab for
    # grep but also the letter
    builder.write(ENTRIES + "/letter.conf", "optionst root=a\n")
    for name, wanted in (
        (_entry_id(KERNELS[0]), []),
        ("../other", ["../other"]),
        ("letter", ["letter"]),
    ):
        entry = hostinspect.BootEntry(0, RESCUE_KERNEL, ["root=a"], None, "a", name)
        problems = bootargs._entry_problems(env.hostfs, [entry])
        assert [each.message for each in problems] == [MISREAD % text for text in wanted]


# Arguments that grubby changes whatever it has to do: its shell takes a word
# for a pattern of the names in / and puts one space between two words, sed
# has its own use for two characters, a word in a value counts as a key, and
# what comes behind an open quote is a part of its argument
DAMAGED_ARGS = {
    "backslash": "memmap=64K\\$0x7ddf0000",
    "ampersand": "a=b&c",
    "star": 'dyndbg="file * +p"',
    "question-mark": 'a="b ?oot c"',
    "bracket": 'a="b [a-e]oot c"',
    "path": 'a="b /et*/kernel c"',
    "blanks": 'a="b  c"',
    "tab": 'a="b\tc"',
    "iommu": 'dyndbg="module iommu +p"',
    "open-quote": 'x="a',
    "open-quote-words": 'dyndbg="file a.c +p',
    "open-quote-third": 'a="b"c"',
}
# (the name of one, the arguments before it)
DAMAGED_ROWS = [(name, "") for name in sorted(DAMAGED_ARGS)] + [("open-quote", OFF + " ")]
# The same characters where they do no harm
HARMLESS_ARGS = (
    'trace_event=kvm:* a=? b=[c] dyndbg="file drivers/usb/* +p" "c=d e" f=iommu isolcpus=1,2-3'
)


def _damaged_by_shell(places):
    """The message about ``places``, {the name of a place: its arguments}"""
    parts = ["%s: %s" % (place, hostrun.printable(args)) for place, args in places.items()]
    return (
        "grubby would damage these kernel parameters, because it reads them like a shell: "
        + "; ".join(parts)
    )


def _take_out(path):
    return "Take them out of %s, or change the kernel parameters there with an editor." % path


def _add_and_remove(env, *paths):
    """
    What grubby does to every place for the largest change and for its undo.
    Returns those of ``paths`` whose new arguments the kernel does not see,
    or that do not get their text back.
    """
    texts = {path: _read(env, path) for path in paths}
    _grubby(env, "--update-kernel=ALL", "--args=%s %s" % (ON, PT))
    hidden = [path for path in paths if ON not in hostinspect.parse_cmdline(_read(env, path))]
    _grubby(env, "--update-kernel=ALL", "--remove-args=%s %s" % (ON, PT))
    return [path for path in paths if path in hidden or _read(env, path) != texts[path]]


@pytest.mark.parametrize(("name", "before"), DAMAGED_ROWS)
def test_bluevm_bootargs_damaged_args(hosts, name, before):
    args = DAMAGED_ARGS[name]
    env, builder = hosts(before, cmdline=before)
    paths = {_entry_id(each): _entry_path(each) for each in (KERNELS[0], RESCUE)}
    for each in (KERNELS[0], RESCUE):
        # A quote can be open only in the last one
        _set_options(builder, each, "%s %s %s%s" % (BASE, HARMLESS_ARGS, before, args))
    start = _files(env)
    message = _damaged_by_shell(dict.fromkeys(paths, args))
    for options in ((), ("--iommu-pt",)):
        assert _refusal(env, *options) == (
            "entry-format",
            message,
            _take_out(ENTRIES) + _then_setup(*options),
        )
        # Only root sees it, and it is no other plan
        digest = _plan(_as_user(env), *options)["digest"]
        assert _plan(env, *options, wanted=hostcli.EXIT_REFUSED)["digest"] == digest
    assert _agreed(env)[0] == "entry-format"
    assert _agreed(_as_user(env))[0] is None
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert (_updates(env), _files(env)) == ([], start)
    # This is what grubby would have done
    assert _add_and_remove(env, *paths.values()) == list(paths.values())


@pytest.mark.parametrize(("name", "before"), DAMAGED_ROWS)
def test_bluevm_bootargs_damaged_args_of_the_file(hosts, name, before):
    args = DAMAGED_ARGS[name]
    env, builder = hosts(before)
    builder.write(CMDLINE, "%s %s %s%s\n" % (BASE, HARMLESS_ARGS, before, args))
    if name == "ampersand":
        # No sed writes this file
        assert _problems(env) == []
        before = _read(env, CMDLINE)
        _run(env, "rollback", _setup(env, "--iommu-pt"), "--yes")
        assert _read(env, CMDLINE) == before
        return
    message = _damaged_by_shell({CMDLINE: args})
    _refused_format(env, ("kernel-cmdline-format", message, _take_out(CMDLINE)))
    assert _add_and_remove(env, CMDLINE) == [CMDLINE]


@pytest.mark.parametrize("args", ["b ?oot", "a='b * c'"])
def test_bluevm_bootargs_damaged_args_of_the_defaults(hosts, args):
    # A plain line, but one word in it is a pattern
    env, _builder = hosts(cmdline="", grub='"quiet %s"' % args)
    [word] = [word for word in args.split() if set(word) & set("*?")]
    message = _damaged_by_shell({"GRUB_CMDLINE_LINUX": word})
    _refused_format(env, ("grub-default-format", message, _take_out(GRUB_DEFAULTS)))
    before = _args(env)[GRUB_DEFAULTS]
    _add_and_remove(env)
    assert _args(env)[GRUB_DEFAULTS] != before


def test_bluevm_bootargs_defaults_not_utf8(hosts):
    # sed replaces the line only up to such a byte, and leaves the rest of
    # the old one behind the new one, where no shell can read it
    env, builder = hosts(cmdline="")
    start = "GRUB_TIMEOUT=5 # \xe9\n".encode("latin-1")
    line = 'GRUB_CMDLINE_LINUX="quiet c=\u00e9 %sb=1"\n'
    builder.write(GRUB_DEFAULTS, start + (line % "a=\udce9 ").encode("utf-8", "surrogateescape"))
    message = _damaged_by_shell({"GRUB_CMDLINE_LINUX": "a=\ufffd"})
    _refused_format(env, ("grub-default-format", message, _take_out(GRUB_DEFAULTS)))
    _add_and_remove(env)
    assert hostinspect.grub_cmdline(env.hostfs) is None
    # In another line it does no harm, nor does any other character
    builder.write(GRUB_DEFAULTS, start + (line % "").encode("utf-8"))
    assert _problems(env) == []
    before = _files(env)
    _run(env, "rollback", _setup(env, "--iommu-pt"), "--yes")
    assert _files(env) == before


@pytest.mark.parametrize(
    ("args", "named"),
    [
        ("-n", "-n"),
        ("-e -neE -E a -n", "-e -neE -E"),
        # The change takes away what stands before it
        ("%s %s -n" % (PT, OFF), "-n"),
        # These are no options of "echo", or do not come first
        ("-x -n", None),
        ("-nx", None),
        ("- -e", None),
        ("--n", None),
    ],
)
def test_bluevm_bootargs_dropped_by_echo(hosts, args, named):
    env, builder = hosts(cmdline="", grub='"%s quiet"' % args)
    for name in (*KERNELS, RESCUE):
        _set_options(builder, name, "%s %s" % (args, BASE))
    builder.write(CMDLINE, "%s %s\n" % (args, BASE))
    if named is None:
        before = _files(env)
        _run(env, "rollback", _setup(env, "--iommu-pt"), "--yes")
        assert _files(env) == before
        return
    refusals = _plan(env, wanted=hostcli.EXIT_REFUSED)["refusals"]
    entries = dict.fromkeys(map(_entry_id, (*reversed(KERNELS), RESCUE)), named)
    assert [(refusal["code"], refusal["message"]) for refusal in refusals] == [
        ("grub-default-format", _damaged_by_shell({"GRUB_CMDLINE_LINUX": named})),
        ("kernel-cmdline-format", _damaged_by_shell({CMDLINE: named})),
        ("entry-format", _damaged_by_shell(entries)),
    ]
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    # This is what grubby would have done
    before = _args(env)
    _add_and_remove(env)
    after = _args(env)
    assert [place for place in before if after[place] != before[place]] == list(before)


def test_bluevm_bootargs_dot_patterns(hosts):
    # Before bash 5.2 a pattern also matches "." and "..", which are in no
    # listing of /
    env, _builder = hosts(cmdline="", grub='"quiet .?"')
    message = _damaged_by_shell({"GRUB_CMDLINE_LINUX": ".?"})
    _refused_format(env, ("grub-default-format", message, _take_out(GRUB_DEFAULTS)))


def test_bluevm_bootargs_harmless_args(hosts):
    env, builder = hosts()
    line = "%s %s" % (BASE, HARMLESS_ARGS)
    for name in (*KERNELS, RESCUE):
        _set_options(builder, name, line)
    builder.write(CMDLINE, line + "\n")
    builder.grub_defaults(GRUB_CMDLINE_LINUX="\"quiet b=[c] a='b c'\"")
    start = _files(env)
    txid = _setup(env, "--iommu-pt")
    assert _agreed(env)[0] is None
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start


@pytest.mark.parametrize("arg", ["trace_event=kvm:*", "a=?", "b=[c]"])
@pytest.mark.parametrize("place", [KERNELS[0], RESCUE, CMDLINE, GRUB_DEFAULTS, "/proc/cmdline"])
def test_bluevm_bootargs_patterns(hosts, place, arg):
    # No name in / matches it, but nobody knows the directory of the user, so
    # the command has to run in /, unless only this boot has the pattern
    off = "iommu=off"
    line = "%s %s %s" % (BASE, off, arg)

    def prepare(grub):
        env, builder = hosts(off, vendor="AuthenticAMD", cmdline=off, grub='"%s"' % grub)
        if place == CMDLINE:
            builder.write(CMDLINE, line + "\n")
        elif place == GRUB_DEFAULTS:
            builder.grub_defaults(GRUB_CMDLINE_LINUX='"%s %s"' % (grub, arg))
        elif place == "/proc/cmdline":
            builder.cmdline(line)
        else:
            _set_options(builder, place, line)
        return env, builder

    typed = "" if place == "/proc/cmdline" else "cd / && "
    typed += "sudo grubby --update-kernel=ALL "
    env, builder = prepare("quiet")
    advice = "Run '%s--remove-args=\"%s\"', then restart the computer." % (typed, off)
    assert _agreed(env)[:2] == ("entries-differ", advice)
    _follow(env, builder, advice)
    assert _agreed(env)[0] is None

    # The undo without bluevm-host: for later, and after a rollback that failed
    env, _builder = prepare("quiet " + off)
    txid = _setup(env, "--iommu-pt")
    undo = '%s--remove-args="%s" --args="%s"' % (typed, PT, off)
    text = _record(env, txid)["steps"][0]["recovery"]["text"]
    assert text.endswith(" run instead: " + undo)
    fakes.FakeGrubby(env).script(unwritable=[_entry_path(KERNELS[0])])
    out = _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert "\n  %s\n" % undo in out


def test_bluevm_bootargs_patterns_later(hosts):
    # The arguments of now count, also those of an entry that came later, and
    # those from before the change when nobody can read them
    env, builder = hosts(cmdline="")
    txid = _setup(env)
    step = _only(txn.load_steps(_record(env, txid)))
    undo = 'sudo grubby --update-kernel=ALL --remove-args="%s"' % ON
    assert step.manual_undo(env, None)[0] == undo
    builder.simulate_kernel_update(NEW_KERNELS[0])
    _edit(env, _entry_path(NEW_KERNELS[0]), ON, "a=? " + ON)
    assert step.manual_undo(env, None)[0] == "cd / && " + undo
    fakes.FakeGrubby(env).script(fail=["info"])
    assert step.manual_undo(env, None)[0] == undo
    step.before["entries"][0]["args"].append("a=?")
    assert step.manual_undo(env, None)[0] == "cd / && " + undo


def test_bluevm_bootargs_every_problem(hosts):
    # All that has to be repaired, at once
    env, builder = hosts()
    builder.write(GRUB_DEFAULTS, "GRUB_CMDLINE_LINUX=quiet\n")
    builder.write(CMDLINE, "")
    builder.write(_entry_path(KERNELS[0]), "title x\nlinux /vmlinuz-%s\n" % KERNELS[0])
    _make_link(env, _entry_path(KERNELS[0]))
    codes = ["grub-default-format", "kernel-cmdline-format", "entry-format", "entry-format"]
    refusals = _plan(env, wanted=hostcli.EXIT_REFUSED)["refusals"]
    assert [refusal["code"] for refusal in refusals] == codes
    # Before any advice that names a grubby command
    builder.write(GRUB_DEFAULTS, "GRUB_CMDLINE_LINUX=intel_iommu=sm_on\n")
    refusals = _plan(env, wanted=hostcli.EXIT_REFUSED)["refusals"]
    assert [refusal["code"] for refusal in refusals] == codes


def _crash(env, argv, *point, **kwargs):
    """Run ``argv`` until a power cut at a fault point; returns the env after the next start"""
    env.faults = fakes.FaultPlan().at(*point, crash=True, **kwargs)
    fakes.run_cli(env, argv, expect_crash=True)
    return fakes.recover(env.faults.frozen)


# Hosts where the advice of check "iommu-params" names a grubby command for
# all boot entries: the arguments of hosts()
WITH_COMMAND = {
    "amd-differs": (("iommu=off",), {"vendor": "AuthenticAMD", "grub": '"rhgb quiet"'}),
    "intel-differs": (("iommu=off",), {"grub": '"rhgb quiet"'}),
    "intel-value": (("intel_iommu=sm_on",), {}),
    "stale-entry": ((), {"cmdline": ON, "grub": '"rhgb %s"' % ON}),
}
# What keeps every such command away: the code of its refusal, what makes
# the host like that, and whether a normal user sees it too
IN_THE_WAY = {
    "entry-format": (
        lambda env: _edit(env, _entry_path(KERNELS[0]), "options ", "options\t"),
        False,
    ),
    "no-boot-entries": (lambda env: _unmount_boot(env) and None, False),
    "entries-unreadable": (lambda env: fakes.FakeGrubby(env).script(fail=["info"]), False),
    "container": (lambda env: fakes.SysfsBuilder(env.root).write("/run/.containerenv", ""), True),
    "open-transaction": (
        lambda env: _crash(env, OTHER_CHANGE, "rename", path="/etc/modprobe.d/*"),
        True,
    ),
    "kernel-cmdline-format": (lambda env: fakes.SysfsBuilder(env.root).write(CMDLINE, ""), True),
    "kernel-cmdline-missing": (
        lambda env: (
            fakes.SysfsBuilder(env.root).remove(CMDLINE),
            _edit(env, _entry_path(RESCUE), " ro ", " ro a=1 "),
        )
        and None,
        False,
    ),
}


@pytest.mark.usefixtures("other_operation")
@pytest.mark.parametrize("code", sorted(IN_THE_WAY))
@pytest.mark.parametrize("name", sorted(WITH_COMMAND))
def test_bluevm_bootargs_no_command(hosts, name, code):
    # The check, too, names no grubby command that would damage something,
    # that a container cannot run, or that hides an unfinished change
    args, kwargs = WITH_COMMAND[name]
    prepare, for_everybody = IN_THE_WAY[code]
    env, _builder = hosts(*args, **kwargs)
    assert "sudo grubby --update-kernel=ALL" in checks._one(env, "iommu-params").advice
    env = prepare(env) or env
    user = fakes.make_env(os.path.dirname(env.root), root=env.root, euid=1000)
    for each in (env, user) if for_everybody else (env,):
        result = checks._one(each, "iommu-params")
        assert result.action is None
        refusals = bootargs.setup_refusals(each)
        for text in (result.advice, *(refusal.advice for refusal in refusals)):
            assert "--update-kernel" not in text
        if not refusals:
            # As far as this run can see, only a restart is missing
            assert result.status == checks.WARNING
            assert result.advice.startswith("Restart the computer.")
            assert _plan(each)["notes"][0].startswith("Restart to apply ")
            continue
        assert [refusal.code for refusal in refusals] == [code]
        if code == "no-boot-entries":
            assert "Mount /boot" in result.advice
        else:
            assert refusals[0].message in result.detail.split("\n")


@pytest.mark.parametrize("name", [KERNELS[0], RESCUE])
@pytest.mark.parametrize(
    ("args", "options", "extra", "code"),
    [
        ("", (), IGFX_OFF, "entry-value"),
        ("", ("--iommu-pt",), "iommu=soft", "entry-value"),
        (OFF, (), "", "entries-differ"),
        (OFF, (), OFF + " " + OFF, "duplicate-args"),
    ],
)
def test_bluevm_bootargs_entry_refusals(hosts, name, args, options, extra, code):
    # What the inverse call could not give back to one entry
    env, builder = hosts(args, cmdline=args)
    _set_options(builder, name, BASE + " " + extra)
    start = fakes.host_tree(env.root)
    user = _plan(_as_user(env), *options)
    assert user["changes"]
    assert not user["refusals"]
    root = _plan(env, *options, wanted=hostcli.EXIT_REFUSED)
    assert [refusal["code"] for refusal in root["refusals"]] == [code]
    assert _entry_id(name) in root["refusals"][0]["message"].replace(fakes.MACHINE_ID + ".", "")
    assert root["refusals"][0]["advice"].endswith(SHOW_ENTRIES)
    # Root's refusal is no other plan (section 5.3)
    assert user["digest"] == root["digest"]
    # The check offers what works, which is never --iommu-pt
    assert _agreed(_as_user(env))[0] is None
    assert _agreed(env)[0] == (None if options else code)
    expected = ("--expect-plan", user["digest"])
    obj = _json(env, *SETUP, *options, *expected, wanted=hostcli.EXIT_REFUSED)
    assert obj["result"] is None
    assert _updates(env) == []
    assert fakes.host_tree(env.root) == start
    # Also when nobody knows which entry starts next
    fakes.FakeGrubby(env).script(fail=["default-index"])
    assert _agreed(env)[0] == (None if options else code)


@pytest.mark.parametrize(
    ("prepare", "code", "reasons"),
    [
        (lambda b: b.write("/run/ostree-booted", ""), "backend", "ostree"),
        (lambda b: b.write("/etc/kernel/install.conf", "layout=bls\n"), "backend", "sdubby"),
        (lambda b: b.remove("/usr/bin/grubby"), "backend", "no-grubby"),
        (
            lambda b: b.grub_defaults(
                GRUB_CMDLINE_LINUX='"quiet iommu=off"', GRUB_ENABLE_BLSCFG="false"
            ),
            "backend",
            "no-bls",
        ),
        (checks._uki, "backend", "uki"),
        (checks._kernelopts, "kernelopts", None),
    ],
)
def test_bluevm_bootargs_backend(hosts, prepare, code, reasons):
    env, builder = hosts("iommu=off")
    prepare(builder)
    if code == "kernelopts":
        # As grubby lists it when grubenv does not have the variable
        _set_options(builder, KERNELS[0], "$kernelopts")
    found, message, advice = _refusal(env)
    assert found == code
    by_tool = (
        "Set intel_iommu=on and remove iommu=off with the tool of the distribution, then restart "
        "the computer."
    )
    if code == "kernelopts":
        assert message == (
            "A boot entry takes its parameters from the variable $kernelopts, and grubby skips "
            "such an entry."
        )
        show = " 'sudo grep -r kernelopts /boot/loader/entries' shows it."
        assert advice == by_tool + show
        # Another reason weighs more
        checks._uki(builder)
        both = _refusal(env)
        assert both[0] == "backend"
        assert "(uki, kernelopts)" in both[1]
        builder.remove("/boot/efi/EFI/Linux")
    else:
        assert "bluevm-host cannot change kernel parameters on this host" in message
        assert "(%s)" % reasons in message
        assert advice == by_tool
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert _updates(env) == []
    # It is said also when grubby could not follow another advice, and alone
    for text in (BASE + " intel_iommu=sm_on\n", ""):
        builder.write(CMDLINE, text)
        assert _refusal(env)[:2] == (found, message)
        assert checks._one(env, "iommu-params").advice == by_tool
    # AMD needs no argument
    builder.remove(CMDLINE)
    builder.cpu("AuthenticAMD")
    builder.acpi_table("IVRS")
    assert "Remove iommu=off with the tool of the distribution" in _refusal(env)[2]
    assert "Set iommu=pt and remove iommu=off with" in _refusal(env, "--iommu-pt")[2]
    # Nothing to do is also said on such a host
    builder.iommu_group(0, [])
    assert _plan(env)["notes"][0] == ACTIVE["amd"][0]
    assert "Set iommu=pt with the tool of the distribution" in _refusal(env, "--iommu-pt")[2]


##############
# The change #
##############

DELETE = 'delete "%s" from the line that starts with "linux"'
ADD_BACK = 'add "%s" back to the line that starts with "linux"'
# (the CPU, the last arguments of every place, the options of the command),
# what the plan says, the arguments that grubby removes and adds, those that
# its inverse removes and adds, and how to do that by hand in the boot menu
CHANGES = {
    "add": (
        ("GenuineIntel", "", ()),
        "add intel_iommu=on",
        ("", ON),
        (ON, ""),
        DELETE % ON,
    ),
    "replace-off": (
        ("GenuineIntel", OFF, ()),
        "replace intel_iommu=off with intel_iommu=on",
        ("", ON),
        (ON, OFF),
        (DELETE + ' and add "%s" back to it') % (ON, OFF),
    ),
    "replace-igfx-off": (
        ("GenuineIntel", IGFX_OFF, ()),
        "replace intel_iommu=igfx_off with intel_iommu=on,igfx_off",
        ("", ON_IGFX_OFF),
        (ON_IGFX_OFF, IGFX_OFF),
        (DELETE + ' and add "%s" back to it') % (ON_IGFX_OFF, IGFX_OFF),
    ),
    "remove": (
        ("AuthenticAMD", "iommu=off", ()),
        "remove iommu=off",
        ("iommu=off", ""),
        ("", "iommu=off"),
        ADD_BACK % "iommu=off",
    ),
    "remove-both": (
        ("AuthenticAMD", "amd_iommu=off iommu=off", ()),
        "remove amd_iommu=off, remove iommu=off",
        ("amd_iommu=off iommu=off", ""),
        ("", "amd_iommu=off iommu=off"),
        ADD_BACK % "amd_iommu=off iommu=off",
    ),
    "remove-and-add": (
        ("GenuineIntel", "iommu=off", ()),
        "add intel_iommu=on, remove iommu=off",
        ("iommu=off", ON),
        (ON, "iommu=off"),
        (DELETE + ' and add "%s" back to it') % (ON, "iommu=off"),
    ),
    "passthrough": (
        ("GenuineIntel", "", ("--iommu-pt",)),
        "add intel_iommu=on, add iommu=pt",
        ("", ON + " " + PT),
        (ON + " " + PT, ""),
        DELETE % (ON + " " + PT),
    ),
    "everything": (
        ("GenuineIntel", "iommu=off " + OFF, ("--iommu-pt",)),
        "replace intel_iommu=off with intel_iommu=on, replace iommu=off with iommu=pt",
        ("iommu=off", ON + " " + PT),
        (ON + " " + PT, "iommu=off " + OFF),
        (DELETE + ' and add "%s" back to it') % (ON + " " + PT, "iommu=off " + OFF),
    ),
}
RECOVERY = (
    "If the computer does not start after the restart:",
    "1. After a start that did not reach the desktop, the next start shows the boot menu by itself "
    "for a few seconds. If it does not, press F4 (or F8) repeatedly right after the firmware "
    "logo, or Esc once. If you see 'grub>', type 'normal' and press Enter.",
    '2. Choose "%(title)s"; it still uses the previous kernel parameters. Or select the normal '
    "entry, press e, %(edit)s, and press Ctrl+X. If the rescue entry does not start either, press "
    "e on it and %(again)s there.",
    '3. After logging in, run "sudo bluevm-host rollback %(txid)s".',
    "4. If bluevm-host or /var/lib/bluevm is gone, run instead: %(command)s",
)
NO_RESCUE = (
    "2. No boot entry keeps the old parameters. Select the normal entry, press e, %(edit)s, and "
    "press Ctrl+X."
)


def _options(target, remove, add):
    """The options of a grubby call, as it gets them"""
    options = ["--update-kernel=" + target]
    options += ["--remove-args=" + remove] if remove else []
    return options + (["--args=" + add] if add else [])


def _shown(options):
    """The same as a command for the user"""
    parts = [option.split("=", 1) for option in options[1:]]
    return " ".join(["sudo grubby", options[0], *('%s="%s"' % tuple(part) for part in parts)])


def _expected(before, remove, add):
    """What _args() gives after the change, from what it gave before"""
    after = {
        place: sorted(checks._grubby(args, remove.split(), add.split()))
        for place, args in before.items()
        if args is not None
    }
    # grubby makes the missing file from the last entry
    after.setdefault(CMDLINE, after[RESCUE])
    return dict(after, **{RESCUE: before[RESCUE]})


@pytest.mark.parametrize("rescue", [True, False])
@pytest.mark.parametrize("name", sorted(CHANGES))
def test_bluevm_bootargs_change(hosts, name, rescue):
    (vendor, args, options), summary, (remove, add), inverse, edit = CHANGES[name]
    # With a file in /etc/kernel on every other host
    env, builder = hosts(args, vendor=vendor, cmdline=None if rescue else args)
    if not rescue:
        builder.remove(_entry_path(RESCUE))
    start = _files(env)
    before = _args(env)
    before.setdefault(RESCUE, before[KERNELS[0]])
    plan = _plan(env, *options)
    [change] = plan["changes"]
    assert change["summary"] == "Change the kernel parameters: " + summary
    title = "Fedora Linux (%s) 45 (Workstation Edition)"
    details = [title % kver for kver in reversed(KERNELS)]
    assert change["details"] == details + (["Not changed: " + RESCUE_TITLE] if rescue else [])
    assert plan["notes"][0] == "The change takes effect after a restart."
    default = fakes.FakeGrubby(env).default_index(fakes.FakeGrubby(env).entries())

    obj = _json(env, *SETUP, *options)
    txid = obj["result"]["txid"]
    after = _expected(before, remove, add)
    found = dict(_args(env))
    found.setdefault(RESCUE, before[RESCUE])
    assert found == after
    calls = [_options("ALL", remove, add)]
    if rescue:
        calls.append(_options(RESCUE_KERNEL, *inverse))
    assert _updates(env) == calls
    assert fakes.FakeGrubby(env).default_index(fakes.FakeGrubby(env).entries()) == default

    # The text for a computer that does not start any more
    names = {
        "title": RESCUE_TITLE,
        "edit": edit,
        "again": "make the same change" if inverse[1] else "delete the same text",
        "txid": txid,
        "command": _shown(_options("ALL", *inverse)),
    }
    lines = [line % names for line in RECOVERY]
    if not rescue:
        lines[2] = NO_RESCUE % names
    messages = obj["result"]["messages"]
    assert messages[messages.index(lines[0]) :][: len(lines)] == lines
    record = _record(env, txid)
    assert record["reboot_required"]
    [step] = record["steps"]
    assert step["recovery"] == {
        "text": " ".join(lines),
        "inverse": ["grubby", *_options("ALL", *inverse)],
    }
    history = _run(env, "history", txid)
    assert " ".join(lines) in " ".join(history.split())
    for word, setting in (("Added", add), ("Removed", remove)):
        assert ("%s: %s" % (word, setting) in history) == bool(setting)
    if name.startswith("replace"):
        assert "Replaced: " + inverse[1] in history

    # Nothing is left to do, now and after a restart
    for each in (env, _as_user(env)):
        for wanted in ((), options):
            plan = _plan(each, *wanted)
            assert plan["changes"] == []
            assert plan["notes"][0].startswith("Restart to apply the kernel parameters: ")
    assert _run(env, *SETUP, *options).startswith("Nothing to do.\nRestart to apply ")
    assert fakes.txid_dirs(env.root) == [txid]
    _restart(env, builder)
    assert _plan(env, *options)["notes"][0] in ACTIVE["intel"] + ACTIVE["amd"]

    # The command of the record alone brings the arguments back, too
    copy_env = fakes.recover(fakes.freeze(env))
    _grubby(copy_env, *step["recovery"]["inverse"][1:])
    back = _args(copy_env)
    assert {key: back[key] for key in (*KERNELS, GRUB_DEFAULTS)} == {
        key: before[key] for key in (*KERNELS, GRUB_DEFAULTS)
    }
    out = _run(env, "rollback", txid, "--yes")
    assert "Restart required." in out
    found = _args(env)
    found.setdefault(RESCUE, before[RESCUE])
    assert found == before
    assert _record(env, txid)["reboot_required"]
    calls.append(_options("ALL", *inverse))
    assert _updates(env) == calls
    # The arguments were the last ones, so every byte is as before
    assert _files(env) == start


################
# The rollback #
################

REMOVE_SEEDED = (
    "remove",
    CMDLINE,
    {},
    "Remove /etc/kernel/cmdline (created by grubby during the change)",
)
KEEP_SEEDED = (
    "ensure",
    CMDLINE,
    {"undo": "keep"},
    "Keep /etc/kernel/cmdline (changed since grubby created it)",
)
KEPT = "/etc/kernel/cmdline stays, because it was changed since grubby created it."
BEFORE_NEW_KERNEL = (
    "Restart before you install a new kernel: without /etc/kernel/cmdline it takes its parameters "
    "from the running system, which still has %s."
)
# The three replacements of the design, each with a seeded /etc/kernel/cmdline
SEEDED = {"add": ("", ON), "replace-off": (OFF, ON), "replace-igfx-off": (IGFX_OFF, ON_IGFX_OFF)}


def _undo_plan(env, txid, wanted=hostcli.EXIT_OK):
    """The "plan" of the rollback preview, which changes nothing"""
    argv = ["rollback", txid, "--dry-run", "--json"]
    code, out, err = fakes.assert_read_only(env, argv)
    assert code == wanted, "exit %s\n%s%s" % (code, out, err)
    return json.loads(out)["plan"]


def _undo_lines(env, txid):
    """(action, target, params, summary) of every line of the rollback preview"""
    changes = _undo_plan(env, txid)["changes"]
    return [(line["action"], line["target"], line["params"], line["summary"]) for line in changes]


def _drifted(env, txid):
    """The messages of a rollback that is refused because of drift; nothing changes"""
    files = _files(env)
    refusals = _undo_plan(env, txid, wanted=hostcli.EXIT_REFUSED)["refusals"]
    assert {refusal["code"] for refusal in refusals} == {"drift"}
    calls = _updates(env)
    _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_REFUSED)
    assert (_files(env), _updates(env)) == (files, calls)
    return [refusal["message"] for refusal in refusals]


def _edit(env, path, old, new):
    """Replace ``old`` in a host file, where it has to be"""
    text = _read(env, path)
    assert old in text
    fakes.SysfsBuilder(env.root).write(path, text.replace(old, new))


def _transactions(env):
    """The lines of check "setup-transactions" """
    results = json.loads(fakes.run_cli(env, ["check", "--setup-only", "--json"])[1])["results"]
    return [result["title"] for result in results if result["id"] == "setup-transactions"]


@pytest.mark.parametrize("name", sorted(SEEDED))
def test_bluevm_bootargs_seeded_file(hosts, name):
    args, added = SEEDED[name]
    env, _builder = hosts(args)
    start = _files(env)
    before = _args(env)
    txid = _setup(env)
    copy_env = fakes.recover(fakes.freeze(env))
    update = "Change the kernel parameters: "
    update += "replace %s with %s" % (added, args) if args else "remove " + added
    line = ("update", "kernel-args", {"add": args.split(), "remove": [added]}, update)
    plan = _undo_plan(env, txid)
    assert _undo_lines(env, txid) == [line, REMOVE_SEEDED]
    assert plan["reboot_required"]
    text = _run(env, "rollback", txid, "--dry-run")
    assert REMOVE_SEEDED[3] in text
    assert "Already undone" not in text
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start
    assert "Nothing to do" in _run(env, "rollback", txid, "--yes")

    # An edit of a key that the change does not touch
    env = copy_env
    _edit(env, CMDLINE, added, "loglevel=3 " + added)
    assert _undo_lines(env, txid) == [line, KEEP_SEEDED]
    kept = _undo_plan(env, txid)
    assert kept["digest"] != plan["digest"]
    assert BEFORE_NEW_KERNEL % added not in kept["notes"]
    out = _run(env, "rollback", txid, "--yes")
    assert KEPT in out
    after = _args(env)
    assert after.pop(CMDLINE) == sorted(before[RESCUE] + ["loglevel=3"])
    assert after == {place: before[place] for place in after}
    assert KEEP_SEEDED[3] not in _run(env, "history", txid)


def test_bluevm_bootargs_seeded_value_edited(hosts):
    env, _builder = hosts(OFF)
    start = _files(env)
    txid = _setup(env)
    other = fakes.recover(fakes.freeze(env))
    # Back to the value that the seed had: already undone by somebody else
    _edit(env, CMDLINE, ON, OFF)
    assert _undo_lines(env, txid)[1] == REMOVE_SEEDED
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start
    # Another value is somebody's wish
    _edit(other, CMDLINE, ON, "intel_iommu=on,sm_on")
    assert _drifted(other, txid) == [
        "The kernel parameters of /etc/kernel/cmdline were changed after bluevm-host changed "
        "them. Now: intel_iommu=on,sm_on. Before the change: intel_iommu=off."
    ]


@pytest.mark.parametrize("cmdline", [None, "", "loglevel=3"])
def test_bluevm_bootargs_new_kernels(hosts, cmdline):
    # A kernel installation takes the parameter along, and it adds
    # $tuned_params to the older entries
    env, builder = hosts(cmdline=cmdline)
    before = _args(env)
    txid = _setup(env)
    builder.simulate_kernel_update(NEW_KERNELS[0])
    assert ON in _args(env)[NEW_KERNELS[0]]
    assert "$tuned_params" in _args(env)[KERNELS[0]]
    assert _undo_plan(env, txid)["refusals"] == []
    copy_env = fakes.recover(fakes.freeze(env))
    _run(env, "rollback", txid, "--yes")
    assert _record(env, txid)["state"] == "rolled-back"
    after = _args(env)
    assert ON not in after[NEW_KERNELS[0]]
    assert after[RESCUE] == before[RESCUE]
    assert after.get(CMDLINE) == before.get(CMDLINE)
    for kver in KERNELS:
        assert after[kver] == sorted(before[kver] + ["$tuned_params"])

    # Another one, and dnf removes the two oldest ones
    env = copy_env
    builder = fakes.SysfsBuilder(env.root, env)
    builder.simulate_kernel_update(NEW_KERNELS[1])
    for kver in KERNELS[:2]:
        builder.remove(_entry_path(kver))
    gone = [
        (
            "ensure",
            _entry_id(kver),
            {"undo": "gone"},
            "The boot entry %s is gone" % _entry_id(kver),
        )
        for kver in reversed(KERNELS[:2])
    ]
    seeded = [REMOVE_SEEDED] if cmdline is None else []
    assert _undo_lines(env, txid)[1:] == gone + seeded
    _run(env, "rollback", txid, "--yes")
    assert not [place for place, args in _args(env).items() if ON in (args or ())]


def test_bluevm_bootargs_later_entry(hosts):
    # Undone by hand, but a kernel that came later has the parameter
    env, builder = hosts()
    txid = _setup(env)
    _restart(env, builder)
    _grubby(env, "--update-kernel=ALL", "--remove-args=" + ON)
    builder.remove(CMDLINE)
    done = "Already undone: the kernel parameters of the boot entries"
    file_done = ("ensure", CMDLINE, {"undo": "done"}, "Already undone: /etc/kernel/cmdline")
    assert _undo_lines(env, txid) == [
        ("ensure", "kernel-args", {"undo": "done"}, done),
        file_done,
    ]
    builder.simulate_kernel_update(NEW_KERNELS[0])
    assert ON in _args(env)[NEW_KERNELS[0]]
    [line, *others] = _undo_lines(env, txid)
    assert (line[0], line[2]) == ("update", {"add": [], "remove": [ON]})
    assert others == [file_done]
    calls = len(_updates(env))
    _run(env, "rollback", txid, "--yes")
    assert len(_updates(env)) == calls + 1
    assert not [place for place, args in _args(env).items() if ON in (args or ())]
    # The inverse call makes the file once more, and it is not left behind
    assert _read(env, CMDLINE) is None


def test_bluevm_bootargs_later_entry_not_written(hosts):
    # The undo also has to take the argument from the entry of a kernel that
    # was installed after the change
    env, builder = hosts()
    txid = _setup(env)
    builder.simulate_kernel_update(NEW_KERNELS[0])
    copy_env = fakes.recover(fakes.freeze(env))
    _run(copy_env, "rollback", txid, "--yes")
    fakes.FakeGrubby(env).script(unwritable=[_entry_path(NEW_KERNELS[0])])
    out = _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    text = "%s does not have its earlier kernel parameters."
    for name in (*KERNELS, *NEW_KERNELS[:1]):
        assert (text % _entry_id(name) in out) == (name == NEW_KERNELS[0])
    assert ON in _args(env)[NEW_KERNELS[0]]
    assert _finish(env, out, _args(copy_env))[:2] == [
        'sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on"',
        "sudo rm -f /etc/kernel/cmdline",
    ]


def test_bluevm_bootargs_seeded_again(hosts):
    # The inverse call makes the missing file from the last entry of now
    env, builder = hosts()
    txid = _setup(env)
    builder.remove(CMDLINE)
    _edit(env, _entry_path(RESCUE), " ro ", " ro a=1 ")
    out = _run(env, "rollback", txid, "--yes")
    assert KEPT not in out
    assert _read(env, CMDLINE) is None


def test_bluevm_bootargs_seeded_file_comes_back(hosts):
    # Whoever brings it back: the undo is not complete with it
    env, builder = hosts()
    txid = _setup(env)
    _run(env, "rollback", txid, "--yes")
    step = _only(txn.load_steps(_record(env, txid)))
    assert step.verify_undone(env) == []
    builder.write(CMDLINE, BASE + "\n")
    assert step.verify_undone(env) == [
        "/etc/kernel/cmdline, which grubby created during the change, is still there."
    ]
    # With an argument of somebody else it may stay
    builder.write(CMDLINE, BASE + " loglevel=3\n")
    assert step.verify_undone(env) == []


def test_bluevm_bootargs_undone_by_hand(hosts):
    # Then no grubby call is needed, only the end of the undo
    env, _builder = hosts(OFF)
    start = _files(env)
    txid = _setup(env)
    _by_hand(env, [_record(env, txid)["steps"][0]["recovery"]["text"].rsplit("instead: ", 1)[1]])
    assert _undo_lines(env, txid) == [
        (
            "ensure",
            "kernel-args",
            {"undo": "done"},
            "Already undone: the kernel parameters of the boot entries",
        ),
        REMOVE_SEEDED,
    ]
    calls = _updates(env)
    _run(env, "rollback", txid, "--yes")
    assert _updates(env) == calls
    assert _files(env) == start


def test_bluevm_bootargs_restart(hosts, monkeypatch):
    monkeypatch.setattr(fakes, "REBOOT_RULES", [])
    env, builder = hosts()
    txid = _setup(env)
    pending = "Restart to apply setup-iommu"
    for each in (env, _as_user(env)):
        assert pending in _transactions(each)
    # Before the restart the running system does not have the parameter
    assert not [note for note in _undo_plan(env, txid)["notes"] if "new kernel" in note]
    builder.simulate_reboot(env.clock())
    _restart(env, builder)
    for each in (env, _as_user(env)):
        assert pending not in _transactions(each)
    assert BEFORE_NEW_KERNEL % ON in _undo_plan(env, txid)["notes"]
    copy_env = fakes.recover(fakes.freeze(env))
    assert "Restart required." in _run(env, "rollback", txid, "--yes")
    assert _record(env, txid)["reboot_required"]
    pending = "Restart to apply the rollback of %s (setup-iommu)" % txid
    for each in (env, _as_user(env)):
        assert pending in _transactions(each)
    # The note is right: this kernel would start with the parameter
    builder.simulate_kernel_update(NEW_KERNELS[0])
    assert ON in _args(env)[NEW_KERNELS[0]]
    builder.simulate_reboot(env.clock())
    assert pending not in _transactions(env)
    # Without a file that goes, there is no such note
    env = copy_env
    _edit(env, CMDLINE, ON, "a=1 " + ON)
    assert not [note for note in _undo_plan(env, txid)["notes"] if "new kernel" in note]
    env, builder = hosts(cmdline="")
    txid = _setup(env)
    _restart(env, builder)
    assert not [note for note in _undo_plan(env, txid)["notes"] if "new kernel" in note]


def _changed_since(place, now, before):
    return (
        "The kernel parameters of %s were changed after bluevm-host changed them. Now: %s. "
        "Before the change: %s." % (place, now, before)
    )


def _new_entry(env, options, name=NEW_KERNELS[0]):
    """Somebody writes a boot entry by hand; ``options``: its lines for the arguments"""
    text = "title %s\nlinux /vmlinuz-%s\ninitrd /initramfs-%s.img\n%s\n"
    fakes.SysfsBuilder(env.root).write(_entry_path(name), text % (name, name, name, options))


# What somebody else did after the change: (the arguments before it, the
# edit), and what the refusal of the rollback says
DRIFT = {
    "entry-value": (
        OFF,
        lambda env: _edit(env, _entry_path(KERNELS[0]), ON, "intel_iommu=sm_on"),
        lambda env: [_changed_since(_entry_id(KERNELS[0]), "intel_iommu=sm_on", OFF)],
    ),
    "entry-twice": (
        "",
        lambda env: _edit(env, _entry_path(KERNELS[1]), ON, ON + " " + ON),
        lambda env: [_changed_since(_entry_id(KERNELS[1]), ON + " " + ON, "none")],
    ),
    "entry-both": (
        OFF,
        lambda env: _edit(env, _entry_path(KERNELS[1]), ON, OFF + " " + ON),
        lambda env: [_changed_since(_entry_id(KERNELS[1]), OFF + " " + ON, OFF)],
    ),
    "entry-missing": (
        OFF,
        lambda env: _edit(env, _entry_path(KERNELS[1]), " " + ON, ""),
        lambda env: [_changed_since(_entry_id(KERNELS[1]), "none", OFF)],
    ),
    "rescue-value": (
        "",
        lambda env: _edit(env, _entry_path(RESCUE), " ro ", " ro %s " % IGFX_OFF),
        lambda env: [_changed_since(_entry_id(RESCUE), IGFX_OFF, "none")],
    ),
    "defaults-value": (
        "",
        lambda env: _edit(env, GRUB_DEFAULTS, ON, ON_IGFX_OFF),
        lambda env: [_changed_since("GRUB_CMDLINE_LINUX", ON_IGFX_OFF, "none")],
    ),
    "defaults-empty": (
        OFF,
        lambda env: _edit(env, GRUB_DEFAULTS, '"rhgb quiet %s"' % ON, '""'),
        lambda env: [_changed_since("GRUB_CMDLINE_LINUX", "none", OFF)],
    ),
    # Not what the change was about, but the inverse call would damage it
    "defaults-form": (
        "",
        lambda env: _edit(env, GRUB_DEFAULTS, '"rhgb quiet', "\"rhgb quiet '$a'"),
        lambda env: [NOT_PLAIN + " " + PLAIN_LINE],
    ),
    "file-lines": (
        "",
        lambda env: _edit(env, CMDLINE, ON, ON + "\nquiet"),
        lambda env: [" ".join(MORE_LINES[1:])],
    ),
    "entry-without-root": (
        "",
        lambda env: _edit(env, _entry_path(KERNELS[0]), "root=", "xroot="),
        lambda env: [
            _changed_since(
                _entry_id(KERNELS[0]),
                " ".join((BASE + " " + ON).split()).replace("root=UUID", "xroot=UUID"),
                BASE,
            )
        ],
    ),
    "entry-args": (
        "",
        lambda env: _edit(env, _entry_path(KERNELS[0]), " " + ON, " a=b&c " + ON),
        lambda env: [
            _damaged_by_shell({_entry_id(KERNELS[0]): "a=b&c"}) + " " + _take_out(ENTRIES)
        ],
    ),
    "file-args": (
        "",
        lambda env: _edit(env, CMDLINE, ON, "a=\\$b " + ON),
        lambda env: [_damaged_by_shell({CMDLINE: "a=\\$b"}) + " " + _take_out(CMDLINE)],
    ),
    "entry-link": (
        "",
        lambda env: _make_link(env, _entry_path(KERNELS[0])),
        lambda env: [" ".join(_link_problem(_entry_path(KERNELS[0])))],
    ),
    # The same for an entry that the change never saw
    "new-entry-tab": (
        "",
        lambda env: _new_entry(env, "options\t" + BASE),
        lambda env: [MISREAD % _entry_id(NEW_KERNELS[0]) + " " + ONE_LINE],
    ),
    "new-entry-lines": (
        OFF,
        lambda env: _new_entry(env, "options %s\noptions %s %s" % (BASE, BASE, ON)),
        lambda env: [MISREAD % _entry_id(NEW_KERNELS[0]) + " " + ONE_LINE],
    ),
    "new-entry-args": (
        OFF,
        lambda env: _new_entry(env, "options %s a=\\$b" % BASE),
        lambda env: [
            _damaged_by_shell({_entry_id(NEW_KERNELS[0]): "a=\\$b"}) + " " + _take_out(ENTRIES)
        ],
    ),
}


@pytest.mark.parametrize("name", sorted(DRIFT))
def test_bluevm_bootargs_drift(hosts, name):
    args, edit, wanted = DRIFT[name]
    env, _builder = hosts(args)
    txid = _setup(env)
    edit(env)
    assert _drifted(env, txid) == wanted(env)


@pytest.mark.parametrize("args", ["", OFF])
def test_bluevm_bootargs_damaged_new_entry(hosts, args):
    # The inverse call changes every entry, also one that came later and has
    # nothing of the change
    env, _builder = hosts(args)
    start = _args(env)
    txid = _setup(env)
    _new_entry(env, "options\t" + BASE)
    [message] = _drifted(env, txid)
    # Whoever repairs the host by hand reads it before the command
    text = _run(env, "rollback", txid, "--abandon", "--dry-run")
    assert text.index(message) < text.index("sudo grubby --update-kernel=ALL")
    # This is what the command would do to it
    copy_env = fakes.recover(fakes.freeze(env))
    _grubby(copy_env, *_record(env, txid)["steps"][0]["recovery"]["inverse"][1:])
    assert "root=" not in _read(copy_env, _entry_path(NEW_KERNELS[0]))
    # After a repair the rollback works
    _new_entry(env, "options " + BASE)
    _run(env, "rollback", txid, "--yes")
    after = _args(env)
    assert after.pop(NEW_KERNELS[0]) == sorted((BASE + " " + args).split())
    assert after == start


def test_bluevm_bootargs_damaged_new_entry_stays(hosts):
    # When nothing is left to undo, no grubby call is in its way
    env, _builder = hosts()
    txid = _setup(env)
    _grubby(env, *_record(env, txid)["steps"][0]["recovery"]["inverse"][1:])
    _new_entry(env, "options\t" + BASE)
    before = _read(env, _entry_path(NEW_KERNELS[0]))
    calls = _updates(env)
    _run(env, "rollback", txid, "--yes")
    assert (_updates(env), _read(env, _entry_path(NEW_KERNELS[0]))) == (calls, before)


def test_bluevm_bootargs_drift_of_emptied_defaults(hosts):
    # grubby gives nothing back to an empty value, so the undo cannot end well
    env, _builder = hosts("iommu=off", vendor="AuthenticAMD")
    txid = _setup(env)
    _edit(env, GRUB_DEFAULTS, '"rhgb quiet"', '""')
    assert _drifted(env, txid) == [_changed_since("GRUB_CMDLINE_LINUX", "none", "iommu=off")]


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize(
    ("args", "vendor"),
    [("", "GenuineIntel"), (OFF, "GenuineIntel"), ("iommu=off", "AuthenticAMD")],
)
def test_bluevm_bootargs_drift_of_broken_defaults(hosts, args, vendor, by_hand):
    # Nobody knows what grubby would find in the file, also when it is the
    # only one that the command of the user did not change
    env, _builder = hosts(args, vendor=vendor)
    start = _args(env)
    txid = _setup(env)
    _break_defaults(env)
    if by_hand:
        broken = _read(env, GRUB_DEFAULTS)
        _grubby(env, *_record(env, txid)["steps"][0]["recovery"]["inverse"][1:])
        assert _read(env, GRUB_DEFAULTS) == broken
    assert _drifted(env, txid) == [" ".join(BROKEN_DEFAULTS)]
    text = _run(env, "rollback", txid, "--abandon", "--dry-run")
    assert "GRUB_CMDLINE_LINUX: not known\n" in text
    _repair_defaults(env)
    _run(env, "rollback", txid, "--yes")
    assert _args(env) == start


def test_bluevm_bootargs_broken_empty_defaults(hosts):
    # The change did nothing to the file. So it is only in the way of a
    # call of grubby.
    env, _builder = hosts(grub='""')
    start = _files(env)
    txid = _setup(env)
    _break_defaults(env)
    assert _drifted(env, txid) == [" ".join(BROKEN_DEFAULTS)]
    _grubby(env, "--update-kernel=ALL", "--remove-args=" + ON)
    _run(env, "rollback", txid, "--yes")
    _repair_defaults(env)
    assert _files(env) == start


def test_bluevm_bootargs_drift_of_an_old_file(hosts):
    # A file that existed before the change and is gone, or has lost its
    # arguments, as after a write to a full disk
    env, builder = hosts(OFF, cmdline=OFF + " a=1")
    txid = _setup(env)
    line = BASE + " %s a=1" % OFF
    for text, now in ((None, "none"), ("", "none"), (ON + "\n", ON)):
        if text is None:
            builder.remove(CMDLINE)
        else:
            builder.write(CMDLINE, text)
        assert _drifted(env, txid) == [_changed_since(CMDLINE, now, line)]
    # When it has its line back, all is well
    builder.write(CMDLINE, line + "\n")
    _run(env, "rollback", txid, "--yes")
    assert _read(env, CMDLINE) == BASE + " a=1 %s\n" % OFF


@pytest.mark.parametrize("gone", [False, True])
def test_bluevm_bootargs_no_drift(hosts, gone):
    # Files that somebody emptied or removed, where the undo has nothing to
    # give back
    env, builder = hosts()
    before = _args(env)
    txid = _setup(env)
    if gone:
        builder.remove(GRUB_DEFAULTS)
    else:
        _edit(env, GRUB_DEFAULTS, '"rhgb quiet %s"' % ON, "")
    builder.write(CMDLINE, "")
    assert _undo_lines(env, txid)[1] == REMOVE_SEEDED
    _run(env, "rollback", txid, "--yes")
    after = _args(env)
    assert after.pop(GRUB_DEFAULTS) == (None if gone else [])
    assert before.pop(GRUB_DEFAULTS) == ["quiet", "rhgb"]
    assert after == before


def test_bluevm_bootargs_undo_unreadable(hosts):
    env, _builder = hosts()
    start = _files(env)
    txid = _setup(env)
    grubby = fakes.FakeGrubby(env)
    grubby.script(fail=["info"])
    [message] = _drifted(env, txid)
    assert "fake grubby: --info=ALL failed" in message
    grubby.script(fail=[])
    mount = _unmount_boot(env)
    assert _drifted(env, txid) == ["grubby lists no boot entry, so /boot is empty or not mounted."]
    mount()
    # Without the answer about the default entry the undo is not in doubt
    grubby.script(fail=["default-index"])
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start


def test_bluevm_bootargs_state(hosts):
    # What a user sees who has to repair the host by hand
    env, _builder = hosts(OFF, cmdline=OFF)
    txid = _setup(env)
    _edit(env, _entry_path(KERNELS[0]), " " + ON, "")
    text = _run(env, "rollback", txid, "--abandon", "--dry-run")
    assert "Before the change: %s\n" % OFF in text
    assert "After the change: %s\n" % ON in text
    for place, setting in (
        (_entry_id(KERNELS[0]), "none"),
        (_entry_id(KERNELS[1]), ON),
        (_entry_id(RESCUE), OFF),
        (CMDLINE, ON),
        ("GRUB_CMDLINE_LINUX", ON),
    ):
        assert "%s: %s\n" % (place, setting) in text


############
# Failures #
############


def _script_updates(monkeypatch, *modes):
    """
    The coming update calls of grubby get these script() modes, one dict
    each, on the hosts that are made from now on. "after" is a function that
    gets the env when the call has done its work.
    """
    modes = list(modes)

    class Scripted(fakes.FakeGrubby):
        def _update(self, argv, target, remove, add):
            mode = dict(self.DEFAULT, **(modes.pop(0) if modes else {}))
            after = mode.pop("after", None)
            self.script(**mode)
            result = super()._update(argv, target, remove, add)
            if after is not None:
                after(self.env)
            return result

    monkeypatch.setitem(fakes.SIMULATORS, "grubby", Scripted)


def _no_space(env):
    """grubby writes this file in place, so a full disk leaves it empty"""
    fakes.SysfsBuilder(env.root).write(CMDLINE, "")


def _process(env, comm="dracut"):
    """An administrator starts a program that writes boot files"""
    fakes.SysfsBuilder(env.root).write("/proc/77/comm", comm + "\n")


WRONG = "%s does not have the expected kernel parameters."
CANNOT_RENAME = "grubby reported: sed: cannot rename "
NO_SPACE = "No space left on device"
# What goes wrong at the update calls of grubby, and what the user reads
FAILURES = {
    "refused": ([{"update_failures": [0]}], ["fake grubby: failed before any change"]),
    "full": (
        [{"update_failures": [1]}],
        [WRONG % _entry_id(KERNELS[1]), WRONG % _entry_id(KERNELS[0]), NO_SPACE],
    ),
    "defaults": (
        [{"unwritable": [GRUB_DEFAULTS]}],
        [WRONG % "GRUB_CMDLINE_LINUX", CANNOT_RENAME + "/etc/default/"],
    ),
    "entry": (
        [{"unwritable": [_entry_path(KERNELS[1])]}],
        [WRONG % _entry_id(KERNELS[1]), CANNOT_RENAME + ENTRIES],
    ),
    "every-entry": (
        [{"unwritable": [ENTRIES + "/*"]}],
        [WRONG % _entry_id(kver) for kver in reversed(KERNELS)] + ["; sed: cannot rename "],
    ),
    "file": (
        [{"unwritable": [CMDLINE]}],
        [WRONG % CMDLINE, "grubby reported: /usr/bin/grubby: line 546: /etc/kernel/cmdline"],
    ),
    "rescue": (
        [{}, {"unwritable": [_entry_path(RESCUE)]}],
        [WRONG % _entry_id(RESCUE), CANNOT_RENAME + ENTRIES],
    ),
    "rescue-refused": (
        [{}, {"update_failures": [0]}],
        ["grubby --update-kernel=" + RESCUE_KERNEL, "fake grubby: failed before any change"],
    ),
    # Fedora's grubby has no such effect; bluevm-host looks all the same
    "default": (
        [{"update_default": KERNELS[0]}],
        ["The default boot entry is not the one from before the change."],
    ),
    "entry-gone": (
        [{"after": lambda env: fakes.SysfsBuilder(env.root).remove(_entry_path(KERNELS[0]))}],
        [WRONG % _entry_id(KERNELS[0])],
    ),
}


@pytest.mark.parametrize("args", ["", OFF])
@pytest.mark.parametrize("name", sorted(FAILURES))
def test_bluevm_bootargs_failure(hosts, monkeypatch, name, args):
    modes, wanted = FAILURES[name]
    _script_updates(monkeypatch, *modes)
    env, _builder = hosts(args, cmdline=args)
    start = _files(env)
    before = _args(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: " in out
    assert "The previous state was restored." in out
    for text in wanted:
        assert text in out, text
    [txid] = fakes.txid_dirs(env.root)
    assert _record(env, txid)["state"] == "failed-restored"
    after = _args(env)
    if name == "entry-gone":
        # Nobody can bring it back
        del before[KERNELS[0]]
    else:
        assert _files(env) == start
    assert after == before
    # What is said about the undo is not about the change
    assert out.count("grubby reported: ") <= 1
    # Nothing is in the way of the next one
    _setup(env)


@pytest.mark.parametrize("args", ["", OFF])
@pytest.mark.parametrize(
    ("name", "path", "place"),
    [
        (KERNELS[0], _entry_path(KERNELS[0]), _entry_id(KERNELS[0])),
        (CMDLINE, CMDLINE, CMDLINE),
        (GRUB_DEFAULTS, GRUB_DEFAULTS, "GRUB_CMDLINE_LINUX"),
    ],
)
def test_bluevm_bootargs_other_argument_lost(hosts, monkeypatch, name, path, place, args):
    # An argument that the change is not about is gone too, and no inverse
    # call can know it. So the host is not as it was, and the user reads what
    # is missing.
    _script_updates(monkeypatch, {"after": lambda env: _edit(env, path, " quiet", "")})
    env, _builder = hosts(args, cmdline=args)
    start = _args(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    wrong, undone = out.split("The previous state was not restored completely:\n")
    assert WRONG % place in wrong
    assert undone.startswith(
        "%s has lost kernel parameters that bluevm-host did not mean to change. Write them back: "
        "quiet\n" % place
    )
    # Its own arguments are back, so the rollback is all that is left
    left = _args(env)
    assert left.pop(name) == sorted(set(start[name]) - {"quiet"})
    assert left.items() <= start.items()
    copy_env = fakes.recover(fakes.freeze(env))
    _edit(env, path, "rhgb", "rhgb quiet")
    assert _finish(env, out, start) == []
    # Later nobody knows who took it, so the record can be closed without it
    [txid] = fakes.txid_dirs(copy_env.root)
    _run(copy_env, "rollback", txid, "--yes")
    assert _record(copy_env, txid)["state"] == "rolled-back"


def test_bluevm_bootargs_seeded_file_not_written(hosts, monkeypatch):
    # Without the file the next kernel takes the arguments of the running
    # system, which has them after the restart
    _script_updates(monkeypatch, {"unwritable": [CMDLINE]})
    env, _builder = hosts()
    start = _files(env)
    txid = _setup(env)
    assert _read(env, CMDLINE) is None
    assert _undo_lines(env, txid)[1][2:] == (
        {"undo": "done"},
        "Already undone: /etc/kernel/cmdline",
    )
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start


def _finish(env, out, start):
    """
    The user reads ``out`` after an exit 7, removes the cause and runs the
    commands of the text; the last one is the rollback. Then _args() gives
    ``start`` again. Returns the other commands.
    """
    assert "The previous state was not restored completely:" in out
    commands = out.split("Finish with these commands:\n")[1].strip().split("\n")
    [txid] = fakes.txid_dirs(env.root)
    assert commands[-1].split() == ["sudo", "bluevm-host", "rollback", txid]
    fakes.FakeGrubby(env).script(unwritable=[], update_failures=[])
    _by_hand(env, [command.strip() for command in commands])
    assert _record(env, txid)["state"] == "rolled-back"
    assert _args(env) == start
    return [command.strip() for command in commands[:-1]]


def test_bluevm_bootargs_harmless_error(hosts, tmp_path, monkeypatch):
    # grubby writes the rescue entry in neither call, and that is what it needs
    rescue = {"unwritable": [_entry_path(RESCUE)]}
    _script_updates(monkeypatch, rescue, rescue)
    env, _builder = hosts()
    before = _args(env)[RESCUE]
    env.log_path = str(tmp_path / "bluevm-host.log")
    txid = _setup(env)
    with open(env.log_path, encoding="utf-8") as f:
        assert f.read().count(" grubby: sed: cannot rename " + ENTRIES) == 2
    assert _record(env, txid)["state"] == "applied"
    assert _args(env)[RESCUE] == before


@pytest.mark.parametrize("args", ["", OFF])
@pytest.mark.parametrize(
    ("path", "place"),
    [
        (GRUB_DEFAULTS, "GRUB_CMDLINE_LINUX"),
        (_entry_path(KERNELS[2]), _entry_id(KERNELS[2])),
        (CMDLINE, CMDLINE),
    ],
)
def test_bluevm_bootargs_undo_fails(hosts, monkeypatch, path, place, args):
    # The first call changes this file, and the inverse one cannot
    modes = [{"unwritable": [_entry_path(KERNELS[0])]}, {}, {"unwritable": [path]}]
    _script_updates(monkeypatch, *modes)
    env, _builder = hosts(args, cmdline=args)
    start = _args(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    wrong, undone = out.split("The previous state was not restored completely:\n")
    assert WRONG % _entry_id(KERNELS[0]) in wrong
    assert "%s does not have its earlier kernel parameters." % place in undone
    # Those of the change are named once, and no others are gone
    assert "has lost" not in undone
    # The error of the undo, not the one of the change
    reported = undone.split("grubby reported: ")[1].split("\n")[0]
    assert os.path.dirname(path) in reported
    assert (ENTRIES in reported) == path.startswith(ENTRIES)
    [command, labels] = _finish(env, out, start)
    given_back = ' --args="%s"' % args if args else ""
    assert command == 'sudo grubby --update-kernel=ALL --remove-args="%s"%s' % (ON, given_back)
    assert labels == "sudo restorecon /etc/default/grub /etc/kernel/cmdline"


@pytest.mark.parametrize("args", ["", OFF])
@pytest.mark.parametrize(
    ("prefix", "problem"),
    [('A="b\n', BROKEN_DEFAULTS), ("export ", (NOT_PLAIN, PLAIN_LINE))],
)
def test_bluevm_bootargs_defaults_break(hosts, monkeypatch, prefix, problem, args):
    # Somebody saves such a file while the change runs. The undo does what it
    # can, and says what is left and why.
    line = "GRUB_CMDLINE_LINUX="
    modes = {
        "unwritable": [_entry_path(KERNELS[0])],
        "after": lambda env: _edit(env, GRUB_DEFAULTS, line, prefix + line),
    }
    _script_updates(monkeypatch, modes)
    env, _builder = hosts(args, cmdline=args)
    start = _args(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    wrong, undone = out.split("The previous state was not restored completely:\n")
    assert (WRONG % "GRUB_CMDLINE_LINUX" in wrong) == (problem is BROKEN_DEFAULTS)
    assert "GRUB_CMDLINE_LINUX does not have its earlier kernel parameters." in undone
    assert " ".join(problem) in undone
    left = _args(env)
    assert left.pop(GRUB_DEFAULTS) != start[GRUB_DEFAULTS]
    assert left.items() <= start.items()
    _edit(env, GRUB_DEFAULTS, prefix, "")
    [command, _labels] = _finish(env, out, start)
    assert command.startswith("sudo grubby --update-kernel=ALL ")


def test_bluevm_bootargs_empty_defaults_break(hosts, monkeypatch):
    # The same where the undo has nothing to do in that file
    modes = [{"unwritable": [_entry_path(KERNELS[0])], "after": _break_defaults}]
    _script_updates(monkeypatch, *modes)
    env, _builder = hosts(grub='""')
    start = _files(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "GRUB_CMDLINE_LINUX" not in out.split("The change failed: ")[1]
    _repair_defaults(env)
    assert _files(env) == start


def test_bluevm_bootargs_rollback_fails(hosts):
    # The same for a rollback, whose repetition also works without a command
    env, _builder = hosts(OFF)
    start = _args(env)
    txid = _setup(env)
    fakes.FakeGrubby(env).script(unwritable=[ENTRIES + "/*"])
    out = _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    copy_env = fakes.recover(fakes.freeze(env))
    assert _finish(env, out, start) == [
        'sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="intel_iommu=off"',
        "sudo rm -f /etc/kernel/cmdline",
        "sudo restorecon /etc/default/grub",
    ]
    fakes.FakeGrubby(copy_env).script(unwritable=[])
    _run(copy_env, "rollback", txid, "--yes")
    assert _args(copy_env) == start


def test_bluevm_bootargs_rollback_fails_with_an_edited_file(hosts):
    # No command removes a file that holds an argument of the user
    env, _builder = hosts(OFF)
    start = _args(env)
    txid = _setup(env)
    _edit(env, CMDLINE, ON, "loglevel=3 " + ON)
    fakes.FakeGrubby(env).script(unwritable=[ENTRIES + "/*"])
    out = _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    start[CMDLINE] = sorted(start[RESCUE] + ["loglevel=3"])
    assert _finish(env, out, start) == [
        'sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="intel_iommu=off"',
        "sudo restorecon /etc/default/grub /etc/kernel/cmdline",
    ]


def _mounted(env, options):
    line = ("/dev/sda2", "/boot", "ext4", options + ",relatime")
    fakes.SysfsBuilder(env.root).mounts([line])


READ_ONLY = (
    "boot-read-only",
    "/boot is mounted read-only, so the boot entries cannot be changed.",
    "Restart the computer, then run the command again. If /boot is still read-only then, look at "
    "its line in /etc/fstab.",
)


def test_bluevm_bootargs_undo_read_only(hosts):
    # grubby would change the two files in /etc and leave the entries alone
    env, _builder = hosts()
    start = _files(env)
    txid = _setup(env)
    _mounted(env, "ro")
    changed = _files(env)
    plan = _json(env, "rollback", txid, "--dry-run", wanted=hostcli.EXIT_REFUSED)["plan"]
    [refusal] = plan["refusals"]
    assert (refusal["code"], refusal["message"], refusal["advice"]) == READ_ONLY
    _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_REFUSED)
    assert _files(env) == changed
    assert len(_updates(env)) == 2
    copy_env = fakes.recover(fakes.freeze(env))
    _mounted(env, "rw")
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start
    # Somebody has undone it by hand, so only the record is left to close
    _mounted(copy_env, "rw")
    _grubby(copy_env, "--update-kernel=ALL", "--remove-args=" + ON)
    _mounted(copy_env, "ro")
    _run(copy_env, "rollback", txid, "--yes")
    assert _record(copy_env, txid)["state"] == "rolled-back"


@pytest.mark.parametrize("cause", ["ro", "full", "other"])
def test_bluevm_bootargs_undo_no_room(hosts, cause):
    # /boot was fine when the undo looked, and grubby only says it on stderr
    class Trouble(fakes.FaultPlan):
        def hit(self, point, path, env):
            if point == "undo:0:undo" and cause == "ro":
                _mounted(env, "ro")
            super().hit(point, path, env)

    env, _builder = hosts()
    start = _args(env)
    txid = _setup(env)
    if cause == "full":
        fakes.FakeGrubby(env).script(update_failures=[1])
    if cause == "other":
        fakes.FakeGrubby(env).script(unwritable=[ENTRIES + "/*"])
    env.faults = Trouble()
    out = _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    undone = out.split("The previous state was not restored completely:\n")[1]
    again = "run 'sudo bluevm-host rollback %s' again." % txid
    text = {
        "ro": "Restart the computer, then %s If /boot is still read-only then, look at its line in "
        "/etc/fstab." % again,
        "full": "Free some space in /boot and /etc, then " + again,
    }.get(cause)
    assert ("Read-only file system" in undone) == (cause == "ro")
    assert ("No space left on device" in undone) == (cause == "full")
    if text is None:
        assert again not in undone
    else:
        assert undone.count(text) == 1
    if cause == "ro":
        _mounted(env, "rw")
    _finish(env, out, start)


def test_bluevm_bootargs_added_twice(hosts, monkeypatch):
    # Somebody else writes the same argument once more. The inverse call
    # drops one of them, and so does the command for the user.
    def again(env):
        _edit(env, _entry_path(KERNELS[0]), ON, ON + " " + ON)

    _script_updates(monkeypatch, {"after": again})
    env, _builder = hosts()
    start = _args(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert WRONG % _entry_id(KERNELS[0]) in out
    _finish(env, out, start)


def test_bluevm_bootargs_default_not_known(hosts, monkeypatch):
    # Then nobody can say that it changed, also when grubby finds it later
    _script_updates(monkeypatch, {})
    env, _builder = hosts()
    fakes.FakeGrubby(env).script(fail=["default-index"])
    step = _record(env, _setup(env))["steps"][0]
    assert (step["status"], step["before"]["default"]) == ("applied", None)
    grubby = fakes.FakeGrubby(env)
    assert grubby(["grubby", "--default-index"], None).stdout == "0\n"


@pytest.mark.parametrize("args", ["", OFF])
def test_bluevm_bootargs_full_disk(hosts, monkeypatch, args):
    # grubby created the file, so nobody misses it
    _script_updates(monkeypatch, {"after": _no_space})
    env, _builder = hosts(args)
    start = _files(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert WRONG % CMDLINE in out
    assert _files(env) == start
    # An older file has lost everything, which the inverse call cannot
    # know, so there is a command that writes the line back
    _script_updates(monkeypatch, {"after": _no_space})
    env, _builder = hosts(args, cmdline="a=\"b c\" d='e' $f " + args)
    start = _args(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert "/etc/kernel/cmdline does not have its earlier kernel parameters." in out
    copy_env = fakes.recover(fakes.freeze(env))
    [_inverse, write, _labels] = _finish(env, out, start)
    assert write.startswith("printf '%s\\n' ")
    assert write.endswith(" | sudo tee /etc/kernel/cmdline")
    line = " ".join(("%s \"a=b c\" d='e' $f %s" % (BASE, args)).split())
    assert _read(env, CMDLINE) == line + "\n"
    # Without the command the rollback stays refused, and says why
    [txid] = fakes.txid_dirs(copy_env.root)
    [message] = _drifted(copy_env, txid)
    assert message.endswith(" Before the change: %s." % line)


def test_bluevm_bootargs_labels(hosts):
    # restorecon corrects what grubby and sed leave behind, in the change
    # and in its undo
    env, _builder = hosts(cmdline="")
    start = _files(env)
    paths = (GRUB_DEFAULTS, CMDLINE)
    for path in paths:
        fakes.FakeRestorecon.mislabel(env, path)
    txid = _setup(env)
    calls = [call[1:] for call in env.runner.calls if call[0].endswith("restorecon")]
    for path in paths:
        assert [path] in calls
        assert env.labeler.check(path)
        fakes.FakeRestorecon.mislabel(env, path)
    _run(env, "rollback", txid, "--yes")
    assert all(env.labeler.check(path) for path in paths)
    assert _files(env) == start


@pytest.mark.parametrize("path", [GRUB_DEFAULTS, CMDLINE])
def test_bluevm_bootargs_label_fails(hosts, path):
    env, _builder = hosts(cmdline="")
    start = _files(env)
    fakes.FakeRestorecon.mislabel(env, path, sticky=True)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert out.count("%s does not have the SELinux label of the policy." % path) == 2
    # The kernel parameters are those from before, and only that is left to do
    assert _files(env) == start
    assert "sudo grubby" not in out.split("Finish with these commands:")[1]


def test_bluevm_bootargs_without_restorecon(hosts):
    # With SELinux a missing restorecon stops the change before it starts,
    # and the check does not offer a command that the engine refuses
    env, builder = hosts(cmdline="")
    builder.remove("/usr/bin/restorecon")
    for each in (env, _as_user(env)):
        code, advice, changes = _agreed(each)
        assert (code, bool(changes)) == ("no-restorecon", True)
        assert "'sudo dnf install policycoreutils'" in advice
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    step = bootargs.KernelArgsStep([ON])
    with pytest.raises(hostrun.ToolMissing):
        step.snapshot(env, None)
    assert (step.before, _updates(env)) == (None, [])
    # The same for the undo, also when somebody did it by hand already
    builder.tool("restorecon")
    before = _args(env)
    txid = _setup(env)
    changed = _args(env)
    builder.remove("/usr/bin/restorecon")
    for args in (changed, before):
        refusals = _json(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_REFUSED)
        assert _only(refusals["plan"]["refusals"])["code"] == "no-restorecon"
        assert _args(env) == args
        _grubby(env, *_record(env, txid)["steps"][0]["recovery"]["inverse"][1:])
    builder.tool("restorecon")
    _run(env, "rollback", txid, "--yes")
    # Without SELinux nobody needs it
    env, builder = hosts()
    builder.remove("/usr/bin/restorecon")
    builder.selinux("disabled")
    _run(env, "rollback", _setup(env), "--yes")
    assert not [call for call in env.runner.calls if "restorecon" in call[0]]


def test_bluevm_bootargs_flush(hosts, monkeypatch):
    # Every file is on the disk before the record says that it was changed
    env, _builder = hosts()
    synced = []
    sync = hostwrite.HostWriter.sync
    states = []

    def spy(writer, hostpath):
        states.append(_record(env, fakes.txid_dirs(env.root)[0])["steps"][0]["status"])
        synced.append(hostpath)
        sync(writer, hostpath)

    monkeypatch.setattr(hostwrite.HostWriter, "sync", spy)
    txid = _setup(env)
    entries = [_entry_path(name) for name in (*reversed(KERNELS), RESCUE)]
    assert synced == [GRUB_DEFAULTS, *entries, CMDLINE]
    assert set(states) == {"applying"}
    synced.clear()
    _run(env, "rollback", txid, "--yes")
    assert synced == [GRUB_DEFAULTS, *entries]


@pytest.mark.parametrize("path", [GRUB_DEFAULTS, _entry_path(KERNELS[0]), CMDLINE])
def test_bluevm_bootargs_flush_fails(hosts, path):
    env, _builder = hosts()
    start = _files(env)
    env.faults = fakes.FaultPlan().at("fsync", path=path)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: fsync %s" % path in out
    assert _files(env) == start


def _watched(env, *argv, wanted=hostcli.EXIT_OK, late=()):
    """
    Run a command; grubby may not write boot entries while one from an
    earlier call is not at the place where GRUB looks for it, and at the end
    none is
    """
    env.faults = fakes.GrubPlan(env, late)
    _run(env, *argv, wanted=wanted)
    assert env.faults.wrong == []
    assert env.filesystems.late() == []


def test_bluevm_bootargs_boot_settled(hosts, monkeypatch):
    # grubby does not freeze /boot like dracut, and the change has two calls
    env, _builder = hosts()
    start = _files(env)
    _watched(env, *SETUP)
    assert len(_updates(env)) == 2
    _watched(env, "rollback", "--last", "--yes")
    assert _files(env) == start
    # Also when a call changed the entries and then hangs

    def hang(_env):
        raise hostrun.CommandTimeout(fakes.command_result(["grubby"], -15))

    _script_updates(monkeypatch, {}, {"after": hang}, {}, {}, {}, {"after": hang})
    env, _builder = hosts()
    _watched(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert _files(env) == start
    _watched(env, *SETUP)
    _watched(env, "rollback", "--last", "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)


@pytest.mark.parametrize("argv", [SETUP, ("rollback", "--last", "--yes")])
def test_bluevm_bootargs_boot_settled_killed(hosts, argv):
    # A run that was killed when grubby had ended
    env, _builder = hosts()
    start = _files(env)
    if argv != SETUP:
        _setup(env)
    env.faults = fakes.FaultPlan().at("runner:after", 1, "*grubby --update-kernel*", crash=True)
    fakes.run_cli(env, argv, expect_crash=True)
    env = fakes.recover(env.faults.frozen)
    late = [_entry_path(name) for name in (*KERNELS, RESCUE)]
    _watched(env, "rollback", "--last", "--yes", late=late)
    assert _files(env) == start


def test_bluevm_bootargs_old_last_entry(hosts):
    # grubby makes a missing /etc/kernel/cmdline from the last entry, and
    # that is the rescue entry, which can be from an earlier installation
    env, builder = hosts()
    root, others = BASE.split(" ", 1)
    old = "root=UUID=0ld " + others.replace(" quiet", "")
    _set_options(builder, RESCUE, old)
    settings = "%s: root=UUID=0ld; %s: %s quiet" % (_entry_id(RESCUE), _entry_id(KERNELS[-1]), root)
    for options in ((), ("--iommu-pt",)):
        assert _refusal(env, *options) == (
            "kernel-cmdline-missing",
            "/etc/kernel/cmdline does not exist, and grubby would create it from the last boot "
            "entry. The next installed kernel would get the parameters of that entry, which "
            "differ from those of the default one: " + settings,
            NO_ROOT[2] + _then_setup(*options),
        )
        digest = _plan(_as_user(env), *options)["digest"]
        assert _plan(env, *options, wanted=hostcli.EXIT_REFUSED)["digest"] == digest
    assert _agreed(env)[0] == "kernel-cmdline-missing"
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert (_updates(env), _read(env, CMDLINE)) == ([], None)
    # This is what would have happened
    copy_env = fakes.recover(fakes.freeze(env))
    _grubby(copy_env, "--update-kernel=ALL", "--args=" + ON)
    fakes.SysfsBuilder(copy_env.root, copy_env).simulate_kernel_update(NEW_KERNELS[0])
    assert "root=UUID=0ld" in _args(copy_env)[NEW_KERNELS[0]]
    # With the file it does not, and every place keeps what it has
    builder.write(CMDLINE, BASE + "\n")
    start = _args(env)
    txid = _setup(env)
    _run(env, "rollback", txid, "--yes")
    assert _args(env) == start


def test_bluevm_bootargs_last_entry(hosts):
    # What the change itself is about counts for the other refusals, and a
    # variable of GRUB is not for the kernel
    env, builder = hosts()
    _set_options(builder, KERNELS[-1], BASE + " $tuned_params")
    assert _agreed(env)[0] is None
    _run(env, "rollback", _setup(env), "--yes")
    # The default entry counts, and not the first one
    _set_options(builder, KERNELS[-1], BASE + " a=1")
    assert _agreed(env)[0] == "kernel-cmdline-missing"
    builder.default_entry(KERNELS[0])
    assert _agreed(env)[0] is None
    # Unless nobody knows which one it is
    fakes.FakeGrubby(env).script(fail=["default-index"])
    assert _agreed(env)[0] == "kernel-cmdline-missing"


def test_bluevm_bootargs_last_entry_iommu(hosts):
    # Arguments of the IOMMU have refusals of their own, with a command that
    # makes them the same everywhere. What the change leaves alone has none.
    env, builder = hosts()
    _set_options(builder, RESCUE, BASE + " iommu=soft")
    code, message, advice = _refusal(env)
    assert code == "kernel-cmdline-missing"
    assert message.endswith(" those of the default one: %s: iommu=soft" % _entry_id(RESCUE))
    assert advice == NO_ROOT[2] + _then_setup()
    assert _refusal(env, "--iommu-pt")[0] == "entry-value"
    assert _agreed(env)[0] == "kernel-cmdline-missing"
    assert _agreed(_as_user(env))[0] is None
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert (_updates(env), _read(env, CMDLINE)) == ([], None)


def test_bluevm_bootargs_package_manager(hosts, monkeypatch):
    env, builder = hosts()
    start = _files(env)
    _process(env)
    out = _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert "Refused (package-manager)" in out
    assert "dracut" in out
    builder.remove("/proc/77")
    env.rpm_lock.busy = True
    out = _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert "Refused (package-manager)" in out
    env.rpm_lock.busy = False
    assert (_updates(env), _files(env)) == ([], start)
    # One that starts between the two calls stops the second one, and the
    # undo goes on although it still runs
    _script_updates(monkeypatch, {"after": _process})
    env, _builder = hosts()
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: dracut" in out
    assert _updates(env) == [_options("ALL", "", ON), _options("ALL", ON, "")]
    assert _files(env) == start


def test_bluevm_bootargs_cancel(hosts):
    # A signal never stops grubby in the middle, and then all is undone
    env, _builder = hosts()
    start = _files(env)
    env.signal_guard.raise_at("runner:before", "SIGTERM")
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert out.endswith("Cancelled by SIGTERM; the previous state was restored.\n")
    assert len(_updates(env)) == 3
    assert _files(env) == start


################
# Crash matrix #
################


def _seeded_host(hosts, args):
    """
    A host for the matrix, whose rollback gives every byte back: grubby
    puts an argument that it adds again at the end of the line, so the
    replaced one has to be there before, and none may be removed (DV-18)
    """
    env, _builder = hosts(args)
    places = _args(env)
    assert places[CMDLINE] is None
    assert "iommu=off" not in sum(filter(None, places.values()), [])
    if args:
        for name in (*KERNELS, RESCUE):
            assert " %s\n" % args in _read(env, _entry_path(name))
        assert '%s"\n' % args in _read(env, GRUB_DEFAULTS)
    return env


def _matrix_points(matrix, run, whole):
    """
    The points of one run where a crash is simulated. test_bluevm_txn.py has
    every point inside a write of the record and of the journal, so two of
    each are enough here, and without ``whole`` only those of the step.
    """
    record = "%s/%s" % (txn.TxStore.txdir(matrix.txid), txn.RECORD_NAME)
    return [
        point
        for point in matrix.points(run)
        if (whole or point.step is not None)
        and (point.path not in (record, txn.JOURNAL) or point.point in ("rename", "fsync-dir"))
    ]


@pytest.mark.usefixtures("other_operation")
@pytest.mark.parametrize("run", fakes.CrashMatrix.RUNS)
@pytest.mark.parametrize("name", sorted(SEEDED))
def test_bluevm_bootargs_crash_matrix(hosts, name, run):
    args, _added = SEEDED[name]
    matrix = fakes.CrashMatrix(lambda: _seeded_host(hosts, args), SETUP, OTHER_CHANGE)
    points = _matrix_points(matrix, run, whole=name == "add")
    paths = {(point.point, (point.path or "").split(" --args")[0]) for point in points}
    assert {(name, ENTRIES) for name in ("freeze", "thaw", "thawed")} <= paths
    for when in ("runner:before", "runner:after"):
        assert any(key[0] == when and "grubby --update-kernel=ALL" in key[1] for key in paths)
        if run == "apply":
            assert any(key[0] == when and RESCUE_KERNEL in key[1] for key in paths)
            for path in (GRUB_DEFAULTS, CMDLINE):
                assert (when, "/usr/bin/restorecon " + path) in paths
    if run != "apply":
        assert ("undo:0:undo", "kernel-args") in paths
        assert ("open-parent", CMDLINE) in paths
    for point in points:
        matrix.check(run, point)


@pytest.mark.usefixtures("other_operation")
@pytest.mark.parametrize("name", sorted(SEEDED))
def test_bluevm_bootargs_crash_before_the_removal(hosts, name):
    # T-NF-05, R3-tests-NF-B: the inverse call is made, and the file that
    # grubby created is still there or just gone
    args, _added = SEEDED[name]
    matrix = fakes.CrashMatrix(lambda: _seeded_host(hosts, args), SETUP, OTHER_CHANGE)
    points = matrix.points("rollback")
    names = [(point.point, point.path) for point in points]
    [call] = [
        number
        for number, (point, path) in enumerate(names)
        if point == "runner:after" and "--update-kernel=ALL" in (path or "")
    ]
    removed = names.index(("fsync-dir", CMDLINE))
    seen = []
    for point in points[call : removed + 1]:
        env = matrix.make_applied()
        env.faults = point.faults()
        fakes.run_cli(env, matrix.undo, expect_crash=True)
        env = fakes.recover(env.faults.frozen)
        exists = _read(env, CMDLINE) is not None
        seen.append(exists)
        [done, file_line] = _undo_lines(env, matrix.txid)
        assert (done[0], done[2]) == ("ensure", {"undo": "done"})
        if exists:
            assert file_line == REMOVE_SEEDED
        else:
            assert file_line[2] == {"undo": "done"}
        _run(env, *matrix.undo)
        assert _updates(env) == []
        assert fakes.host_tree(env.root) == matrix.start
    assert len(seen) >= 3
    assert seen[0]
    assert not seen[-1]


class _SeedsFromFirst(fakes.FakeGrubby):
    """grubby takes a missing /etc/kernel/cmdline from another entry than bluevm-host expects"""

    def _update_all(self, entries, data, remove, add, limit):
        missing = self._read(self.CMDLINE) is None
        errors = super()._update_all(entries, data, remove, add, limit)
        if missing:
            args = self.update_args(entries[0]["options"].split(), remove, add)
            self._write(self.CMDLINE, " ".join(args) + "\n")
        return errors


@pytest.mark.parametrize("crash", [False, True])
def test_bluevm_bootargs_other_seed(hosts, monkeypatch, crash):
    # Then nothing shows that nobody else wrote the file, and it stays
    monkeypatch.setitem(fakes.SIMULATORS, "grubby", _SeedsFromFirst)
    env, builder = hosts(OFF)
    _set_options(builder, KERNELS[-1], BASE + " loglevel=3 " + OFF)
    builder.default_entry(KERNELS[0])
    before = _args(env)
    if crash:
        env.faults = fakes.FaultPlan().at("runner:after", path="*--update-kernel=ALL*", crash=True)
        fakes.run_cli(env, SETUP, expect_crash=True)
        env = fakes.recover(env.faults.frozen)
        [txid] = fakes.txid_dirs(env.root)
    else:
        txid = _setup(env)
    assert _undo_lines(env, txid)[1] == KEEP_SEEDED
    assert KEPT in _run(env, "rollback", txid, "--yes")
    after = _args(env)
    assert after.pop(CMDLINE) == before[KERNELS[-1]]
    assert after == {place: before[place] for place in after}


def args_tree(root):
    """
    host_tree(), with the arguments of every boot entry and of
    GRUB_CMDLINE_LINUX in alphabetical order and every other byte as it is
    """
    tree = fakes.host_tree(root)
    for path, state in tree.items():
        if path != GRUB_DEFAULTS and not (path.startswith(ENTRIES + "/")):
            continue
        with open(os.path.join(root, path[1:]), encoding="utf-8") as f:
            lines = f.read().split("\n")
        for number, line in enumerate(lines):
            if line.startswith("options "):
                lines[number] = " ".join(["options", *sorted(line.split()[1:])])
            elif line.startswith('GRUB_CMDLINE_LINUX="'):
                args = sorted(line.split('"')[1].split())
                lines[number] = 'GRUB_CMDLINE_LINUX="%s"' % " ".join(args)
        digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        tree[path] = (*state[:-1], digest)
    return tree


def test_bluevm_bootargs_argument_order(hosts):
    # DV-18: grubby puts the argument back at the end of each line
    env, _builder = hosts(OFF + " loglevel=3")
    start, args = fakes.host_tree(env.root), args_tree(env.root)
    entries = [_entry_path(name) for name in (*KERNELS, RESCUE)]
    for path in entries:
        assert " %s loglevel=3\n" % OFF in _read(env, path)
    txid = _setup(env)
    assert args_tree(env.root) != args
    _run(env, "rollback", txid, "--yes")
    end = fakes.host_tree(env.root)
    assert {path for path in {**start, **end} if start.get(path) != end.get(path)} == {
        GRUB_DEFAULTS,
        *entries,
    }
    for path in entries:
        assert " loglevel=3 %s\n" % OFF in _read(env, path)
    assert args_tree(env.root) == args
    # The helper hides nothing else
    fakes.SysfsBuilder(env.root).write(entries[0], _read(env, entries[0]) + "\n")
    assert args_tree(env.root) != args


###############################
# Changes by others meanwhile #
###############################


def _during(env, seam, edit):
    """Run ``edit`` when bluevm-host uses the field ``seam`` of env the next time"""
    original = getattr(env, seam)

    def changed(*args):
        setattr(env, seam, original)
        edit()
        return original(*args)

    setattr(env, seam, changed)


def test_bluevm_bootargs_plan_changed(hosts):
    # The GUI shows the plan of a normal user and asks again when root has another one
    env, builder = hosts()
    start = _args(env)
    digest = _plan(_as_user(env))["digest"]
    assert _plan(env)["digest"] == digest
    line = BASE + " iommu=off"
    builder.cmdline(line)
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"rhgb iommu=off"')
    for name in (*KERNELS, RESCUE):
        _set_options(builder, name, line)
    expected = ("--expect-plan", digest)
    obj = _json(env, *SETUP, *expected, wanted=hostcli.EXIT_PLAN_CHANGED)
    assert obj["plan"]["digest"] == _plan(_as_user(env))["digest"] != digest
    assert obj["plan"]["changes"][0]["params"]["remove"] == ["iommu=off"]
    assert _updates(env) == []
    assert fakes.txid_dirs(env.root) == []
    assert _args(env) != start
    _json(env, *SETUP, "--expect-plan", obj["plan"]["digest"])


def test_bluevm_bootargs_entry_changed_meanwhile(hosts):
    # Before the second plan, which is made under the lock: no other plan,
    # but a refusal
    env, builder = hosts(OFF)
    _during(env, "inhibit", lambda: _set_options(builder, KERNELS[0], BASE))
    obj = _json(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert [refusal["code"] for refusal in obj["plan"]["refusals"]] == ["entries-differ"]
    assert _updates(env) == []
    assert fakes.txid_dirs(env.root) == []


CHANGED = "Another program changed the boot configuration; run the command again."
MEANWHILE = {
    "entry-value": (lambda b: _set_options(b, KERNELS[0], BASE), CHANGED),
    "entry-form": (
        lambda b: b.write(_entry_path(KERNELS[0]), "title a\nlinux /vmlinuz\noptions\troot=a\n"),
        CHANGED,
    ),
    "entry-args": (lambda b: _set_options(b, KERNELS[0], "%s a=b&c %s" % (BASE, OFF)), CHANGED),
    "defaults-value": (lambda b: b.grub_defaults(GRUB_CMDLINE_LINUX='"%s"' % ON), CHANGED),
    "defaults-form": (lambda b: b.grub_defaults(GRUB_CMDLINE_LINUX=OFF), CHANGED),
    "file-value": (lambda b: b.write(CMDLINE, BASE + "\n"), CHANGED),
    "file-form": (lambda b: b.write(CMDLINE, "%s %s\nquiet\n" % (BASE, OFF)), CHANGED),
    "file-args": (lambda b: b.write(CMDLINE, "%s a=\\b %s\n" % (BASE, OFF)), CHANGED),
    "file-gone": (lambda b: b.write(CMDLINE, ""), CHANGED),
    "defaults-link": (lambda b: _make_link(b, GRUB_DEFAULTS), CHANGED),
    "entry-link": (lambda b: _make_link(b, _entry_path(KERNELS[0])), CHANGED),
    "file-directory": (
        lambda b: (b.remove(CMDLINE), b.mkdir(CMDLINE)),
        CMDLINE + " is not a regular file.",
    ),
}


def test_bluevm_bootargs_entry_damaged_before_the_step(hosts):
    # Nothing has to be given back, so only the form of the entry is in the way
    env, builder = hosts()
    text = _read(env, _entry_path(KERNELS[0])) + "options root=a\n"
    _during(env, "rpm_lock", lambda: builder.write(_entry_path(KERNELS[0]), text))
    assert CHANGED in _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert _updates(env) == []


@pytest.mark.parametrize("name", sorted(MEANWHILE))
def test_bluevm_bootargs_changed_before_the_step(hosts, name):
    # After the plans, while the rpm lock was not held yet
    edit, wanted = MEANWHILE[name]
    env, builder = hosts(OFF, cmdline=OFF)
    _during(env, "rpm_lock", lambda: edit(builder))
    out = _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: " + wanted in out
    assert _updates(env) == []
    assert "The previous state was restored." in out


@pytest.mark.parametrize("written", [False, True])
def test_bluevm_bootargs_half_done(hosts, monkeypatch, written):
    # A power cut while grubby works: the defaults and one entry are
    # changed. When the file in /etc/kernel is still missing, the undo itself
    # makes it, and removes it whatever it holds.
    def cut(env):
        if not written:
            fakes.SysfsBuilder(env.root).remove(CMDLINE)

    env, _builder = hosts(OFF)
    start = _files(env)
    _script_updates(monkeypatch, {"update_failures": [1], "after": cut})
    env = fakes.make_env(os.path.dirname(env.root))
    env.faults = fakes.FaultPlan().at("runner:after", path="*--update-kernel=ALL*", crash=True)
    fakes.run_cli(env, SETUP, expect_crash=True)
    monkeypatch.setitem(fakes.SIMULATORS, "grubby", _SeedsFromFirst)
    env = fakes.recover(env.faults.frozen)
    args = _args(env)
    assert ON in args[KERNELS[-1]]
    assert OFF in args[KERNELS[0]]
    [txid] = fakes.txid_dirs(env.root)
    # The preview promises no more than what the undo finds
    assert _undo_lines(env, txid)[1][2] == ({} if written else {"undo": "done"})
    _run(env, "rollback", txid, "--yes")
    assert _files(env) == start


######################
# The step by itself #
######################


def test_bluevm_bootargs_same_kernel(hosts):
    # MAKEDEBUG=yes in /etc/sysconfig/kernel: two entries start one kernel
    env, builder = hosts(cmdline="")
    debug = KERNELS[-1] + "+debug"
    text = _read(env, _entry_path(KERNELS[-1])).replace(" quiet", " debug")
    builder.write(_entry_path(debug), text)
    other_rescue = "1-rescue"
    builder.write(_entry_path(other_rescue), _read(env, _entry_path(RESCUE)))
    before = _args(env)
    txid = _setup(env)
    after = _args(env)
    for name in (*KERNELS, debug):
        assert after[name] == sorted(before[name] + [ON])
    for name in (RESCUE, other_rescue):
        assert after[name] == before[name]
    ids = [entry["id"] for entry in _record(env, txid)["steps"][0]["before"]["entries"]]
    assert sorted(ids) == sorted(
        _entry_id(name) for name in (*KERNELS, debug, RESCUE, other_rescue)
    )
    # One call for one rescue kernel
    assert len(_updates(env)) == 2
    _edit(env, _entry_path(debug), ON, "intel_iommu=sm_on")
    assert _drifted(env, txid) == [_changed_since(_entry_id(debug), "intel_iommu=sm_on", "none")]
    _edit(env, _entry_path(debug), "intel_iommu=sm_on", ON)
    _run(env, "rollback", txid, "--yes")
    assert _args(env) == before


def test_bluevm_bootargs_step_tokens():
    # Only the fixed arguments, whoever asks
    step = bootargs.KernelArgsStep([ON, PT], ["iommu=off"], [OFF])
    assert step.kind == "kernel-args"
    assert step.restart_required
    assert step.keys == {"intel_iommu", "iommu"}
    for wrong in (
        (["amd_iommu=on"], [], []),
        (["quiet"], [], []),
        ([OFF], [], []),
        ([ON], ["quiet"], []),
        ([], [ON], []),
        ([], [IGFX_OFF], []),
        ([ON], [], [ON]),
        ([ON], [], ["iommu=off"]),
        (["intel_iommu=on iommu=pt"], [], []),
    ):
        with pytest.raises(ValueError, match="does not change"):
            bootargs.KernelArgsStep(*wrong)
    allowed = bootargs.ADDABLE | bootargs.REMOVABLE | bootargs.REPLACEABLE
    assert "amd_iommu=on" not in allowed


def test_bluevm_bootargs_step_changed():
    # What the step expects is what grubby does, also where a value occurs
    # twice. grubby misses some of them next to a key without a value, but
    # no plan gets that far.
    words = ("quiet", "iommu=off", PT, OFF, ON)
    for step in (
        bootargs.KernelArgsStep([], ["iommu=off"]),
        bootargs.KernelArgsStep([ON], ["iommu=off"], [OFF]),
        bootargs.KernelArgsStep([ON, PT], ["iommu=off"]),
    ):
        for count in range(4):
            for args in itertools.product(words, repeat=count):
                wanted = checks._grubby(list(args), step.remove, step.add)
                assert step.changed(args) == wanted, args


def _drop(*keys):
    def change(step):
        for key in keys[:-1]:
            step = step[key]
        del step[keys[-1]]

    return change


def _put(value, *keys):
    def change(step):
        for key in keys[:-1]:
            step = step[key]
        step[keys[-1]] = value

    return change


DAMAGED_STEPS = {
    "no-add": _drop("add"),
    "no-replaced": _drop("replaced"),
    "other-token": _put(["amd_iommu=on"], "add"),
    "option": _put(["--copy-default"], "remove"),
    "no-tokens": lambda step: step.update(add=[], remove=[], replaced=[], before=None),
    "nothing-to-undo": lambda step: step.update(add=[], remove=[], replaced=[]),
    "tokens-text": _put(ON, "add"),
    "no-before": _drop("before"),
    "before-none": _put(None, "before"),
    "before-empty": _put({}, "before"),
    "no-entries": _put([], "before", "entries"),
    "entries-none": _put(None, "before", "entries"),
    "no-id": _drop("before", "entries", 0, "id"),
    "id-number": _put(5, "before", "entries", 0, "id"),
    "kernel-none": _put(None, "before", "entries", 0, "kernel"),
    "args-text": _put(OFF, "before", "entries", 0, "args"),
    "args-number": _put([5], "before", "entries", 0, "args"),
    "args-other": _put(["root=a", ON], "before", "entries", 0, "args"),
    "args-missing": _put(["root=a"], "before", "entries", 0, "args"),
    "default-number": _put(0, "before", "default"),
    "no-default": _drop("before", "default"),
    "no-grub": _drop("before", "grub"),
    "grub-text": _put(OFF, "before", "grub"),
    "grub-other": _put(["quiet"], "before", "grub"),
    "no-cmdline": _drop("before", "cmdline"),
    "cmdline-other": _put(["root=a"], "before", "cmdline"),
    "seed-none": _put(None, "before", "seed"),
    "seed-other": _put(["root=a"], "before", "seed"),
    "seed-and-cmdline": lambda step: step["before"].update(cmdline=step["before"]["seed"]),
}


@pytest.mark.parametrize("name", sorted(DAMAGED_STEPS))
def test_bluevm_bootargs_damaged_record(hosts, name):
    env, _builder = hosts(OFF)
    txid = _setup(env)
    path = "%s/%s" % (txn.TxStore.txdir(txid), txn.RECORD_NAME)
    record = _record(env, txid)
    DAMAGED_STEPS[name](record["steps"][0])
    files = _files(env)
    calls = _updates(env)
    fakes.SysfsBuilder(env.root).write(path, json.dumps(record), mode=0o600)
    obj = _json(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_REFUSED)
    assert [refusal["code"] for refusal in obj["plan"]["refusals"]] == ["record-invalid"]
    assert (_files(env), _updates(env)) == (files, calls)


@pytest.mark.parametrize("status", ["failed", "undoing", "undone"])
def test_bluevm_bootargs_state_before_the_snapshot(hosts, status):
    # Another program came first, so the step has recorded nothing, and then
    # the power went while the engine closed the transaction
    env, builder = hosts(OFF, cmdline=OFF)
    _during(env, "rpm_lock", lambda: _set_options(builder, KERNELS[0], BASE))
    _run(env, *SETUP, wanted=hostcli.EXIT_FAILED_RESTORED)
    [txid] = fakes.txid_dirs(env.root)
    record = _record(env, txid)
    [step] = record["steps"]
    assert step["before"] is None
    record["state"] = "restoring"
    step["status"] = status
    step.pop("untouched", None)
    path = "%s/%s" % (txn.TxStore.txdir(txid), txn.RECORD_NAME)
    builder.write(path, json.dumps(record), mode=0o600)
    assert " Nothing was changed.\n" in _run(env, "rollback", txid, "--abandon", "--dry-run")
    files = _files(env)
    _run(env, "rollback", txid, "--yes")
    assert (_files(env), _updates(env)) == (files, [])


def test_bluevm_bootargs_step_not_started():
    # A record from before the snapshot has nothing to undo
    data = dict(bootargs.KernelArgsStep([ON]).to_json(), index=0)
    assert (data["status"], data["before"]) == ("pending", None)
    step = _only(txn.load_steps({"steps": [data]}))
    assert step.drift(None) == step.undo_notes(None) == step.manual_undo(None, None) == []
    assert step.state_lines(None) == ["Nothing was changed."]
    assert step.verify_undone(None) == []
    step.undo(None, None)
    [line] = step.preview_undo(None)
    assert (line.action, line.params) == ("ensure", {"undo": "done"})


def _sync_env(tmp_path, **kwargs):
    build = fakes.SysfsBuilder(tmp_path / "root")
    build.mkdir(fakes.CODE_DIR)
    build.mkdir(ENTRIES, 0o700)
    build.write(ENTRIES + "/a.conf", "options a\n")
    build.write(GRUB_DEFAULTS, "A=b\n")
    return fakes.make_env(tmp_path, **kwargs), build


def test_bluevm_bootargs_sync(tmp_path, monkeypatch):
    env, build = _sync_env(tmp_path)
    env.faults = fakes.FaultPlan(record=True)
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.fstat(fd).st_ino))
    for path in (GRUB_DEFAULTS, ENTRIES + "/a.conf"):
        before = fakes.tree_snapshot(env.root)
        env.writer.sync(path)
        assert fakes.tree_snapshot(env.root) == before
        local = build.local(path)
        # The name of a new file is in the directory
        assert synced == [os.stat(local).st_ino, os.stat(os.path.dirname(local)).st_ino]
        points = [(item["point"], item["path"]) for item in env.faults.passed]
        assert points == [(point, path) for point in ("open-parent", "fsync", "fsync-dir")]
        synced.clear()
        env.faults.passed.clear()


def test_bluevm_bootargs_sync_refused(tmp_path, monkeypatch):
    env, build = _sync_env(tmp_path)
    build.symlink("/etc/default/link", GRUB_DEFAULTS)
    build.mkdir("/etc/default/directory")
    for path, reason in (
        ("/etc/default/missing", "missing"),
        ("/etc/missing/grub", "missing"),
        ("/etc/default/link", "unsafe-path"),
        ("/etc/default/directory", "unsafe-path"),
    ):
        with pytest.raises(hostwrite.HostWriteError) as caught:
            env.writer.sync(path)
        assert caught.value.reason == reason

    def fail(_fd):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(hostwrite.HostWriteError, match="Input/output error"):
            env.writer.sync(GRUB_DEFAULTS)
    os.chmod(build.local("/etc/default"), 0o777)
    with pytest.raises(hostwrite.HostWriteError) as caught:
        env.writer.sync(GRUB_DEFAULTS)
    assert caught.value.reason == "unsafe-path"
    with pytest.raises(PermissionError):
        fakes.make_env(tmp_path, euid=1000).writer.sync(ENTRIES + "/a.conf")


#####################
# The whole command #
#####################


def test_bluevm_bootargs_reference_host(tmp_path):
    # The AMD PC of the owner needs nothing, before and after setup-vfio
    for fresh in (True, False):
        path = tmp_path / str(fresh)
        path.mkdir()
        env, _builder = checks._host(path, fresh=fresh)
        nothing = "Nothing to do.\nThe IOMMU is on. No kernel parameter is needed.\n"
        for each, wanted in (
            (env, nothing),
            (fakes.make_env(path, euid=1000), nothing + NEEDS_ROOT),
        ):
            for argv in (["setup-iommu"], ["setup-iommu", "--dry-run"], list(SETUP)):
                found = fakes.assert_read_only(each, argv)
                assert found == (hostcli.EXIT_OK, wanted, "")
        digests = [
            _plan(each, *options)["digest"]
            for options in ((), ("--iommu-pt",))
            for each in (env, fakes.make_env(path, euid=1000))
        ]
        assert digests[0] == digests[1] != digests[2] == digests[3]
        # The option is a wish of its own, and never applied without it
        plan = _plan(env, "--iommu-pt")
        assert plan["changes"][0]["params"] == {"add": [PT], "remove": [], "replaced": []}
        assert plan["warnings"] == [
            "iommu=pt maps host devices 1:1 and weakens DMA isolation for the host; VFIO devices "
            "are still isolated"
        ]
        assert checks._one(env, "iommu-params").action is None


def test_bluevm_bootargs_check(hosts):
    # "check" leads to the command and never to its refusal, and asking the
    # planner changes nothing either
    env, builder = hosts()
    found = []
    for args in (BASE, BASE + " " + IGFX_OFF):
        _set_options(builder, KERNELS[0], args)
        for each in (env, _as_user(env)):
            _code, out, _err = fakes.assert_read_only(each, ["check", "--setup-only", "--json"])
            results = {result["id"]: result for result in json.loads(out)["results"]}
            found.append(results["iommu-params"]["action"])
    # Only root sees the older entry
    assert found == ["setup-iommu", "setup-iommu", None, "setup-iommu"]


def _lost(settings):
    return checks.LOST % settings


@pytest.mark.parametrize("etc", [False, True])
@pytest.mark.parametrize("name", ["add", "replace-off", "remove", "passthrough", "everything"])
def test_bluevm_bootargs_again_before_the_restart(hosts, name, etc):
    # setup-iommu, restart, rollback, and setup-iommu once more: the IOMMU is
    # still on, but the next start does not have what turned it on
    (vendor, args, options), _summary, *_others = CHANGES[name]
    env, builder = hosts(args, vendor=vendor, cmdline=args if etc else None)
    start = _args(env)
    txid = _setup(env, *options)
    _restart(env, builder)
    assert _agreed(env) == (None, None, [])
    _run(env, "rollback", txid, "--yes")
    for each in (env, _as_user(env)):
        out = _run(each, "setup-iommu")
        assert out.startswith("Nothing to do.\nThe IOMMU is on, but a restart or a new kernel may")
        assert checks.RESTART_AND_SETUP + "\n" in out
        assert _agreed(each) == (None, checks.RESTART_AND_SETUP, [])
        if options:
            refusal = _refusal(each, *options)
            assert refusal[0] == "existing-value"
            assert refusal[2] == "Restart the computer." + _then_setup(*options)
    assert _args(env) == start
    # What the text says leads to the change
    _restart(env, builder)
    _setup(env, *options)
    _restart(env, builder)
    assert _agreed(env) == (None, None, [])


def test_bluevm_bootargs_lost(hosts):
    # Typed once into the boot menu
    env, builder = hosts(cmdline="", vendor="GenuineIntel")
    user = _as_user(env)
    builder.cmdline("%s %s" % (BASE, ON))
    builder.iommu_group(0, [])
    newest = _entry_id(KERNELS[-1])
    files = "/proc/cmdline: intel_iommu=on; /etc/kernel/cmdline: none; GRUB_CMDLINE_LINUX: none"
    assert _plan(env)["notes"] == [_lost(newest + ": none"), checks.RESTART_AND_SETUP]
    assert _plan(user)["notes"][:2] == [_lost(files), checks.RESTART_AND_SETUP]
    assert _agreed(env)[0] is None
    assert _agreed(user)[0] is None
    # iommu=pt alone would leave the IOMMU off. Only root sees that, in the
    # default boot entry.
    plan = _plan(user, "--iommu-pt")
    assert plan["changes"][0]["params"]["add"] == [PT]
    advice = "Restart the computer." + _then_setup("--iommu-pt")
    assert plan["notes"][:2] == [_lost(files), advice]
    assert _refusal(env, "--iommu-pt") == (
        "entries-differ",
        "The kernel parameters are not the same everywhere: %s: none" % newest,
        advice + SHOW_ENTRIES,
    )
    digest = _plan(env, "--iommu-pt", wanted=hostcli.EXIT_REFUSED)["digest"]
    assert digest == plan["digest"]
    # On AMD it is the other way round
    env, builder = hosts("iommu=off", vendor="AuthenticAMD")
    builder.cmdline(BASE)
    builder.iommu_group(0, [])
    assert _plan(env)["notes"][0] == _lost(newest + ": iommu=off")
    assert _agreed(_as_user(env))[1] == checks.RESTART_AND_SETUP
    advice = "Restart the computer." + _then_setup("--iommu-pt")
    assert _refusal(env, "--iommu-pt")[::2] == ("entries-differ", advice)
    _restart(env, builder)
    _setup(env, "--iommu-pt")


def _only_one_entry(env, builder):
    """grubby changed the default boot entry alone, as many guides say"""
    _grubby(env, "--update-kernel=/boot/vmlinuz-" + KERNELS[-1], "--args=" + ON)
    _restart(env, builder)


def _mkconfig(env, builder):
    """grub2-mkconfig wrote the boot entries from the empty GRUB_CMDLINE_LINUX"""
    builder.grub_defaults(GRUB_CMDLINE_LINUX='""')
    _setup(env)
    _restart(env, builder)
    for name in KERNELS:
        _edit(env, _entry_path(name), " " + ON, "")


@pytest.mark.parametrize("prepare", [_only_one_entry, _mkconfig])
def test_bluevm_bootargs_lost_in_some_places(hosts, prepare):
    # A restart does not make the places the same, but one command does
    env, builder = hosts(cmdline="")
    prepare(env, builder)
    command = "Run 'sudo grubby --update-kernel=ALL --args=\"%s\"', then restart the computer." % ON
    assert _agreed(env) == (None, command, [])
    note, advice = _plan(env)["notes"][:2]
    assert (note.startswith(_lost("")), advice) == (True, command)
    # Not where something has to be repaired first
    text = _read(env, _entry_path(KERNELS[0]))
    builder.write(_entry_path(KERNELS[0]), text.replace("options ", "options\t"))
    assert _agreed(env)[1] == ONE_LINE + _then_setup()
    builder.write(_entry_path(KERNELS[0]), text)
    # Nor where grubby must not run at all
    builder.write("/run/.containerenv", "")
    refusal = _only(bootargs.setup_refusals(env))
    assert refusal.code == "container"
    assert _plan(env, wanted=hostcli.EXIT_REFUSED)["notes"][1] == refusal.advice
    assert checks._one(env, "iommu-params").advice == refusal.advice
    builder.remove("/run/.containerenv")
    _follow(env, builder, command)
    for each in (env, _as_user(env)):
        assert _agreed(each) == (None, None, [])
        assert _plan(each)["notes"][0] == ACTIVE["intel"][0]


def test_bluevm_bootargs_lost_passthrough(hosts):
    # AMD needs no argument, so nothing but iommu=pt is lost. Without a
    # restart it is in one boot entry, too.
    env, builder = hosts(cmdline="", vendor="AuthenticAMD")
    _grubby(env, "--update-kernel=/boot/vmlinuz-" + KERNELS[-1], "--args=" + PT)
    _restart(env, builder)
    command = "Run 'sudo grubby --update-kernel=ALL --args=\"%s\"', then restart the computer." % PT
    assert _refusal(env, "--iommu-pt")[::2] == ("existing-value", command)
    then_setup = "Restart the computer." + _then_setup("--iommu-pt")
    assert _refusal(_as_user(env), "--iommu-pt")[2] == then_setup
    assert _agreed(env) == (None, None, [])
    _follow(env, builder, command)
    assert _plan(env, "--iommu-pt")["notes"][1] == "iommu=pt is already set."


def test_bluevm_bootargs_rescue_default(hosts):
    # The change gives the rescue entry its old arguments back, so it would
    # not reach the next start
    env, builder = hosts(OFF, cmdline=OFF)
    builder.default_entry("0-rescue-" + fakes.MACHINE_ID)
    start = _files(env)
    command = "sudo grubby --set-default=/boot/vmlinuz-" + KERNELS[-1]
    for options in ((), ("--iommu-pt",)):
        assert _refusal(env, *options) == (
            "rescue-default",
            "The default boot entry is the rescue entry, and setup-iommu leaves the kernel "
            "parameters of that one as they are.",
            "Choose another default boot entry, for example with '%s'." % command
            + _then_setup(*options),
        )
        digest = _plan(_as_user(env), *options)["digest"]
        assert _plan(env, *options, wanted=hostcli.EXIT_REFUSED)["digest"] == digest
    result = checks._one(env, "iommu-params")
    assert (result.status, result.action) == (checks.ERROR, None)
    assert command in result.advice
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert (_updates(env), _files(env)) == ([], start)
    # Neither is it one for a start that has the IOMMU by chance
    builder.cmdline("%s %s" % (BASE, ON))
    builder.iommu_group(0, [])
    assert command in _agreed(env)[1]
    builder.write("/run/.containerenv", "")
    assert "grubby" not in checks._one(env, "iommu-params").advice
    builder.remove("/run/.containerenv")
    _restart(env, builder)
    _by_hand(env, [command])
    _setup(env)
    _restart(env, builder)
    assert _agreed(env) == (None, None, [])


def test_bluevm_bootargs_rescue_default_later(hosts):
    # After the change a restart does not help while that entry starts next,
    # and the command for every entry would take its old parameters away
    env, builder = hosts(OFF, cmdline=OFF)
    _setup(env)
    after = _files(env)
    builder.default_entry(RESCUE + "-" + fakes.MACHINE_ID)
    command = "sudo grubby --set-default=/boot/vmlinuz-" + KERNELS[-1]
    advice = "Choose another default boot entry, for example with '%s'." % command
    for options in ((), ("--iommu-pt",)):
        code, _message, found = _refusal(env, *options)
        assert (code, found) == ("rescue-default", advice + _then_setup(*options))
    plan = _plan(_as_user(env))
    assert plan["notes"][0] == INTEL_RESTART
    assert _agreed(env) == ("rescue-default", advice + _then_setup(), [])
    _restart(env, builder)
    assert _agreed(env)[0] == "rescue-default"
    _by_hand(env, [command])
    _restart(env, builder)
    assert _agreed(env) == (None, None, [])
    assert _files(env) == after


def test_bluevm_bootargs_rescue_default_passthrough(hosts):
    # iommu=pt is everywhere but there, and the IOMMU of an AMD host is on
    # with that entry as well
    env, builder = hosts(vendor="AuthenticAMD", cmdline="")
    builder.iommu_group(0, [])
    _setup(env, "--iommu-pt")
    _restart(env, builder)
    assert _plan(env, "--iommu-pt")["notes"][1] == "iommu=pt is already set."
    builder.default_entry(RESCUE + "-" + fakes.MACHINE_ID)
    for _start in range(2):
        code, _message, advice = _refusal(env, "--iommu-pt")
        assert code == "rescue-default"
        assert "--set-default=/boot/vmlinuz-%s'" % KERNELS[-1] in advice
        # Nothing else needs that parameter
        assert _agreed(env) == (None, None, [])
        _restart(env, builder)


def test_bluevm_bootargs_mkconfig(hosts):
    # grub2-mkconfig drops the argument from the boot entries, and leaves
    # /etc/kernel/cmdline alone when that is the newer file
    env, builder = hosts(cmdline="", grub='""')
    start = _args(env)
    txid = _setup(env)
    [note] = [note for note in _plan(env)["notes"] if "grub2-mkconfig" in note]
    assert note == _mkconfig_note(ON)
    # Nobody has looked at the boot entries without root
    assert _mkconfig_note(ON, root=False) in _plan(_as_user(env))["notes"]
    for name in KERNELS:
        _edit(env, _entry_path(name), " " + ON, "")
    _restart(env, builder)
    # Only the command brings it back, and the rollback still works then.
    # setup-iommu names it as root.
    [command] = re.findall(r"Then run '(.*)'\.$", note)
    code, _message, advice = _refusal(env)
    assert (code, "Run '%s'," % command in advice) == ("entries-differ", True)
    assert _agreed(env)[0] == "entries-differ"
    _by_hand(env, [command])
    _restart(env, builder)
    assert _agreed(env)[0] is None
    assert _plan(env)["notes"][0] == ACTIVE["intel"][0]
    _run(env, "rollback", txid, "--yes")
    assert _args(env) == start
    # With --iommu-pt it has both arguments, and with a refusal there is none
    _restart(env, builder)
    _setup(env, "--iommu-pt")
    assert _mkconfig_note(ON + " " + PT) in _plan(env)["notes"]
    note = checks.MKCONFIG % (ON + " " + PT) + _then_setup("--iommu-pt")
    assert note in _plan(_as_user(env), "--iommu-pt")["notes"]
    builder.write("/run/.containerenv", "")
    notes = _plan(env, wanted=hostcli.EXIT_REFUSED)["notes"]
    assert checks.MKCONFIG % (ON + " " + PT) in notes


def test_bluevm_bootargs_needs_root(hosts):
    env, _builder = hosts()
    user = _as_user(env)
    code, _out, err = fakes.assert_read_only(user, SETUP)
    assert code == hostcli.EXIT_NEEDS_ROOT
    assert "sudo bluevm-host setup-iommu" in err
    plan = _plan(user)
    assert plan["complete_view"] is False
    assert _plan(env)["complete_view"] is True
    # Nothing to do is said to everybody
    _setup(env)
    out = _run(user, "setup-iommu")
    assert out.startswith("Nothing to do.\n" + INTEL_RESTART)


def test_bluevm_bootargs_container(hosts):
    env, builder = hosts()
    digest = _plan(env)["digest"]
    builder.write("/run/.containerenv", "")
    for each in (env, _as_user(env)):
        plan = _plan(each, wanted=hostcli.EXIT_REFUSED)
        assert [refusal["code"] for refusal in plan["refusals"]] == ["container"]
        assert plan["digest"] == digest
        assert _agreed(each)[0] == "container"
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert _updates(env) == []
    # Everything that is in the way, in the check too
    fakes.FakeGrubby(env).script(fail=["info"])
    refusals = _plan(env, wanted=hostcli.EXIT_REFUSED)["refusals"]
    assert [refusal["code"] for refusal in refusals] == ["container", "entries-unreadable"]
    result = checks._one(env, "iommu-params")
    assert result.detail.split("\n")[1:] == [refusal["message"] for refusal in refusals]
    assert result.advice == " ".join(refusal["advice"] for refusal in refusals)


@pytest.mark.parametrize("point", ["runner:before", "runner:after"])
def test_bluevm_bootargs_unfinished(hosts, point):
    # After a crash the change is still missing, or only a restart seems to
    # be. The engine wants the rollback first, so the check does not offer
    # the command.
    env, _builder = hosts()
    env.faults = fakes.FaultPlan().at(point, path="*--update-kernel=ALL*", crash=True)
    fakes.run_cli(env, SETUP, expect_crash=True)
    env = fakes.recover(env.faults.frozen)
    [txid] = fakes.txid_dirs(env.root)
    for each in (env, fakes.recover(env.root, euid=1000)):
        assert [refusal.code for refusal in bootargs.setup_refusals(each)] == ["open-transaction"]
        # Said once, also by an engine that puts it into every plan
        plan = _plan(each, wanted=hostcli.EXIT_REFUSED)
        assert [refusal["code"] for refusal in plan["refusals"]] == ["open-transaction"]
        assert _asks_restart(plan["notes"]) == []
        result = checks._one(each, "iommu-params")
        assert result.action is None
        if point == "runner:before":
            assert txid in result.detail.split("\n")[-1]
            assert "bluevm-host rollback " + txid in result.advice
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    _run(env, "rollback", txid, "--yes")
    assert _agreed(env)[0] is None


@pytest.mark.usefixtures("other_operation")
def test_bluevm_bootargs_invalid_record(hosts):
    # Without root only the journal tells it, and not why. Whoever offers
    # the command asks setup_refusals().
    env, builder = hosts()
    _run(env, *OTHER_CHANGE)
    [txid] = fakes.txid_dirs(env.root)
    builder.write("%s/%s" % (txn.TxStore.txdir(txid), txn.RECORD_NAME), "{", mode=0o600)
    journal = json.loads(_read(env, txn.JOURNAL))
    [entry] = [entry for entry in journal["transactions"] if entry["txid"] == txid]
    entry["state"] = "invalid"
    builder.write(txn.JOURNAL, json.dumps(journal))
    for each in (env, _as_user(env)):
        refusal = _only(bootargs.setup_refusals(each))
        assert refusal.code == "record-invalid"
        assert refusal.message.startswith("The record of %s cannot be read" % txid)
        assert refusal.message.endswith(" cannot be read.") == (each is not env)
        assert "rollback %s --abandon" % txid in refusal.advice
        result = checks._one(each, "iommu-params")
        assert (result.status, result.action) == (checks.ERROR, None)
        assert result.detail.split("\n")[-1] == refusal.message
        assert result.advice == refusal.advice
        # The change itself is still the same for both, and refused once
        plan = _plan(each, wanted=hostcli.EXIT_REFUSED)
        assert plan["changes"][0]["params"]["add"] == [ON]
        assert _only(plan["refusals"])["code"] == "record-invalid"
    _run(env, *SETUP, wanted=hostcli.EXIT_REFUSED)
    assert _updates(env) == []


@pytest.mark.usefixtures("other_operation")
def test_bluevm_bootargs_unsafe_state_directory(hosts):
    # Nobody can trust the records, but the check still says what it found
    env, _builder = hosts()
    _run(env, *OTHER_CHANGE)
    path = "/var/lib/bluevm"
    os.chmod(os.path.join(env.root, path[1:]), 0o775)
    refusal = _only(bootargs.setup_refusals(env))
    assert refusal.code == "records-unreadable"
    assert refusal.message == "%s is not safe to use: its group can write to it." % path
    assert refusal.advice.startswith("Check %s: " % path)
    result = checks._one(env, "iommu-params")
    assert (result.status, result.action) == (checks.ERROR, None)
    assert result.detail == checks.INTEL_OFF + "\n" + refusal.message
    assert result.advice == refusal.advice
    [shown] = _plan(env, wanted=hostcli.EXIT_REFUSED)["refusals"]
    assert shown == {"code": refusal.code, "message": refusal.message, "advice": refusal.advice}
    os.chmod(os.path.join(env.root, path[1:]), 0o755)
    assert _agreed(env)[0] is None


def test_bluevm_bootargs_restorecon_in_the_step(hosts):
    # T-01: outside a step nothing changes a label in /etc or /boot
    env, _builder = hosts()
    env.faults = fakes.FaultPlan(record=True)
    _run(env, "rollback", _setup(env), "--yes")
    calls = [
        (item["path"].split()[-1], item["active_step"] is not None)
        for item in env.faults.passed
        if item["point"] == "runner:before" and "/restorecon " in item["path"]
    ]
    assert (GRUB_DEFAULTS, True) in calls
    assert (CMDLINE, True) in calls
    assert not [
        path for path, active in calls if not active and not path.startswith(("/var", "/run"))
    ]
    updates = [
        item["active_step"].kind
        for item in env.faults.passed
        if item["point"] == "runner:before" and "/grubby --update-kernel" in item["path"]
    ]
    assert updates == ["kernel-args"] * 3


def test_bluevm_bootargs_empty_defaults(hosts):
    # grubby leaves an empty variable alone, and so does the change
    default = {"GRUB_CMDLINE_LINUX": '""', "GRUB_CMDLINE_LINUX_DEFAULT": '"quiet %s"' % ON}
    for settings, note in (
        ({"GRUB_CMDLINE_LINUX": '""'}, True),
        ({"GRUB_CMDLINE_LINUX": None}, True),
        # GRUB's own variable gives it to the entries, too
        (default, False),
    ):
        env, builder = hosts(cmdline="")
        builder.grub_defaults(**settings)
        text = _read(env, GRUB_DEFAULTS)
        dropped = _mkconfig_note(ON)
        before = _args(env)
        plan = _plan(env)
        assert (dropped in plan["notes"]) == note
        txid = _setup(env)
        assert _read(env, GRUB_DEFAULTS) == text
        assert _record(env, txid)["steps"][0]["before"]["grub"] == []
        assert _args(env)[KERNELS[0]] == sorted(before[KERNELS[0]] + [ON])
        # It stays true, so it is said again, but not where bluevm-host
        # changes nothing
        assert (dropped in _plan(env)["notes"]) == note
        assert _agreed(env)[0] is None
        builder.write("/run/ostree-booted", "")
        assert _agreed(env)[0] is None
        assert dropped not in _plan(env)["notes"]
        builder.remove("/run/ostree-booted")
        _run(env, "rollback", txid, "--yes")
        assert (_read(env, GRUB_DEFAULTS), _args(env)) == (text, before)


def test_bluevm_bootargs_defaults_would_be_empty(hosts):
    # The undo could not put the only argument back
    env, builder = hosts("iommu=off", vendor="AuthenticAMD", grub='"iommu=off"')
    before = _args(env)
    command = "Run 'sudo grubby --update-kernel=ALL --remove-args=\"iommu=off\"', then restart the "
    command += "computer."
    for each, advice in ((env, command), (_as_user(env), checks.ASK_ROOT)):
        assert _refusal(each) == (
            "grub-default-empty",
            "GRUB_CMDLINE_LINUX in /etc/default/grub would have no argument left, and grubby adds "
            "none to an empty value, so the change could not be undone.",
            advice,
        )
        assert checks._one(each, "iommu-params").advice == advice
    # The terminal tells a normal user too what nobody has looked at yet
    out = _run(_as_user(env), "setup-iommu", "--dry-run", wanted=hostcli.EXIT_REFUSED)
    notes = "".join("  %s\n" % line for line in NEEDS_ROOT.splitlines())
    fix = "    How to fix: %s\n" % checks.ASK_ROOT
    assert out.endswith(fix + "Nothing was changed. About these changes:\n" + notes)
    # Another argument in its place can be exchanged again
    txid = _setup(env, "--iommu-pt")
    assert _args(env)[GRUB_DEFAULTS] == [PT]
    _run(env, "rollback", txid, "--yes")
    assert _args(env) == before
    # A file that grubby would damage gets no grubby command
    builder.write(GRUB_DEFAULTS, "GRUB_CMDLINE_LINUX=iommu=off\n")
    assert _refusal(env)[0] == "grub-default-format"
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"iommu=off"')
    _solve(env, builder, command)


def test_bluevm_bootargs_help(hosts):
    env, _builder = hosts()
    out = _run(env, "setup-iommu", "--help")
    assert "--iommu-pt" in out
    assert "iommu=pt" in out
    assert "Set the kernel parameters that the IOMMU needs" in _run(env, "--help")
