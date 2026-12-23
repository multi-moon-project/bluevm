# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of tests/bluevm_fakes.py: the fake host tree, the simulators, the
crash simulation, fake time and the isolation fixture with its violation
list (section 12 of docs/rancangan/FASE4-BLUEVM-HOST.md).
"""

import builtins
import contextlib
import datetime
import functools
import json
import os
import re
import signal
import stat
import subprocess
import sys

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst import xmlutil
from virtinst.bluevm import detect, hostcli, hostrun
from virtinst.bluevm.hostfs import HostFS, RootOnlyRead
from virtinst.connection import VirtinstConnection

# The behaviour of the test operation "fakes-op" (see _fakes_operation)
_SCENARIO = {}


def _fakes_operation():
    """A read-only test operation that runs _SCENARIO["run"]"""
    return hostcli.Operation(
        "fakes-op",
        "Test operation of test_bluevm_fakes.py",
        run=_SCENARIO["run"],
        add_arguments=_SCENARIO.get("add_arguments"),
        json_output=True,
    )


@pytest.fixture(name="fakes_op")
def fakes_op_fixture(monkeypatch):
    """Register "fakes-op"; the test sets its run function in the returned dict"""
    monkeypatch.setitem(hostcli.SUBCOMMANDS, "fakes-op", (__name__, "_fakes_operation"))
    _SCENARIO.clear()
    yield _SCENARIO
    _SCENARIO.clear()


def _reference_env(tmp_path, fresh=True, **kwargs):
    """make_env() over reference_host(): (env, builder)"""
    env = fakes.make_env(tmp_path, **kwargs)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.reference_host(fresh=fresh)
    return env, builder


def _local(env, hostpath):
    return os.path.join(env.root, hostpath.lstrip("/"))


def _reloads(root):
    with open(os.path.join(root, ".fake", "systemctl.json"), encoding="utf-8") as f:
        return json.load(f)["reloads"]


#################
# tree_snapshot #
#################


def test_bluevm_fakes_tree_snapshot_sees_changes(tmp_path, monkeypatch):
    root = tmp_path / "root"
    builder = fakes.SysfsBuilder(root)
    builder.write("/etc/a.conf", "one\n")
    builder.symlink("/etc/link", "/etc/a.conf")
    before = fakes.tree_snapshot(root)
    assert before["/etc/a.conf"][0] == "file"
    assert before["/etc/link"] == (
        "link",
        before["/etc/link"][1],
        os.getuid(),
        os.getgid(),
        "a.conf",
    )

    # Content
    builder.write("/etc/a.conf", "two\n")
    changed = fakes.tree_snapshot(root)
    assert changed["/etc/a.conf"] != before["/etc/a.conf"]
    builder.write("/etc/a.conf", "one\n")
    assert fakes.tree_snapshot(root) == before

    # Mode
    os.chmod(root / "etc" / "a.conf", 0o600)
    assert fakes.tree_snapshot(root)["/etc/a.conf"][1] == 0o600
    os.chmod(root / "etc" / "a.conf", 0o644)
    assert fakes.tree_snapshot(root) == before

    # Link target
    builder.symlink("/etc/link", "/etc/b.conf")
    assert fakes.tree_snapshot(root)["/etc/link"][4] == "b.conf"
    builder.symlink("/etc/link", "/etc/a.conf")

    # Owner: no os.chown, so the test runs the same as root and as a user
    real_lstat = os.lstat
    target = os.fspath(root / "etc" / "a.conf")

    def other_owner(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if os.fspath(path) != target:
            return st
        values = list(st[:10])
        values[stat.ST_UID] = st.st_uid + 1
        return os.stat_result(values)

    monkeypatch.setattr(os, "lstat", other_owner)
    assert fakes.tree_snapshot(root)["/etc/a.conf"][2] == os.getuid() + 1
    monkeypatch.undo()
    assert fakes.tree_snapshot(root) == before

    # A new name, and the exclude list
    builder.write("/var/lib/bluevm/x", "")
    assert "/var/lib/bluevm/x" in fakes.tree_snapshot(root)
    assert "/var/lib/bluevm/x" not in fakes.tree_snapshot(root, exclude=("/var/lib/bluevm",))


def test_bluevm_fakes_host_tree(tmp_path):
    root = tmp_path / "root"
    builder = fakes.SysfsBuilder(root)
    builder.reference_host()
    before = fakes.host_tree(root)
    # The blueVM store, /run/bluevm and the simulators' state do not count
    for hostpath in ("/var/lib/bluevm/transactions/x", "/run/bluevm/y.lock", "/.fake/z.json"):
        builder.write(hostpath, "state\n")
    # Nor does the boot time
    builder.btime(12345)
    assert fakes.host_tree(root) == before
    # Anything else does
    builder.write("/etc/modprobe.d/bluevm.conf", "options vfio-pci ids=10de:2482\n")
    assert fakes.host_tree(root) != before


def test_bluevm_fakes_write_read_only(tmp_path):
    # A read-only fake file (/proc/cmdline is 0444) is written again, also
    # by a test that does not run as root: write() never opens a file that
    # its owner cannot write. Root could, so the mode is checked at open.
    builder = fakes.SysfsBuilder(tmp_path / "root")
    local = builder.local("/proc/cmdline")
    opened = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if isinstance(file, (str, os.PathLike)) and os.fspath(file) == local and "w" in mode:
            exists = os.path.lexists(local)
            opened.append(stat.S_IMODE(os.lstat(local).st_mode) if exists else None)
        return real_open(file, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(builtins, "open", recording_open)
        for mode in (0o444, 0o400, 0o644):
            builder.write("/proc/cmdline", "BOOT_IMAGE=%o\n" % mode, mode=mode)
    assert opened == [None, 0o644, 0o600]
    with open(local, encoding="utf-8") as f:
        assert f.read() == "BOOT_IMAGE=644\n"
    assert stat.S_IMODE(os.lstat(local).st_mode) == 0o644


##################
# reference_host #
##################


def test_bluevm_fakes_reference_host_tree(tmp_path):
    root = tmp_path / "root"
    builder = fakes.SysfsBuilder(root)
    builder.reference_host()
    links = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                links += 1
                assert not os.readlink(path).startswith("/"), path
    assert links > 50
    # Distinct kernel mtimes, newest last
    mtimes = [os.lstat(root / "boot" / ("vmlinuz-" + kver)).st_mtime for kver in builder.KERNELS]
    assert mtimes == sorted(set(mtimes))
    assert builder.default_kernel() == builder.KERNELS[-1]
    # The directories the tmpfiles entry creates, and nothing else of blueVM
    assert stat.S_IMODE(os.lstat(root / "run" / "bluevm").st_mode) == 0o755
    assert stat.S_IMODE(os.lstat(root / "run" / "bluevm" / "hugepages").st_mode) == 0o700
    assert os.listdir(root / "run") == ["bluevm"]
    assert os.listdir(root / "run" / "bluevm") == ["hugepages"]
    assert not os.path.lexists(root / "var" / "lib" / "bluevm")
    # Fresh: the host drivers own the RTX slot
    hostfs = HostFS(str(root))
    assert hostfs.readlink_basename("/sys/bus/pci/devices/0000:01:00.0/driver") == "nouveau"
    assert hostfs.readlink_basename("/sys/bus/pci/devices/0000:01:00.1/driver") == "snd_hda_intel"
    assert hostfs.listdir("/sys/bus/pci/devices/0000:01:00.0/drm") == ["card1", "renderD129"]
    assert hostfs.read_text("/sys/bus/pci/devices/0000:0a:00.0/boot_vga") == "1"
    assert hostfs.read_text("/sys/class/drm/card0-HDMI-A-1/status") == "connected"
    assert hostfs.read_text("/proc/sys/kernel/osrelease") == builder.default_kernel()


def test_bluevm_fakes_reference_host_modes_ignore_umask(tmp_path):
    # Every file and directory gets an explicit mode (T-09): the same tree
    # under two umasks, the code copy of make_env() included
    snapshots = []
    for number, umask in enumerate((0o077, 0o002)):
        old = os.umask(umask)
        try:
            env = fakes.make_env(tmp_path / str(number))
            fakes.SysfsBuilder(env.root, env).reference_host()
        finally:
            os.umask(old)
        snapshots.append(fakes.tree_snapshot(env.root))
    assert snapshots[0] == snapshots[1]


def test_bluevm_fakes_reference_host_matches_testdriver(tmp_path):
    root = tmp_path / "root"
    builder = fakes.SysfsBuilder(root)
    builder.reference_host()
    conn = utils.URIs.openconn(fakes.reference_uri())
    devices = detect.read_pci_devices(conn)
    from_xml = {
        str(address): (info.vendor_id, info.product_id, info.pci_class, info.iommu_group)
        for address, info in devices.items()
    }
    assert builder.pci_inventory() == from_xml
    # The members of each IOMMU group
    hostfs = HostFS(str(root))
    for address, info in devices.items():
        group = "/sys/kernel/iommu_groups/%d/devices" % info.iommu_group
        assert hostfs.listdir(group) == sorted(str(member) for member in info.iommu_members)
        assert str(address) in hostfs.listdir(group)
    # The GPU slot is ready for passthrough with the host's own drivers read from sysfs
    gpus = detect.gpus_from_devices(
        detect.read_pci_devices(
            conn, detect.sysfs_class_lookup(hostfs), detect.sysfs_driver_lookup(hostfs)
        )
    )
    states = {(str(gpu.address), gpu.kind, gpu.iommu_status) for gpu in gpus}
    assert states == {
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_READY),
        ("0000:0a:00.0", detect.GPU_IGPU, detect.IOMMU_READY),
    }


def test_bluevm_fakes_reference_host_reboot(tmp_path, monkeypatch):
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.reference_host()
    hour_before = fakes.FIXED_NOW - datetime.timedelta(hours=1)
    assert builder.current_btime() == int(hour_before.timestamp())
    before = fakes.host_tree(env.root)
    builder.write("/run/user-session-file", "gone after a reboot\n")
    builder.write("/run/bluevm/hugepages/vm.json", "{}\n")
    rules = []
    monkeypatch.setattr(fakes, "REBOOT_RULES", [lambda b, now: rules.append((b, now))])
    boottime = env.boottime()

    builder.simulate_reboot(fakes.FIXED_NOW)
    assert fakes.host_tree(env.root) == before
    assert builder.current_btime() == int(fakes.FIXED_NOW.timestamp())
    assert rules == [(builder, fakes.FIXED_NOW)]
    assert env.boottime() == boottime + fakes.REBOOT_BOOTTIME_STEP
    assert not os.path.lexists(_local(env, "/run/user-session-file"))
    assert os.listdir(_local(env, "/run/bluevm/hugepages")) == []
    assert stat.S_IMODE(os.lstat(_local(env, "/run/bluevm/hugepages")).st_mode) == 0o700

    # A restart before the current boot time is a test bug
    with pytest.raises(AssertionError, match="before btime"):
        builder.simulate_reboot(fakes.FIXED_NOW - datetime.timedelta(seconds=1))
    # Later restarts are fine, also at env.clock()
    builder.simulate_reboot(env.clock())
    assert builder.current_btime() == int(fakes.FIXED_NOW.timestamp())


def test_bluevm_fakes_reference_host_configured(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fakes, "CONFIGURED_STATE", [calls.append])
    root = tmp_path / "root"
    builder = fakes.SysfsBuilder(root)
    builder.reference_host(fresh=False)
    assert calls == [builder]
    # No record, and the RTX slot without the host drivers
    assert not os.path.lexists(root / "var" / "lib" / "bluevm")
    hostfs = HostFS(str(root))
    for bdf in (builder.RTX, builder.RTX_AUDIO):
        assert hostfs.readlink_basename("/sys/bus/pci/devices/%s/driver" % bdf) is None
    assert not hostfs.exists("/sys/class/drm/card1")
    # Fresh hosts do not run the configured-state functions
    fakes.SysfsBuilder(tmp_path / "fresh").reference_host()
    assert calls == [builder]


def test_bluevm_fakes_code_copy(tmp_path):
    env = fakes.make_env(tmp_path)
    top = _local(env, fakes.CODE_DIR)
    files = 0
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames:
            assert stat.S_IMODE(os.lstat(os.path.join(dirpath, name)).st_mode) == 0o755
        for name in filenames:
            assert stat.S_IMODE(os.lstat(os.path.join(dirpath, name)).st_mode) == 0o644
            files += 1
    assert files == len(fakes.code_files())
    with open(os.path.join(top, "virtinst", "bluevm", "hostrun.py"), "rb") as f:
        copied = f.read()
    with open(os.path.join(utils.TOPDIR, "virtinst", "bluevm", "hostrun.py"), "rb") as f:
        assert copied == f.read()
    for relpath in fakes.KNOWN_UNMAINTAINED:
        assert not os.path.lexists(os.path.join(top, relpath))
    assert env.code_dir == fakes.CODE_DIR
    assert env.packaged_hook_path == fakes.CODE_DIR + "/virtinst/bluevm/qemuhook.py"
    # Trusted for the owner that made the copy, not for another one
    assert hostrun.code_trusted(env, env.code_dir)
    assert hostrun.code_trusted(env, env.code_dir + "/virtinst/bluevm/hostrun.py")
    env.trusted_uid = os.getuid() + 1
    assert not hostrun.code_trusted(env, env.code_dir)


##############
# Simulators #
##############


def test_bluevm_fakes_simulators(tmp_path):
    env, _builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    rpm = hostrun.resolve_tool(env, "rpm")
    assert systemctl == "/usr/bin/systemctl"

    def run(*argv):
        return env.runner.run(list(argv), check=False)

    assert run(systemctl, "is-active", "virtqemud.socket").stdout == "active\n"
    assert run(systemctl, "start", "x").returncode == 1

    assert run(rpm, "--eval", "%{_rpmlock_path}").stdout == fakes.FakeRpm.LOCK_PATH + "\n"
    result = run(rpm, "-q", "grubby")
    assert (result.returncode, result.stdout[:7]) == (0, "grubby-")
    result = run(rpm, "-q", "nothing", "grubby")
    assert result.returncode == 1
    assert result.stdout.startswith("package nothing is not installed\ngrubby-")
    # A file that no package owns, and one that does not exist
    result = run(rpm, "-qf", "/etc/machine-id")
    assert (result.returncode, result.stderr) == (1, "")
    assert result.stdout == "file /etc/machine-id is not owned by any package\n"
    result = run(rpm, "-qf", "/usr/bin/x")
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == "error: file /usr/bin/x: No such file or directory\n"
    assert run(rpm, "--rebuilddb").returncode == 1
    assert run(rpm, "-q", "--whatprovides", "x").stderr.startswith("Unknown fake rpm call")

    # A mutating reload is recorded in the fake root, so a frozen copy carries it
    env.active_step = "test"
    env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.service"], mutating=True)
    assert _reloads(env.root) == ["virtqemud.service"]
    assert env.runner.calls[-1] == [systemctl, "try-reload-or-restart", "virtqemud.service"]


def test_bluevm_fakes_systemctl_units(tmp_path):
    # The answers of systemd 262 on Fedora 45
    env, _builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    fake = fakes.FakeSystemctl(env)

    def run(*args, mutating=False):
        result = env.runner.run([systemctl, *args], check=False, mutating=mutating)
        return result.returncode, result.stdout, result.stderr

    env.active_step = "test"
    # A unit that does not exist
    missing = "libvirtd.service"
    assert run("is-enabled", missing) == (4, "not-found\n", "")
    assert run("is-active", missing) == (4, "inactive\n", "")
    error = "Failed to reload-or-try-restart %s: Unit %s not found.\n" % (missing, missing)
    assert run("try-reload-or-restart", missing, mutating=True) == (5, "", error)

    # Units in all states; a reload of one that does not run does nothing.
    # "activating" is not from a recording but from job_type_collapse() of
    # systemd: only an active or reloading unit gets a job to reload it.
    enabled = {"enabled": 0, "static": 0, "alias": 0, "indirect": 0, "disabled": 1, "masked": 1}
    active = {"active": 0, "reloading": 0, "inactive": 3, "failed": 3, "activating": 3}
    for state, status in enabled.items():
        fake.script(units={"x.service": {"enabled": state, "active": "inactive"}})
        assert run("is-enabled", "x.service") == (status, state + "\n", "")
    for state, status in active.items():
        fake.script(units={"x.service": {"enabled": "enabled", "active": state}}, reloads=[])
        assert run("is-active", "x.service") == (status, state + "\n", "")
        assert run("try-reload-or-restart", "x.service", mutating=True) == (0, "", "")
        assert _reloads(env.root) == ([] if status else ["x.service"])

    # A failing reload leaves the unit active, and the next one can work
    fake.script(units=fake.DEFAULT_UNITS, reloads=[], failing_reloads=1)
    call = ("try-reload-or-restart", "virtqemud.service")
    status, stdout, stderr = run(*call, mutating=True)
    assert (status, stdout) == (1, "")
    assert stderr.startswith('Job for virtqemud.service failed.\nSee "systemctl status ')
    assert _reloads(env.root) == []
    assert run("is-active", "virtqemud.service") == (0, "active\n", "")
    assert run(*call, mutating=True) == (0, "", "")
    assert _reloads(env.root) == ["virtqemud.service"]
    with pytest.raises(AssertionError, match="unknown modes"):
        fake.script(unit={})

    # show prints a block for each unit, in an order of its own
    assert run("show", "-p", "ActiveState", "virtqemud.service") == (0, "ActiveState=active\n", "")
    fake.script(units={"m.service": {"enabled": "masked", "active": "inactive"}})
    properties = "UnitFileState,ActiveState,LoadState,NoSuchProperty"
    assert run("show", "-p", properties, "m.service", missing) == (
        0,
        "LoadState=masked\nActiveState=inactive\nUnitFileState=masked\n\n"
        "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n",
        "",
    )


def test_bluevm_fakes_grubby_needs_root(tmp_path):
    # /boot/loader/entries is 0700: without root the real grubby sees no
    # entries, and mostly exits 0 all the same (T-NF-02)
    denied = "grep: /boot/grub2/grubenv: Permission denied\n"
    kernel = "/boot/vmlinuz-" + fakes.SysfsBuilder.KERNELS[0]
    for euid in (0, 1000):
        env, _builder = _reference_env(tmp_path / str(euid), euid=euid)
        grubby = hostrun.resolve_tool(env, "grubby")

        def run(*args, env=env, grubby=grubby):
            env.active_step = "test"
            result = env.runner.run([grubby, *args], check=False, mutating=len(args) == 2)
            return result.returncode, result.stdout, result.stderr

        before = fakes.tree_snapshot(env.root)
        if euid:
            assert run("--info=ALL") == (0, "", denied)
            assert run("--default-index") == (0, "\n", denied)
            status, stdout, stderr = run("--update-kernel=ALL", "--args=quiet")
            assert (status, stdout) == (0, "")
            assert stderr.startswith(denied)
            assert "/etc/kernel/cmdline: Permission denied\n" in stderr
            error = denied + "The param %s is incorrect\n" % kernel
            assert run("--update-kernel=" + kernel, "--args=quiet") == (1, "", error)
            assert fakes.tree_snapshot(env.root) == before
        else:
            assert run("--info=ALL")[1].startswith("index=0\n")
            assert run("--default-index") == (0, "0\n", "")
            assert run("--update-kernel=ALL", "--args=x=1") == (0, "", "")
            assert run("--update-kernel=" + kernel, "--args=x=2") == (0, "", "")
            assert fakes.tree_snapshot(env.root) != before


def test_bluevm_fakes_lsinitrd_needs_root(tmp_path):
    # The images are 0600: without root the real lsinitrd fails with
    # another status than for a missing image, and it never fails for a
    # file that the image does not have (T-NF-02)
    conf = fakes.MODPROBE_CONF
    kver = fakes.SysfsBuilder.KERNELS[0]
    image = "/boot/initramfs-%s.img" % kver
    for euid in (0, 1000):
        env, builder = _reference_env(tmp_path / str(euid), euid=euid)
        lsinitrd = hostrun.resolve_tool(env, "lsinitrd")

        def run(*args, env=env, lsinitrd=lsinitrd):
            result = env.runner.run([lsinitrd, *args], check=False)
            return result.returncode, result.stdout, result.stderr

        missing = run("/boot/initramfs-x.img")
        assert missing[:2] == (1, "")
        assert missing[2].startswith("/boot/initramfs-x.img does not exist\n")
        for data in (
            fakes.FakeImage(kver, {conf: "text\n"}).to_bytes(),
            # Cut off, but the file is still there, and nothing at all
            fakes.FakeImage(kver, {conf: "text\n"}, whole=False).to_bytes(),
            b"damaged",
        ):
            builder.write(image, data, mode=0o600)
            found, listing = run("-f", conf, image), run(image)
            if euid:
                assert found[:2] == (2, "")
                assert listing[0] == 6
                assert "nouveau" not in listing[1]
                assert "%s: Permission denied\n" % image in found[2]
                assert "%s: Permission denied\n" % image in listing[2]
                continue
            whole = not found[2]
            assert (found[0], listing[0]) == ((0, 0) if whole else (2, 6))
            assert found[1] == ("" if data == b"damaged" else "text\n")
            assert ("nouveau.ko.xz" in listing[1]) == (data != b"damaged")
            assert run("-f", "/etc/absent", image)[:2] == (found[0], "")
        assert run("--unknown")[0] == 1


def test_bluevm_fakes_lsinitrd_patterns(tmp_path):
    # lsinitrd passes the path to cpio, which takes it for a pattern: "*"
    # matches "/" too and a backslash quotes. Several files come joined, and
    # a link prints nothing.
    kver = fakes.SysfsBuilder.KERNELS[0]
    path = "/boot/initramfs-%s.img" % kver
    env, builder = _reference_env(tmp_path)
    files = {
        "/etc/modprobe.d/b[1].conf": "b\n",
        "/etc/modprobe.d/a.conf": "\u00e9\n",
        "/usr/lib/modprobe.d/c.conf": "c\n",
        "/etc/a.conf": "no\n",
    }
    image = fakes.FakeImage(kver, files, links={"/etc/modprobe.d/z.conf": "/dev/null"})
    builder.write(path, image.to_bytes(), mode=0o600)

    def run(*args):
        lsinitrd = hostrun.resolve_tool(env, "lsinitrd")
        return env.runner.run([lsinitrd, *args], check=False).stdout

    for pattern, text in (
        ("*/modprobe.d/*.conf", "\u00e9\nb\nc\n"),
        ("/etc/modprobe.d/a.conf", "\u00e9\n"),
        ("etc/modprobe.d/a.conf", "\u00e9\n"),
        ("/etc/modprobe.d/?.conf", "\u00e9\n"),
        ("/etc/modprobe.d/b[1].conf", ""),
        ("/etc/modprobe.d/b\\[1].conf", "b\n"),
        ("/etc/modprobe.d/z.conf", ""),
    ):
        assert run("-f", pattern, path) == text, pattern
    lines = run(path).splitlines()
    # The size is that of the bytes
    start = "%s   1 root     root     %8d Sep  9 00:00 etc/modprobe.d/%s"
    assert start % ("-rw-r--r--", 3, "a.conf") in lines
    assert start % ("lrwxrwxrwx", 9, "z.conf -> /dev/null") in lines


def test_bluevm_fakes_simple_fakes():
    nss = fakes.FakeNSS(users={1000: ("alice", 1000)}, groups={"libvirt": (980, ["bob", "alice"])})
    assert nss.user_by_uid(1000) == ("alice", 1000)
    assert nss.user_by_uid(0) is None
    assert nss.group("libvirt") == (980, ["alice", "bob"])
    assert nss.group("kvm") is None

    lock = fakes.FakeRpmLock()
    with lock():
        assert lock.held
    assert lock.taken == 1
    assert not lock.held
    with pytest.raises(hostrun.PackageManagerBusy), fakes.FakeRpmLock(busy=True)():
        pass

    inhibit = fakes.FakeInhibit()
    with inhibit("shutdown:sleep", "Changing the boot configuration"):
        assert inhibit.active == 1
    assert inhibit.calls == [("shutdown:sleep", "Changing the boot configuration")]
    assert inhibit.active == 0

    disk = fakes.FakeDiskFree()
    gib = fakes.FakeDiskFree.GIB
    assert disk("/var/lib/bluevm") == (200 * gib, 400 * gib)
    assert disk("/boot") == (gib // 2, gib)
    assert disk("/boot/efi/EFI/fedora") == (gib // 2, gib)
    assert disk("/bootx") == (200 * gib, 400 * gib)

    deadline = fakes.InlineDeadline(timeouts=1)
    with pytest.raises(hostrun.LibvirtTimeout):
        deadline(lambda: 1, 5)
    assert deadline(lambda: 2) == 2
    assert deadline.calls == [5, hostrun.LIBVIRT_DEADLINE_SECONDS]


###########################
# FakeRunner and template #
###########################


def test_bluevm_fakes_fake_runner_template(tmp_path):
    env, _builder = _reference_env(tmp_path)
    assert isinstance(env.runner, fakes.FakeRunner)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    # Through the shared template: unknown programs and bare names are refused
    for argv in (["/bin/sh", "-c", "true"], ["systemctl", "is-active", "x"], ["/usr/bin/sh"]):
        with pytest.raises(hostrun.ToolMissing):
            env.runner.run(argv)
    # A mutating call outside a step is refused before anything runs
    with pytest.raises(hostrun.HostChangeOutsideStep):
        env.runner.run([systemctl, "try-reload-or-restart", "x.service"], mutating=True)
    assert env.runner.calls == []
    # check=True raises CommandError with the simulator's result
    with pytest.raises(hostrun.CommandError) as error:
        env.runner.run([systemctl, "is-active", "nothing.service"])
    assert error.value.result.returncode == 4
    # handlers replace single simulators
    seen = []

    def handler(argv, input_bytes):
        seen.append((argv, input_bytes))
        return fakes.command_result(argv, 0, "custom\n")

    runner = fakes.FakeRunner(env, handlers={"systemctl": handler})
    assert runner.run([systemctl, "is-active", "x"], input_bytes=b"in").stdout == "custom\n"
    assert seen == [([systemctl, "is-active", "x"], b"in")]


def test_bluevm_fakes_missing_simulator(tmp_path, monkeypatch):
    env, _builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    monkeypatch.delitem(fakes.SIMULATORS, "systemctl")
    with fakes.expect_violations("simulator"):
        with pytest.raises(AssertionError, match="no simulator for systemctl"):
            env.runner.run([systemctl, "is-active", "x"])
    assert env.runner.calls == []


##########
# Faults #
##########


def test_bluevm_fakes_frozen_copy(tmp_path):
    env, _builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    plan = fakes.FaultPlan(record=True)
    plan.at("runner:before", nth=2, path="*try-reload-or-restart*", crash=True)
    env.faults = plan
    env.active_step = "reload"

    def reload(unit):
        env.runner.run([systemctl, "try-reload-or-restart", unit], mutating=True)

    reload("virtqemud.socket")
    with pytest.raises(fakes.SimulatedCrash):
        reload("virtqemud.service")
    frozen = plan.frozen
    assert frozen == os.path.join(os.path.dirname(env.root), "frozen")
    # The copy holds the state at the fault point: the second reload never ran
    assert _reloads(frozen) == ["virtqemud.socket"]
    # Later writes reach only the original tree, and the fault fires only once
    reload("virtqemud.service")
    assert _reloads(env.root) == ["virtqemud.socket", "virtqemud.service"]
    assert _reloads(frozen) == ["virtqemud.socket"]
    passed = [(item["point"], item["path"].split()[-1], item["nth"]) for item in plan.passed]
    assert passed == [
        ("runner:before", "virtqemud.socket", 1),
        ("runner:after", "virtqemud.socket", 1),
        ("runner:before", "virtqemud.service", 1),
        ("runner:before", "virtqemud.service", 2),
        ("runner:after", "virtqemud.service", 1),
    ]
    assert {item["active_step"] for item in plan.passed} == {"reload"}
    # The copy is a whole host: links stay links, and the store would be in it
    assert os.path.islink(os.path.join(frozen, "usr", "sbin"))
    assert fakes.host_tree(frozen) == fakes.host_tree(env.root)


def test_bluevm_fakes_exception_fault(tmp_path):
    env, _builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    env.faults = fakes.FaultPlan().at("runner:after", nth=1, path="*virtqemud.socket")
    env.active_step = "reload"
    with pytest.raises(fakes.FaultInjected, match="runner:after"):
        env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.socket"], mutating=True)
    # The fault came after the command: its effect is there, and no copy was made
    assert _reloads(env.root) == ["virtqemud.socket"]
    assert env.faults.frozen is None
    # Non-mutating calls pass no fault point
    env.runner.run([systemctl, "is-active", "virtqemud.socket"])
    # One exception fault and one crash fault per plan
    plan = fakes.FaultPlan().at("write").at("rename", crash=True)
    with pytest.raises(ValueError, match="one exception fault"):
        plan.at("fsync")
    with pytest.raises(ValueError, match="one exception fault"):
        plan.at("fsync", crash=True)


######################
# Clock and recovery #
######################


def test_bluevm_fakes_clock():
    clock = fakes.FakeClock()
    first = clock()
    assert first == fakes.FIXED_NOW
    assert first.tzinfo is datetime.timezone.utc
    assert clock() == first + datetime.timedelta(seconds=1)
    clock.advance(60)
    assert clock() == first + datetime.timedelta(seconds=62)
    held = first + datetime.timedelta(days=3)
    clock.hold(held)
    assert [clock(), clock()] == [held, held]
    clock.release()
    # The clock goes on after the held time: it never hands out a time
    # before one it already handed out
    assert clock() == held + datetime.timedelta(seconds=1)
    # A hold of an earlier time does not take the clock back
    clock.hold(first)
    assert clock() == first
    clock.release()
    assert clock() == held + datetime.timedelta(seconds=2)
    clock.release()
    assert clock() == held + datetime.timedelta(seconds=3)

    boottime = fakes.FakeBoottime()
    assert boottime() == fakes.FakeBoottime.START
    boottime.set(2000.5)
    assert boottime() == 2000.5

    monotonic = fakes.FakeMonotonic()
    start = monotonic()
    monotonic.sleep(2.5)
    assert monotonic() == start + 2.5
    assert monotonic.slept == [2.5]

    rand_hex = fakes.CounterHex()
    assert [rand_hex(), rand_hex(), rand_hex(4)] == ["0001", "0002", "00000003"]


@pytest.mark.parametrize("hold", [False, True])
def test_bluevm_fakes_recover_continues_time(tmp_path, hold):
    clock = fakes.FakeClock()
    boottime = fakes.FakeBoottime()
    env, _builder = _reference_env(tmp_path, clock=clock, boottime=boottime)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    handed_out = [env.clock() for _ in range(3)]
    held = fakes.FIXED_NOW + datetime.timedelta(days=1)
    if hold:
        clock.hold(held)
        handed_out.append(env.clock())
    boottime.set(1234.5)
    env.sleep(7)
    assert env.rand_hex() == "0001"
    plan = fakes.FaultPlan().at("runner:before", crash=True)
    env.faults = plan
    env.active_step = "reload"
    with pytest.raises(fakes.SimulatedCrash):
        env.runner.run([systemctl, "try-reload-or-restart", "x.service"], mutating=True)

    recovered = fakes.recover(plan.frozen)
    assert recovered.root == plan.frozen
    assert isinstance(recovered.hostfs, HostFS)
    first = recovered.clock()
    if hold:
        # A hold stays in force across the crash
        assert first == held
        assert isinstance(recovered.clock, fakes.FakeClock)
        fakes.FakeClock.release(recovered.clock)
        first = recovered.clock()
    # The advancing clock goes on after every value the crashed env handed
    # out, the held one included
    assert first > max(handed_out)
    assert first == max(handed_out) + datetime.timedelta(seconds=1)
    assert recovered.boottime() == 1234.5
    assert recovered.monotonic() == env.monotonic()
    assert recovered.rand_hex() == "0002"
    # The copy keeps mtimes, so ages stay the same
    kernel = "/boot/vmlinuz-" + fakes.SysfsBuilder.KERNELS[0]
    assert os.lstat(_local(recovered, kernel)).st_mtime == os.lstat(_local(env, kernel)).st_mtime


def test_bluevm_fakes_signals_at_points(tmp_path):
    env, _builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    env.active_step = "reload"
    env.signal_guard.raise_at("runner:before", signal.SIGTERM)
    # Outside the guard nothing fires
    env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.socket"], mutating=True)
    assert env.cancel is None
    with env.signal_guard():
        env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.service"], mutating=True)
        # The call itself finishes; only check_cancel() raises
        assert env.cancel == signal.SIGTERM
        with pytest.raises(hostrun.Cancelled, match="SIGTERM"):
            env.check_cancel()
    assert env.signal_guard.entered == 1
    assert env.signal_guard.active == 0
    assert _reloads(env.root) == ["virtqemud.socket", "virtqemud.service"]


############
# make_env #
############


def test_bluevm_fakes_make_env_defaults(tmp_path, monkeypatch):
    # Without the factories that the slices after S1 add
    monkeypatch.setattr(fakes, "ENV_SEAMS", {})
    env = fakes.make_env(tmp_path)
    assert env.root == os.path.join(tmp_path, "root")
    assert env.hostfs.root == env.root
    assert env.privileged
    assert env.environ == {}
    assert env.log_path is None
    assert (env.trusted_uid, env.trusted_gid) == (os.getuid(), os.getgid())
    assert env.requested_by_uid() == 0
    assert env.clock() == fakes.FIXED_NOW
    assert not env.isatty()
    assert isinstance(env.runner, fakes.FakeRunner)
    assert env.runner.env is env
    assert isinstance(env.faults, fakes.FaultPlan)
    assert env.faults.signals is env.signal_guard
    with pytest.raises(ConnectionRefusedError):
        env.connect()
    # Lazy fields without an ENV_SEAMS factory fail on first use
    for name in fakes.LAZY_FIELDS:
        seam = getattr(env, name)
        assert isinstance(seam, fakes.MissingSeam)
        with fakes.expect_violations("seam"):
            with pytest.raises(AssertionError, match="no ENV_SEAMS factory for " + name):
                getattr(seam, "anything")
        with fakes.expect_violations("seam"):
            with pytest.raises(AssertionError, match=name):
                fakes.MissingSeam.__call__(seam)


def test_bluevm_fakes_make_env_seams(tmp_path, monkeypatch):
    monkeypatch.setitem(fakes.ENV_SEAMS, "writer", lambda env: ("writer of", env.root))
    runner_envs = []

    def runner_factory(env):
        runner_envs.append(env)
        return fakes.FakeRunner(env)

    env = fakes.make_env(
        tmp_path,
        runner=runner_factory,
        euid=1000,
        tty_answers=["y"],
        environ={"PKEXEC_UID": "1000"},
        ledger="my ledger",
    )
    assert env.writer == ("writer of", env.root)
    assert env.ledger == "my ledger"
    assert runner_envs == [env]
    assert env.isatty()
    assert env.stdin.readline() == "y\n"
    assert not env.privileged
    assert env.requested_by_uid() == 1000
    # Unprivileged: the denying HostFS of ROOT_ONLY_PATHS
    builder = fakes.SysfsBuilder(env.root)
    builder.mkdir("/etc/libvirt", 0o700)
    builder.write("/etc/libvirt/qemu.conf", "")
    assert env.hostfs.isdir("/etc/libvirt")
    with pytest.raises(PermissionError):
        env.hostfs.listdir_strict("/etc/libvirt")
    with fakes.expect_violations("RootOnlyRead"):
        with pytest.raises(RootOnlyRead):
            env.hostfs.read_text("/etc/libvirt/qemu.conf")
    # A runner object is used as it is
    runner = fakes.FakeRunner(env)
    assert fakes.make_env(tmp_path / "other", runner=runner).runner is runner


###########
# run_cli #
###########


def test_bluevm_fakes_run_cli_streams(tmp_path, fakes_op):
    def run(_env, _args, out):
        print("to sys.stdout")
        print("to sys.stderr", file=sys.stderr)
        out.line("through Output")
        return 4

    fakes_op["run"] = run
    env = fakes.make_env(tmp_path)
    saved = (sys.stdout, sys.stderr)
    code, out, err = fakes.run_cli(env, ["fakes-op"])
    assert (sys.stdout, sys.stderr) == saved
    assert code == 4
    assert out == "to sys.stdout\nthrough Output\n"
    assert err == "to sys.stderr\n"


def test_bluevm_fakes_run_cli_crashes(tmp_path, fakes_op):
    env = fakes.make_env(tmp_path)

    def crash(_env, _args, out):
        out.line("before the crash")
        raise fakes.SimulatedCrash("crash point")

    fakes_op["run"] = crash
    code, out, _err = fakes.run_cli(env, ["fakes-op"], expect_crash=True)
    assert code == fakes.CRASHED
    assert out == "before the crash\n"
    with pytest.raises(fakes.SimulatedCrash):
        fakes.run_cli(env, ["fakes-op"])

    fakes_op["run"] = lambda env, args, out: 0
    with pytest.raises(AssertionError, match="no crash happened"):
        fakes.run_cli(env, ["fakes-op"], expect_crash=True)

    # main() turns an interrupt while running into exit 1; one that escapes
    # main() fails the test
    def interrupted(env, args, out):
        raise KeyboardInterrupt

    fakes_op["run"] = interrupted
    assert fakes.run_cli(env, ["fakes-op"])[0] == hostcli.EXIT_ERROR

    def escaping(parser):
        raise KeyboardInterrupt

    fakes_op["add_arguments"] = escaping
    with pytest.raises(AssertionError, match="KeyboardInterrupt escaped"):
        fakes.run_cli(env, ["fakes-op"])


def test_bluevm_fakes_assert_read_only(tmp_path, fakes_op):
    env, builder = _reference_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")

    def reading(env, args, out):
        env.runner.run([systemctl, "is-active", "virtqemud.socket"])
        if args.json:
            out.emit({"exit": 0})
        return 0

    fakes_op["run"] = reading
    assert fakes.assert_read_only(env, ["fakes-op"])[0] == 0
    assert fakes.assert_read_only(env, ["fakes-op", "--json"])[1] == '{"exit": 0}\n'

    def writing(_env, _args, _out):
        builder.write("/etc/modprobe.d/x.conf", "")
        return 0

    fakes_op["run"] = writing
    with pytest.raises(AssertionError):
        fakes.assert_read_only(env, ["fakes-op"])

    def mutating(env, _args, _out):
        env.active_step = "step"
        try:
            env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.socket"], mutating=True)
        finally:
            env.active_step = None
        return 0

    fakes_op["run"] = mutating
    with pytest.raises(AssertionError):
        fakes.assert_read_only(env, ["fakes-op"])

    def two_objects(_env, _args, out):
        out.emit({"exit": 0})
        out.emit({"exit": 0})
        return 0

    fakes_op["run"] = two_objects
    with pytest.raises(AssertionError):
        fakes.assert_read_only(env, ["fakes-op", "--json"])


def test_bluevm_fakes_json_objects():
    assert fakes.json_objects('{"a": 1}\n') == [{"a": 1}]
    assert fakes.json_objects('{"a": 1}\n{"b": 2}\n') == [{"a": 1}, {"b": 2}]
    assert not fakes.json_objects("")
    with pytest.raises(ValueError):
        fakes.json_objects('{"a": 1} text')


#####################################
# The isolation fixture (12.1)      #
#####################################


def test_bluevm_fakes_isolation_spawn(tmp_path):
    assert getattr(subprocess, "_USE_POSIX_SPAWN") is False
    # sys.executable children run, with the default close_fds=True
    result = subprocess.run(
        [sys.executable, "-c", "print('child')"], capture_output=True, check=False
    )
    assert result.returncode == 0
    assert result.stdout == b"child\n"
    marker = tmp_path / "marker"
    with fakes.expect_violations("spawn"):
        with pytest.raises(AssertionError, match="/bin/true"):
            subprocess.run(["/bin/true"], check=False)
        with pytest.raises(AssertionError, match="refusing to start"):
            subprocess.run(["/bin/sh", "-c", "touch '%s'" % marker], check=False)
        with pytest.raises(AssertionError):
            subprocess.run([sys.executable, "-c", "pass"], executable="/bin/sh", check=False)
        for name, args in (
            ("posix_spawn", ("/bin/true", ["/bin/true"], {})),
            ("system", ("true",)),
            ("popen", ("true",)),
            ("execv", ("/bin/true", ["/bin/true"])),
        ):
            with pytest.raises(AssertionError, match="os.%s is not allowed" % name):
                getattr(os, name)(*args)
    assert not marker.exists()
    # A wrapper file under tmp_path may start (the prologue test renders one)
    wrapper = tmp_path / "wrapper"
    wrapper.write_text("#!%s\nraise SystemExit(3)\n" % sys.executable)
    wrapper.chmod(0o755)
    assert subprocess.run([str(wrapper)], check=False).returncode == 3


# Every os function that starts a process, with arguments that would start
# nothing even if a call went through: a program that does not exist
_NOWHERE = "/nonexistent/bluevm-refused"
_REFUSED_OS_CALLS = {
    "system": (_NOWHERE,),
    "popen": (_NOWHERE,),
    "execl": (_NOWHERE, _NOWHERE),
    "execle": (_NOWHERE, _NOWHERE, {}),
    "execlp": (_NOWHERE, _NOWHERE),
    "execlpe": (_NOWHERE, _NOWHERE, {}),
    "execv": (_NOWHERE, [_NOWHERE]),
    "execve": (_NOWHERE, [_NOWHERE], {}),
    "execvp": (_NOWHERE, [_NOWHERE]),
    "execvpe": (_NOWHERE, [_NOWHERE], {}),
    "spawnl": (os.P_WAIT, _NOWHERE, _NOWHERE),
    "spawnle": (os.P_WAIT, _NOWHERE, _NOWHERE, {}),
    "spawnlp": (os.P_WAIT, _NOWHERE, _NOWHERE),
    "spawnlpe": (os.P_WAIT, _NOWHERE, _NOWHERE, {}),
    "spawnv": (os.P_WAIT, _NOWHERE, [_NOWHERE]),
    "spawnve": (os.P_WAIT, _NOWHERE, [_NOWHERE], {}),
    "spawnvp": (os.P_WAIT, _NOWHERE, [_NOWHERE]),
    "spawnvpe": (os.P_WAIT, _NOWHERE, [_NOWHERE], {}),
    "posix_spawn": (_NOWHERE, [_NOWHERE], {}),
    "posix_spawnp": (_NOWHERE, [_NOWHERE], {}),
}


def _refused_os(name):
    """
    os.<name>, after checking that it is the fixture's refusing stand-in:
    the real function is never called, not even when the fixture regressed
    """
    function = getattr(os, name)
    assert getattr(function, "bluevm_refused", None) == name, "os.%s is not refused" % name
    return function


def test_bluevm_fakes_isolation_refused_os_list():
    assert sorted(getattr(fakes, "_REFUSED_OS_FUNCTIONS")) == sorted(_REFUSED_OS_CALLS)


@pytest.mark.parametrize("name", sorted(_REFUSED_OS_CALLS))
def test_bluevm_fakes_isolation_refused_os(name):
    # Each refused function records its own violation before it raises
    # (R2-tests-NF-C)
    function = _refused_os(name)
    with fakes.expect_violations("spawn"):
        with pytest.raises(AssertionError, match="os.%s is not allowed" % name):
            function(*_REFUSED_OS_CALLS[name])
    assert not fakes.violations()


class _Reached(Exception):
    """Raised by the stand-in of the real spawn when the guard let a call through"""


def test_bluevm_fakes_isolation_guard(tmp_path, monkeypatch):
    # The guard of a nested isolated() in front of a stand-in of the real
    # spawn: what it lets through reaches the stand-in, nothing starts
    # (section 12.1: only sys.executable or a rendered wrapper, no shell)
    reached = []
    real = getattr(subprocess.Popen, "_execute_child")

    @functools.wraps(real)
    def stand_in(_popen, args, _executable, *_rest, **_kwargs):
        reached.append(args)
        raise _Reached()

    monkeypatch.setattr(subprocess.Popen, "_execute_child", stand_in)
    inner = tmp_path / "inner"
    inner.mkdir()
    exe = sys.executable

    def script(path, first_line):
        path.write_text(first_line + "\nraise SystemExit(0)\n")
        path.chmod(0o755)
        return str(path)

    outside = script(tmp_path / "outside", "#!" + exe)
    (inner / "link").symlink_to(outside)
    allowed = [
        [exe, "-c", "pass"],
        [script(inner / "wrapper", "#!" + exe)],
        [script(inner / "rendered", "#!%s -IB" % exe)],
    ]
    refused = [
        ([exe, "-c", "pass"], {"shell": True}),
        (exe, {"shell": True}),
        ([exe, "-c", "pass"], {"executable": "/bin/sh"}),
        (["/bin/true"], {}),
        ([script(inner / "tool", "#!/bin/sh")], {}),
        ([script(inner / "longer", "#!%sx" % exe)], {}),
        ([script(inner / "empty", "")], {}),
        ([str(inner / "missing")], {}),
        ([str(inner)], {}),
        ([str(inner / "link")], {}),
        ([script(tmp_path / "innerx", "#!" + exe)], {}),
    ]
    with fakes.isolated(inner):
        for argv in allowed:
            with pytest.raises(_Reached):
                subprocess.Popen(argv)
        for argv, kwargs in refused:
            with fakes.expect_violations("spawn"):
                with pytest.raises(AssertionError, match="refusing to start"):
                    subprocess.Popen(argv, **kwargs)
    assert reached == allowed


def test_bluevm_fakes_tool_cannot_start(tmp_path):
    # SysfsBuilder.tool() files name no interpreter: they never start, and
    # the guard refuses them like any program that is no wrapper
    builder = fakes.SysfsBuilder(tmp_path / "root")
    builder.tool("systemctl")
    path = builder.local("/usr/bin/systemctl")
    with open(path, encoding="utf-8") as f:
        assert f.read() == "#!/nonexistent/bluevm-fake-tool\n# fake systemctl\nexit 1\n"
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o755
    with fakes.expect_violations("spawn"):
        with pytest.raises(AssertionError, match="refusing to start"):
            subprocess.run([path], check=False)


def test_bluevm_fakes_violations_caught(tmp_path, monkeypatch):
    # Each violation is recorded even when the code under test catches it
    # (R2-tests-NF-C)
    monkeypatch.setattr(fakes, "ENV_SEAMS", {})
    env, builder = _reference_env(tmp_path, euid=1000)
    builder.mkdir("/etc/libvirt", 0o700)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    monkeypatch.delitem(fakes.SIMULATORS, "systemctl")
    provokers = [
        lambda: subprocess.run(["/bin/true"], check=False),
        lambda: env.runner.run([systemctl, "is-active", "x"]),
        lambda: getattr(env.writer, "write_file")("/etc/x", b""),
        lambda: env.hostfs.listdir("/etc/libvirt"),
        lambda: HostFS("/"),
        lambda: _refused_os("system")(_NOWHERE),
        lambda: _refused_os("posix_spawn")(_NOWHERE, [_NOWHERE], {}),
    ]
    kinds = ["spawn", "simulator", "seam", "RootOnlyRead", "HostAccessForbidden", "spawn", "spawn"]
    with contextlib.ExitStack() as stack:
        for kind in dict.fromkeys(kinds):
            stack.enter_context(fakes.expect_violations(kind))
        for provoke in provokers:
            try:
                provoke()
            except Exception:
                pass
        recorded = fakes.violations()
    assert [item.kind for item in recorded] == kinds
    for item in recorded:
        assert "test_bluevm_fakes_violations_caught" in item.stack
    assert "systemctl" in recorded[1].detail
    assert recorded[5].detail.startswith("os.system(")
    assert recorded[6].detail.startswith("os.posix_spawn(")
    assert not fakes.violations()


def test_bluevm_fakes_fake_root_refused(tmp_path, monkeypatch):
    # A fake root that is the real "/", leads out of the test's directory
    # or follows the cwd is refused before make_env() or SysfsBuilder
    # creates or changes anything: no chmod of the real "/"
    (tmp_path / "dir").mkdir()
    (tmp_path / "hostroot").symlink_to("/")
    monkeypatch.chdir(tmp_path)
    touched = []

    def refusing(name):
        def call(*args, **_kwargs):
            touched.append((name, args))
            raise AssertionError("os.%s was reached" % name)

        return call

    roots = [
        "/",
        "//",
        "/..",
        str(tmp_path / "hostroot"),
        str(tmp_path / "hostroot" / "made-later"),
        str(tmp_path / "dir") + "/.." * 64,
        str(tmp_path / "made-later") + "/.." * 64,
        str(tmp_path) + "/",
        # Above the test's directory, where its cache_home() lies too
        str(tmp_path.parent),
        str(tmp_path.parent.parent),
        "hostroot",
        "relative/root",
        "",
    ]
    builders = (lambda root: fakes.make_env(tmp_path, root=root), fakes.SysfsBuilder)
    with monkeypatch.context() as patch:
        for name in ("chmod", "mkdir", "makedirs"):
            patch.setattr(os, name, refusing(name))
        for root in roots:
            for build in builders:
                with fakes.expect_violations("HostAccessForbidden"):
                    with pytest.raises(hostrun.HostAccessForbidden, match="fake root"):
                        build(root)
    assert not touched
    # A directory of the test is fine, and so are its own directory and a
    # sibling whose name merely starts like a directory above it
    assert fakes.SysfsBuilder(tmp_path / "fine").root == str(tmp_path / "fine")
    assert fakes.fake_root(tmp_path) == str(tmp_path)
    assert fakes.fake_root(fakes.cache_home(tmp_path)) == fakes.cache_home(tmp_path)
    # Each nested block has its own directory, the outer one comes back
    active = getattr(fakes, "_ACTIVE")
    assert active["tmp_path"] == str(tmp_path)
    with fakes.isolated(tmp_path / "dir"):
        assert active["tmp_path"] == str(tmp_path / "dir")
        with fakes.expect_violations("HostAccessForbidden"):
            with pytest.raises(hostrun.HostAccessForbidden, match="above the directory"):
                fakes.fake_root(tmp_path)
    assert active["tmp_path"] == str(tmp_path)
    assert fakes.fake_root(tmp_path) == str(tmp_path)
    assert os.path.isdir(tmp_path / "fine")


def test_bluevm_fakes_check_violations():
    fakes.check_violations()
    with fakes.expect_violations("probe"):
        fakes.record_violation("probe", "a harness rule was broken")
        with pytest.raises(AssertionError, match="probe: a harness rule was broken"):
            fakes.check_violations()
        # Only the entries from ``start`` on count
        fakes.check_violations(start=1)
    fakes.check_violations()


def test_bluevm_fakes_isolation_teardown(tmp_path):
    # The teardown checks of the fixture, through a nested isolated()
    active = getattr(fakes, "_ACTIVE")
    outer = active["patch"]
    assert outer is not None
    # A violation recorded inside fails at the end, also when it was caught
    with fakes.expect_violations("probe"):
        with pytest.raises(AssertionError, match="harness violations:\nprobe: caught"):
            with fakes.isolated(tmp_path):
                assert active["patch"] not in (None, outer)
                try:
                    fakes.record_violation("probe", "caught")
                    raise RuntimeError("caught")
                except RuntimeError:
                    pass
    assert active["patch"] is outer
    # Entries from before the block are not its own
    with fakes.expect_violations("before"):
        fakes.record_violation("before", "outside")
        with fakes.isolated(tmp_path):
            pass
    # A changed cwd, umask or signal handler fails
    cwd = os.getcwd()
    with pytest.raises(AssertionError, match="the cwd changed to %s$" % re.escape(str(tmp_path))):
        with fakes.isolated(tmp_path):
            os.chdir(tmp_path)
    os.chdir(cwd)
    mask = os.umask(0o022)
    os.umask(mask)
    with pytest.raises(AssertionError, match="the umask changed to 0077$"):
        with fakes.isolated(tmp_path):
            os.umask(0o077)
    os.umask(mask)
    for signum in fakes.WATCHED_SIGNALS:
        handler = signal.getsignal(signum)
        name = signal.Signals(signum).name
        with pytest.raises(AssertionError, match="the handler of %s changed$" % name):
            with fakes.isolated(tmp_path):
                signal.signal(signum, lambda *_args: None)
        signal.signal(signum, handler)
    # Nothing is left patched by the nested blocks
    with fakes.expect_violations("spawn"):
        with pytest.raises(AssertionError, match="refusing to start"):
            subprocess.run(["/bin/true"], check=False)
    assert active["patch"] is outer


_ISOLATION_VARIABLES = ("VIRTINST_TEST_SUITE", "XDG_CACHE_HOME")


def test_bluevm_fakes_isolation_environment(tmp_path):
    # The value of tests/__init__.py, and a cache directory of this test
    assert os.environ["VIRTINST_TEST_SUITE"] == "1"
    assert xmlutil.in_testsuite()
    cache = os.environ["XDG_CACHE_HOME"]
    assert cache == fakes.cache_home(tmp_path)
    # A sibling of tmp_path, named after it with a "-" that pytest's
    # directory names never have, and not created up front
    top = os.fspath(tmp_path)
    assert os.path.dirname(cache) == os.path.dirname(top)
    assert os.path.basename(cache).startswith(tmp_path.name + "-")
    assert not os.path.exists(cache)
    assert fakes.cache_home(top + "/") == cache
    # virt-install's per-user directory (cli.setupLogging) lies inside it
    assert VirtinstConnection.get_app_cache_dir() == os.path.join(cache, "virt-manager")
    # Outside tmp_path, so outside every fake root that make_env() and
    # SysfsBuilder build there; neither creates it
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(tmp_path / "other")
    for root in (top, env.root, builder.root):
        assert os.path.commonpath([cache, root]) != root, root
    assert not os.path.exists(cache)


def test_bluevm_fakes_isolation_environment_restored(tmp_path, monkeypatch):
    # isolated() sets both variables also when they were removed or set to
    # something else before (tests/test_urls.py removes VIRTINST_TEST_SUITE
    # at import), and its MonkeyPatch restores them at the end
    outer = tuple(os.environ[name] for name in _ISOLATION_VARIABLES)
    inner = tmp_path / "inner"
    for before in ((None, str(tmp_path / "elsewhere")), ("yes", None)):
        with monkeypatch.context() as patch:
            for name, value in zip(_ISOLATION_VARIABLES, before):
                if value is None:
                    patch.delenv(name)
                else:
                    patch.setenv(name, value)
            with fakes.isolated(inner):
                assert os.environ["VIRTINST_TEST_SUITE"] == "1"
                assert os.environ["XDG_CACHE_HOME"] == fakes.cache_home(inner)
            assert tuple(os.environ.get(name) for name in _ISOLATION_VARIABLES) == before
            # Also when the body raises, as a failing test does
            with pytest.raises(RuntimeError, match="^left early$"):
                with fakes.isolated(inner):
                    assert os.environ["XDG_CACHE_HOME"] == fakes.cache_home(inner)
                    raise RuntimeError("left early")
            assert tuple(os.environ.get(name) for name in _ISOLATION_VARIABLES) == before
    assert tuple(os.environ[name] for name in _ISOLATION_VARIABLES) == outer


def test_bluevm_fakes_isolation_suite_removed_before(tmp_path, monkeypatch):
    # As after tests/test_urls.py: VIRTINST_TEST_SUITE was gone before the
    # test began. An unprivileged "check" inside isolated() still runs in
    # test-suite mode and writes no log at all.
    inner = tmp_path / "inner"
    connect = fakes.reference_connect()
    env, _builder = _reference_env(inner, fresh=False, euid=1000, connect=connect)
    monkeypatch.delenv("VIRTINST_TEST_SUITE")
    with fakes.isolated(inner):
        # Checked before the run, so a broken isolated() writes nothing
        assert os.environ["VIRTINST_TEST_SUITE"] == "1"
        assert os.environ["XDG_CACHE_HOME"] == fakes.cache_home(inner)
        assert hostcli.main(["check"], env=env) == hostcli.EXIT_OK
    assert "VIRTINST_TEST_SUITE" not in os.environ
    assert not os.path.exists(fakes.cache_home(inner))
    assert not os.path.exists(fakes.cache_home(tmp_path))


def test_bluevm_fakes_isolation_cache_log(tmp_path, monkeypatch):
    # A test that removes VIRTINST_TEST_SUITE on purpose: an unprivileged
    # "check" logs like virt-install outside the test suite, but only below
    # this test's cache directory, never in the real home
    cache = os.environ["XDG_CACHE_HOME"]
    logdir = VirtinstConnection.get_app_cache_dir()
    # Checked before anything can write
    assert cache == fakes.cache_home(tmp_path)
    assert os.path.dirname(cache) == os.path.dirname(os.fspath(tmp_path))
    assert logdir == os.path.join(cache, "virt-manager")
    connect = fakes.reference_connect()
    env, _builder = _reference_env(tmp_path, fresh=False, euid=1000, connect=connect)
    before = fakes.tree_snapshot(tmp_path)
    monkeypatch.delenv("VIRTINST_TEST_SUITE")
    assert hostcli.main(["check"], env=env) == hostcli.EXIT_OK
    with open(os.path.join(logdir, "bluevm-host.log"), encoding="utf-8") as f:
        assert "bluevm-host check, euid 1000" in f.read()
    # The log and nothing else; nothing below tmp_path changed
    found = [(path, sorted(dirs), sorted(files)) for path, dirs, files in os.walk(cache)]
    assert found == [(cache, ["virt-manager"], []), (logdir, [], ["bluevm-host.log"])]
    assert fakes.tree_snapshot(tmp_path) == before


def test_bluevm_fakes_expect_violations():
    with fakes.expect_violations("b"), fakes.expect_violations("a"):
        fakes.record_violation("a", "before")
        with fakes.expect_violations("a"):
            fakes.record_violation("b", "other kind")
            fakes.record_violation("a", "inside")
        # Only the entries of its kind from inside its block are gone
        assert [(item.kind, item.detail) for item in fakes.violations()] == [
            ("a", "before"),
            ("b", "other kind"),
        ]
    assert not fakes.violations()
    with fakes.expect_violations("d"):
        with pytest.raises(AssertionError, match="expected a c violation"):
            with fakes.expect_violations("c"):
                fakes.record_violation("d", "not c")
        # The other kind stays recorded
        assert [item.kind for item in fakes.violations()] == ["d"]
    assert not fakes.violations()


def test_bluevm_fakes_watch_hook_namespace():
    class HookTripwire(RuntimeError):
        pass

    namespace = {"HookTripwire": HookTripwire}
    assert fakes.watch_hook_namespace(namespace) is namespace
    with fakes.expect_violations("HookTripwire"):
        try:
            raise HookTripwire("the hook copy touched the host")
        except RuntimeError:
            pass
    assert not fakes.violations()
