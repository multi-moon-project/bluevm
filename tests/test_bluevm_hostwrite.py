# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/hostwrite.py: the path allowlist, the atomic
write with a fault at every point, directories, labels and the checks of
every path component (section 5.2 of docs/rancangan/FASE4-BLUEVM-HOST.md).
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison

import contextlib
import errno
import hashlib
import logging
import os
import signal
import stat
import threading
import types

import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst import log
from virtinst.bluevm import hostrun, hostwrite, txn
from virtinst.bluevm.hostwrite import FileState, HostWriteError

VFIO = "/etc/modprobe.d/bluevm-vfio.conf"
HOOKS = "/etc/libvirt/hooks"
QEMU_D = HOOKS + "/qemu.d"
HOOK = QEMU_D + "/bluevm"
IMAGE = "/boot/initramfs-6.18.1-300.fc45.x86_64.img"
TMPFILES = "/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf"
SHM = "/dev/shm/looking-glass"
TXDIR = "/var/lib/bluevm/transactions/20261221T101500Z-test-files-0001"
BACKUP = TXDIR + "/backup/0-0.bin"

OLD = b"old content\n"
NEW = b"new content\n"

# Every fault point of an atomic write on a labelled path, in order
POINTS = (
    "open-parent",
    "st-dev",
    "create-temp",
    "write",
    "fsync",
    "chown",
    "chmod",
    "rename",
    "fsync-dir",
    "label",
    "verify",
)
# From here on the new file is in place
RENAMED = ("fsync-dir", "freeze", "thaw", "thawed", "label", "verify")
# A write below /boot ends on a file system without anything in its journal
BOOT_POINTS = POINTS[:-2] + ("freeze", "thaw", "thawed") + POINTS[-2:]
PATH_POINTS = [(path, point) for path in (VFIO, HOOK) for point in POINTS]
PATH_POINTS += [(IMAGE, point) for point in BOOT_POINTS]
ENTRIES = "/boot/loader/entries"
FakeFilesystems = fakes.FakeFilesystems


def _env(tmp_path, selinux="enforcing", **kwargs):
    """(env, builder): the directories that bluevm-host writes to, with restorecon"""
    build = fakes.SysfsBuilder(tmp_path / "root")
    # An empty code directory: make_env() need not copy the code
    build.mkdir(fakes.CODE_DIR)
    for path in ("/etc/modprobe.d", "/etc/dracut.conf.d", "/etc/kernel", "/boot", QEMU_D):
        build.mkdir(path)
    build.mkdir("/etc/libvirt", 0o700)
    for path in ("/var/lib/bluevm", "/run/bluevm"):
        build.mkdir(path)
    for path in (os.path.dirname(TXDIR), TXDIR, os.path.dirname(BACKUP)):
        build.mkdir(path, 0o700)
    build.tool("restorecon")
    if selinux != "disabled":
        build.selinux(selinux)
    env = fakes.make_env(tmp_path, **kwargs)
    env.active_step = "a step"
    return env, build


def _read(build, hostpath):
    with open(build.local(hostpath), "rb") as f:
        return f.read()


def _names(build, hostpath):
    return sorted(os.listdir(build.local(hostpath)))


def _mode(build, hostpath):
    return stat.S_IMODE(os.lstat(build.local(hostpath)).st_mode)


def _temp_files(root):
    found = []
    for dirpath, _dirs, names in os.walk(root):
        found += [os.path.join(dirpath, name) for name in names if name.startswith(".bluevm-")]
    return found


@contextlib.contextmanager
def _refused(reason, hostpath=None):
    """The block must raise HostWriteError with this reason"""
    with pytest.raises(HostWriteError) as caught:
        yield caught
    assert caught.value.reason == reason, caught.value
    if hostpath is not None:
        assert caught.value.hostpath == hostpath
    assert str(caught.value)


@contextlib.contextmanager
def _umask(mask):
    saved = os.umask(mask)
    try:
        yield
    finally:
        os.umask(saved)


###############
# Path checks #
###############


@pytest.mark.parametrize(
    ("path", "wanted"),
    [
        (VFIO, {"write", "remove"}),
        ("/etc/modprobe.d//./bluevm-vfio.conf", {"write", "remove"}),
        ("/etc/modprobe.d/x/../bluevm-vfio.conf", {"write", "remove"}),
        ("/etc/dracut.conf.d/bluevm-vfio.conf", {"write", "remove"}),
        ("/etc/modprobe.d/other.conf", set()),
        ("/etc/modprobe.d/sub/bluevm-vfio.conf", set()),
        ("/etc/modprobe.d", set()),
        ("/etc/modprobe.d/.bluevm-bluevm-vfio.conf.00000001.tmp", {"remove"}),
        ("/etc/modprobe.d/.bluevm-other.conf.00000001.tmp", set()),
        ("/etc/dracut.conf.d/.bluevm-bluevm-vfio.conf.00000001.tmp", {"remove"}),
        (HOOKS, {"mkdir", "rmdir"}),
        (QEMU_D, {"mkdir", "rmdir"}),
        (HOOK, {"write", "remove"}),
        (QEMU_D + "/other", set()),
        (QEMU_D + "/.bluevm-bluevm.00000001.tmp", {"remove"}),
        (HOOKS + "/.bluevm-bluevm.00000001.tmp", {"remove"}),
        (HOOKS + "/qemu", set()),
        ("/etc/kernel/cmdline", {"remove"}),
        ("/etc/default/grub", set()),
        (IMAGE, {"write", "remove"}),
        (IMAGE + ".tmp", {"remove"}),
        ("/boot/.bluevm-initramfs-1.img.00000001.tmp", {"remove"}),
        ("/boot/x/initramfs-1.img", set()),
        ("/boot/vmlinuz-1", set()),
        ("/var/lib/bluevm", {"mkdir"}),
        ("/var/lib/bluevm/journal.json", {"write", "remove", "mkdir", "rmdir"}),
        (BACKUP, {"write", "remove", "mkdir", "rmdir"}),
        ("/var/lib/bluevmx", set()),
        ("/run/bluevm", {"mkdir"}),
        ("/run/bluevm/setup.lock", {"write", "remove", "mkdir"}),
        ("/usr/local/lib", set()),
        ("/usr/local/lib/tmpfiles.d", {"mkdir", "rmdir"}),
        (TMPFILES, {"write", "remove"}),
        ("/usr/local/lib/tmpfiles.d/other.conf", set()),
        ("/usr/local/lib/tmpfiles.d/.bluevm-bluevm-looking-glass.conf.00000001.tmp", {"remove"}),
        ("/etc/tmpfiles.d/bluevm-looking-glass.conf", set()),
        ("/usr/lib/tmpfiles.d/bluevm-looking-glass.conf", set()),
        ("/dev/shm", set()),
        (SHM, {"make-shared-memory", "remove-shared-memory"}),
        (SHM + "/x", set()),
        ("/dev/shm/other", set()),
        ("/", set()),
        ("//etc/modprobe.d/bluevm-vfio.conf", {"write", "remove"}),
    ],
)
def test_bluevm_hostwrite_allowed_operations(path, wanted):
    assert hostwrite.allowed_operations(path) == wanted


def test_bluevm_hostwrite_allowlist_is_fixed():
    # Each entry was reviewed; a new one needs a look at section 5.2 first
    assert len(hostwrite.WRITE_ALLOWLIST) == 21
    special = {"make-shared-memory", "remove-shared-memory"}
    for pattern, operations in hostwrite.WRITE_ALLOWLIST:
        assert pattern == hostwrite.normalize(pattern)
        # The two methods for one path in a directory where everybody may
        # make files, and no other operation there
        if operations & special or pattern.startswith("/dev"):
            assert (pattern, operations) == (SHM, special)
        else:
            assert operations <= {"write", "remove", "mkdir", "rmdir"}
        assert "**" not in pattern[:-2]
        # Only the store may hold names that blueVM did not choose
        assert not pattern.endswith("**") or hostwrite.is_store_path(pattern)


@pytest.mark.parametrize("path", ["etc/x", "", None, 5, "/etc/\0x", "../etc", b"/etc"])
def test_bluevm_hostwrite_normalize_refused(path):
    with _refused("not-allowed"):
        hostwrite.normalize(path)


@pytest.mark.parametrize(
    ("path", "wanted"),
    [
        ("/var/lib/bluevm", True),
        ("/var/lib/bluevm/transactions/x", True),
        ("/run/bluevm/setup.lock", True),
        ("/var/lib/bluevm/../x", False),
        ("/var/lib/bluevm-other", False),
        ("/run", False),
        (VFIO, False),
    ],
)
def test_bluevm_hostwrite_is_store_path(path, wanted):
    assert hostwrite.is_store_path(path) is wanted


################
# atomic_write #
################


@pytest.mark.parametrize("mask", [0o077, 0o002])
def test_bluevm_hostwrite_create_and_replace(tmp_path, mask):
    env, build = _env(tmp_path)
    with _umask(mask):
        state = env.writer.atomic_write(VFIO, NEW, 0o644)
        assert _read(build, VFIO) == NEW
        assert _mode(build, VFIO) == 0o644
        assert state.key() == (
            True,
            "file",
            hashlib.sha256(NEW).hexdigest(),
            0o644,
            os.getuid(),
            os.getgid(),
        )
        assert state.size == len(NEW)
        assert state.context == "system_u:object_r:modules_conf_t:s0"
        assert env.writer.state(VFIO).same_as(state)
        # Replacing gives the new mode too, and works for a read-only file
        env.writer.atomic_write(VFIO, OLD, 0o444)
        assert (_read(build, VFIO), _mode(build, VFIO)) == (OLD, 0o444)
        env.writer.atomic_write(VFIO, b"", 0o600)
        assert (_read(build, VFIO), _mode(build, VFIO)) == (b"", 0o600)
    assert _names(build, "/etc/modprobe.d") == ["bluevm-vfio.conf"]


def test_bluevm_hostwrite_owner(tmp_path, monkeypatch):
    # The earlier owner of a restored file, by default the trusted one. The
    # test user cannot give files away, so only the call is checked.
    env, _build = _env(tmp_path)
    calls = []
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)))
    me = (os.getuid(), os.getgid())
    env.writer.atomic_write(VFIO, NEW, 0o644)
    with _refused("verify", VFIO):
        env.writer.atomic_write(VFIO, NEW, 0o644, owner=(4242, 4343))
    assert calls == [me, (4242, 4343)]


def test_bluevm_hostwrite_not_allowed(tmp_path):
    env, build = _env(tmp_path)
    build.write("/etc/kernel/cmdline", "quiet\n")
    before = fakes.tree_snapshot(env.root)
    for path in (
        "/etc/passwd",
        "/etc/kernel/cmdline",
        "/boot/x/initramfs-1.img",
        "/etc/modprobe.d/sub/bluevm-vfio.conf",
        QEMU_D + "/.bluevm-bluevm.00000001.tmp",
        QEMU_D,
        "/var/lib/bluevm",
    ):
        with _refused("not-allowed", path):
            env.writer.atomic_write(path, NEW, 0o644)
        with _refused("not-allowed", path):
            env.writer.atomic_copy_in(BACKUP, path, 0o644)
    for path in ("/etc/passwd", "/etc", "/etc/modprobe.d", "/etc/libvirt", "/var/lib/bluevm"):
        with _refused("not-allowed"):
            env.writer.remove(path)
        with _refused("not-allowed"):
            env.writer.remove_dir_if_empty(path)
    for path in ("/etc/modprobe.d", "/etc/libvirt", "/boot/loader", VFIO):
        with _refused("not-allowed"):
            env.writer.make_dir(path, 0o755)
    # A backup never leaves the store
    for path in ("/etc/x", VFIO, "/tmp/backup"):
        with _refused("not-allowed"):
            env.writer.copy_out("/etc/kernel/cmdline", path)
    assert fakes.tree_snapshot(env.root) == before


def _everything_refused(env, reason):
    """Every operation on VFIO is refused with ``reason`` and changes nothing"""
    before = fakes.tree_snapshot(env.root)
    for change in (
        lambda: env.writer.atomic_write(VFIO, NEW, 0o644),
        lambda: env.writer.atomic_copy_in(BACKUP, VFIO, 0o644),
        lambda: env.writer.remove(VFIO),
        lambda: env.writer.state(VFIO),
        lambda: env.writer.read(VFIO),
        lambda: env.writer.remove_temp_files(VFIO),
    ):
        with _refused(reason):
            change()
    assert fakes.tree_snapshot(env.root) == before


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o1777, 0o770])
def test_bluevm_hostwrite_writable_parent(tmp_path, mode):
    # The group and the other write bit are each enough (T-19)
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)
    build.write(BACKUP, OLD, 0o600)
    build.mkdir("/etc/modprobe.d", mode)
    _everything_refused(env, "unsafe-path")
    build.mkdir("/etc/modprobe.d")
    # Also for a directory further up
    build.mkdir("/etc", mode)
    _everything_refused(env, "unsafe-path")


def test_bluevm_hostwrite_symlinked_parent(tmp_path):
    env, build = _env(tmp_path)
    build.write("/srv/real/bluevm-vfio.conf", OLD)
    build.write(BACKUP, OLD, 0o600)
    os.rmdir(build.local("/etc/modprobe.d"))
    build.symlink("/etc/modprobe.d", "/srv/real")
    _everything_refused(env, "unsafe-path")
    assert _names(build, "/srv/real") == ["bluevm-vfio.conf"]
    # A file in the place of a directory
    os.unlink(build.local("/etc/modprobe.d"))
    build.write("/etc/modprobe.d", "not a directory\n")
    _everything_refused(env, "unsafe-path")


def test_bluevm_hostwrite_wrong_owner(tmp_path):
    # Without SELinux, because restorecon itself would not be trusted
    env, build = _env(tmp_path, selinux="disabled")
    build.write(VFIO, OLD)
    build.write(BACKUP, OLD, 0o600)
    env.trusted_uid += 1
    _everything_refused(env, "unsafe-path")


def test_bluevm_hostwrite_symlinked_target(tmp_path):
    env, build = _env(tmp_path)
    build.write("/srv/victim", OLD)
    build.symlink(VFIO, "/srv/victim")
    with _refused("unsafe-path", VFIO):
        env.writer.atomic_write(VFIO, NEW, 0o644)
    with _refused("unsafe-path", VFIO):
        env.writer.read(VFIO)
    with _refused("unsafe-path", VFIO):
        env.writer.copy_out(VFIO, BACKUP)
    assert _read(build, "/srv/victim") == OLD
    assert _temp_files(env.root) == []
    assert env.writer.state(VFIO).ftype == "symlink"
    # remove() takes the symlink away, never its target
    env.writer.remove(VFIO)
    assert not os.path.lexists(build.local(VFIO))
    assert _read(build, "/srv/victim") == OLD


def test_bluevm_hostwrite_other_target_types(tmp_path):
    env, build = _env(tmp_path)
    build.mkdir(VFIO)
    assert env.writer.state(VFIO).ftype == "dir"
    for change in (
        lambda: env.writer.atomic_write(VFIO, NEW, 0o644),
        lambda: env.writer.read(VFIO),
        lambda: env.writer.remove(VFIO),
    ):
        with _refused("unsafe-path", VFIO):
            change()
    os.rmdir(build.local(VFIO))
    # A FIFO must not block the reader
    os.mkfifo(build.local(VFIO), 0o644)
    state = env.writer.state(VFIO)
    assert (state.exists, state.ftype, state.sha256) == (True, "other", None)
    with _refused("unsafe-path", VFIO):
        env.writer.read(VFIO)
    with _refused("unsafe-path", VFIO):
        env.writer.atomic_write(VFIO, NEW, 0o644)


def test_bluevm_hostwrite_other_filesystem(tmp_path, monkeypatch):
    env, build = _env(tmp_path)
    build.write(HOOK, OLD, 0o755)
    hooks = os.stat(build.local(HOOKS)).st_ino

    def fstat(fd):
        st = os.fstat(fd)
        return types.SimpleNamespace(st_dev=st.st_dev + (st.st_ino == hooks))

    monkeypatch.setattr(env.writer, "_fstat", fstat)
    with _refused("other-filesystem", HOOK):
        env.writer.atomic_write(HOOK, NEW, 0o755)
    assert _read(build, HOOK) == OLD
    assert _temp_files(env.root) == []
    # A target that is staged next to itself has only one directory
    env.writer.atomic_write(VFIO, NEW, 0o644)


def test_bluevm_hostwrite_missing_parent(tmp_path):
    env, build = _env(tmp_path)
    os.rmdir(build.local("/etc/modprobe.d"))
    assert env.writer.state(VFIO).exists is False
    assert env.writer.remove_temp_files(VFIO) == []
    for change in (
        lambda: env.writer.atomic_write(VFIO, NEW, 0o644),
        lambda: env.writer.read(VFIO),
        lambda: env.writer.remove(VFIO),
        lambda: env.writer.list_dir("/etc/modprobe.d"),
    ):
        with _refused("missing", "/etc/modprobe.d") as caught:
            change()
        assert caught.value.errno == errno.ENOENT


#############
# Step rule #
#############


def test_bluevm_hostwrite_step_rule(tmp_path):
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)
    env.active_step = None
    before = fakes.tree_snapshot(env.root)
    for change in (
        lambda: env.writer.atomic_write(VFIO, NEW, 0o644),
        lambda: env.writer.atomic_copy_in(BACKUP, VFIO, 0o644),
        lambda: env.writer.remove(VFIO),
        lambda: env.writer.remove_temp_files(VFIO),
        lambda: env.writer.make_dir(QEMU_D, 0o755),
        lambda: env.writer.remove_dir_if_empty(QEMU_D),
    ):
        with pytest.raises(hostrun.HostChangeOutsideStep):
            change()
    assert fakes.tree_snapshot(env.root) == before
    # The store is bookkeeping: no step, and never a label
    env.writer.atomic_write(BACKUP, NEW, 0o600)
    env.writer.copy_out(VFIO, TXDIR + "/backup/0-1.bin")
    env.writer.make_dir("/run/bluevm/hugepages", 0o700)
    env.writer.remove(BACKUP)
    assert env.writer.remove_dir_if_empty("/var/lib/bluevm/transactions/x") is True
    assert env.runner.calls == []


################
# Fault points #
################


def _change(env, path, copy):
    """Write NEW to ``path``, from memory or from a store file"""
    if copy:
        return env.writer.atomic_copy_in(BACKUP, path, 0o755)
    return env.writer.atomic_write(path, NEW, 0o755)


def test_bluevm_hostwrite_fault_points(tmp_path):
    # Every write passes the points of the design, each with its target
    env, build = _env(tmp_path)
    build.write(BACKUP, NEW, 0o600)
    for selinux in ("enforcing", "disabled"):
        build.selinux(selinux)
        for copy in (False, True):
            env.faults.record = True
            env.faults.passed.clear()
            _change(env, HOOK, copy)
            passed = [item for item in env.faults.passed if not item["point"].startswith("runner")]
            wanted = [name for name in POINTS if selinux == "enforcing" or name != "label"]
            assert [item["point"] for item in passed] == wanted
            assert {item["path"] for item in passed} == {HOOK}
            assert {item["active_step"] for item in passed} == {"a step"}


def _in_the_way(build):
    """Another writer's temp file, which nothing here may touch"""
    other = "/etc/modprobe.d/.bluevm-other.conf.00000001.tmp"
    build.write(other, "someone else's\n")
    return build.local(other)


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize(("path", "point"), PATH_POINTS)
def test_bluevm_hostwrite_fault(tmp_path, path, point, copy):
    # An exception at any point: no temp file, and either the old file or
    # the new one, which the undo of the step replaces by the old one
    env, build = _env(tmp_path)
    build.write(path, OLD, 0o600)
    other = _in_the_way(build)
    step = txn.FileStep(path, NEW, 0o755)
    txn.Transaction(txn.TxStore(env), {"txid": os.path.basename(TXDIR)}, [step])
    step.snapshot(env, TXDIR)
    build.write(BACKUP, NEW, 0o600)
    env.faults.at(point, path=path)
    with pytest.raises(fakes.FaultInjected):
        _change(env, path, copy)
    assert _temp_files(env.root) == [other]
    done = point in RENAMED
    assert _read(build, path) == (NEW if done else OLD)
    assert _mode(build, path) == (0o755 if done else 0o600)
    assert env.filesystems.frozen == set()
    build.write(BACKUP, OLD, 0o600)
    step.undo(env, TXDIR)
    assert step.verify_undone(env) == []
    assert (_read(build, path), _mode(build, path)) == (OLD, 0o600)
    assert _temp_files(env.root) == [other]


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize(("path", "point"), PATH_POINTS)
def test_bluevm_hostwrite_crash(tmp_path, path, point, copy):
    # A crash at any point: the undo in the frozen copy gives the old file
    # and removes the temp file that the crash left
    env, build = _env(tmp_path)
    build.write(path, OLD, 0o600)
    step = txn.FileStep(path, NEW, 0o755)
    txn.Transaction(txn.TxStore(env), {"txid": os.path.basename(TXDIR)}, [step])
    step.snapshot(env, TXDIR)
    build.write(BACKUP, NEW, 0o600)
    env.faults.at(point, path=path, crash=True)
    with pytest.raises(fakes.SimulatedCrash):
        _change(env, path, copy)
    frozen = fakes.recover(env.faults.frozen)
    frozen.active_step = "a step"
    there = fakes.SysfsBuilder(frozen.root)
    names = [os.path.relpath(name, frozen.root) for name in _temp_files(frozen.root)]
    has_temp = point in ("write", "fsync", "chown", "chmod", "rename")
    assert len(names) == has_temp
    # libvirt runs what is in qemu.d: a temp file is never there
    assert [name for name in names if "qemu.d" in name] == []
    assert _read(there, path) == (NEW if point in RENAMED else OLD)
    there.write(BACKUP, OLD, 0o600)
    step.undo(frozen, TXDIR)
    assert step.verify_undone(frozen) == []
    assert _temp_files(frozen.root) == []
    assert (_read(there, path), _mode(there, path)) == (OLD, 0o600)


class _LookingPlan(fakes.FaultPlan):
    """A FaultPlan that lists qemu.d at every point"""

    def __init__(self, build):
        super().__init__(record=True)
        self.build = build
        self.seen = []

    def hit(self, point, path, env):
        self.seen.append((point, _names(self.build, QEMU_D)))
        super().hit(point, path, env)


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_bluevm_hostwrite_staging(tmp_path, copy, exists):
    # A hook is made in the directory above, so qemu.d holds nothing but
    # the final file at any moment (SEC-13)
    env, build = _env(tmp_path)
    build.write(BACKUP, NEW, 0o600)
    if exists:
        build.write(HOOK, OLD, 0o755)
    env.faults = plan = _LookingPlan(build)
    _change(env, HOOK, copy)
    points = [point for point, _seen in plan.seen if not point.startswith("runner")]
    assert points == list(POINTS)
    for point, names in plan.seen:
        there = exists or point in RENAMED or point.startswith("runner")
        assert names == (["bluevm"] if there else []), point
    assert _names(build, HOOKS) == ["qemu.d"]
    assert hostwrite.staging_dir(HOOK) == HOOKS
    assert hostwrite.staging_dir(VFIO) == "/etc/modprobe.d"


def test_bluevm_hostwrite_injected_faults(tmp_path):
    # HostWriter takes its own plan too, and then not the one of its env
    env, build = _env(tmp_path)
    plan = fakes.FaultPlan().at("rename")
    writer = hostwrite.HostWriter(env, faults=plan)
    with pytest.raises(fakes.FaultInjected):
        writer.atomic_write(VFIO, NEW, 0o644)
    env.writer.atomic_write(VFIO, OLD, 0o644)
    assert _read(build, VFIO) == OLD


@pytest.mark.parametrize("function", ["write", "fsync", "fchown", "fchmod", "replace"])
def test_bluevm_hostwrite_system_errors(tmp_path, monkeypatch, function):
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(os, function, full)
    with _refused("io", VFIO) as caught:
        env.writer.atomic_write(VFIO, NEW, 0o644)
    monkeypatch.undo()
    assert caught.value.errno == errno.ENOSPC
    assert "No space left on device" in str(caught.value)
    assert (_read(build, VFIO), _temp_files(env.root)) == (OLD, [])


def test_bluevm_hostwrite_short_writes(tmp_path, monkeypatch):
    env, build = _env(tmp_path)
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, bytes(data)[:3]))
    env.writer.atomic_write(VFIO, NEW, 0o644)
    assert _read(build, VFIO) == NEW


def _system_calls(monkeypatch, action):
    """The changes that ``action`` makes, as (name, what fsync() writes to disk)"""
    calls = []

    def record(name):
        original = getattr(os, name)

        def call(*args, **kwargs):
            detail = None
            if name == "fsync":
                detail = os.path.basename(os.readlink("/proc/self/fd/%d" % args[0]))
            calls.append((name, detail))
            return original(*args, **kwargs)

        monkeypatch.setattr(os, name, call)

    for name in ("write", "fsync", "fchown", "fchmod", "replace", "unlink", "mkdir", "rmdir"):
        record(name)
    try:
        action()
    finally:
        monkeypatch.undo()
    return calls


def test_bluevm_hostwrite_durable(tmp_path, monkeypatch):
    # Content, owner and mode are on disk before the rename, and both
    # directories after it
    env, build = _env(tmp_path, selinux="disabled")
    calls = _system_calls(monkeypatch, lambda: env.writer.atomic_write(HOOK, NEW, 0o755))
    assert _read(build, HOOK) == NEW
    temp = ".bluevm-bluevm.00000001.tmp"
    assert calls == [
        ("write", None),
        ("fsync", temp),
        ("fchown", None),
        ("fchmod", None),
        ("fsync", temp),
        ("replace", None),
        ("fsync", "qemu.d"),
        ("fsync", "hooks"),
    ]


def test_bluevm_hostwrite_durable_names(tmp_path, monkeypatch):
    # A new or removed name is on disk before the call returns: the engine
    # changes the host only after the directory of its record is
    env, build = _env(tmp_path, selinux="disabled")
    writer = env.writer
    build.write(VFIO, OLD)
    build.remove(QEMU_D)
    new = [("fchown", None), ("fchmod", None)]
    for action, wanted in (
        (lambda: writer.remove(VFIO), [("unlink", None), ("fsync", "modprobe.d")]),
        (
            lambda: writer.make_dir(QEMU_D, 0o755),
            [("mkdir", None), *new, ("fsync", "qemu.d"), ("fsync", "hooks")],
        ),
        # A store directory that a crash left without its mode
        (
            lambda: writer.make_dir("/run/bluevm", 0o750),
            [("mkdir", None), *new, ("fsync", "bluevm"), ("fsync", "run")],
        ),
        (lambda: writer.remove_dir_if_empty(QEMU_D), [("rmdir", None), ("fsync", "hooks")]),
    ):
        assert _system_calls(monkeypatch, action) == wanted


def test_bluevm_hostwrite_temp_name_taken(tmp_path):
    # Never into a file that is there already, whoever made it
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)
    temp = "/etc/modprobe.d/.bluevm-bluevm-vfio.conf.00000001.tmp"
    build.write(temp, "someone else's\n", 0o666)
    with _refused("io", VFIO) as caught:
        env.writer.atomic_write(VFIO, NEW, 0o644)
    assert caught.value.errno == errno.EEXIST
    assert (_read(build, temp), _mode(build, temp)) == (b"someone else's\n", 0o666)
    assert _read(build, VFIO) == OLD
    # The next name is free
    env.writer.atomic_write(VFIO, NEW, 0o644)
    assert _read(build, VFIO) == NEW


def test_bluevm_hostwrite_verify(tmp_path, monkeypatch):
    # What another program did between the rename and the read-back
    env, build = _env(tmp_path)

    def meddle(change):
        def hit(point, _path, _env):
            if point == "verify":
                change()

        monkeypatch.setattr(env.faults, "hit", hit)

    for change in (
        lambda: build.write(VFIO, OLD),
        lambda: os.chmod(build.local(VFIO), 0o666),
        lambda: os.unlink(build.local(VFIO)),
        lambda: os.chmod(build.local("/etc/modprobe.d"), 0o775),
    ):
        meddle(change)
        with _refused("verify", VFIO):
            env.writer.atomic_write(VFIO, NEW, 0o644)
    os.chmod(build.local("/etc/modprobe.d"), 0o755)

    # Even between the look at the new file and the open: "unsafe-path" for
    # the target would say that nothing was written
    def replaced(*args, **kwargs):
        st = look(*args, **kwargs)
        if stat.S_ISREG(st.st_mode):
            os.unlink(build.local(VFIO))
            os.symlink("/srv", build.local(VFIO))
        return st

    look = os.stat
    meddle(lambda: monkeypatch.setattr(os, "stat", replaced))
    with _refused("verify", VFIO):
        env.writer.atomic_write(VFIO, NEW, 0o644)
    monkeypatch.setattr(os, "stat", look)
    assert os.readlink(build.local(VFIO)) == "/srv"


##########
# Labels #
##########


def test_bluevm_hostwrite_labels(tmp_path):
    env, _build = _env(tmp_path)
    env.writer.atomic_write(VFIO, NEW, 0o644)
    tool = "/usr/bin/restorecon"
    assert env.runner.calls == [[tool, VFIO], [tool, "-n", "-v", VFIO]]
    assert env.labeler.context(VFIO) == "system_u:object_r:modules_conf_t:s0"
    assert env.labeler.check(VFIO)
    # A label that restorecon cannot correct fails the write
    fakes.FakeRestorecon.mislabel(env, HOOK, sticky=True)
    with _refused("label", HOOK):
        env.writer.atomic_write(HOOK, NEW, 0o755)
    # An error of restorecon never counts as a good label
    fakes.FakeRestorecon.fail(env, VFIO)
    with pytest.raises(hostrun.CommandError):
        env.labeler.check(VFIO)
    with pytest.raises(hostrun.CommandError):
        env.writer.atomic_write(VFIO, NEW, 0o644)


def test_bluevm_hostwrite_linked_restorecon(tmp_path):
    # Fedora's restorecon is a link to setfiles, a name that the Runner
    # refuses. It refuses it before the change that needs the label
    env, build = _env(tmp_path)
    build.tool("modprobe")
    runner = env.runner
    for name, program in fakes.TOOL_LINKS.items():
        assert os.readlink(build.local("/usr/bin/" + name)) == program
        runner.authorize([hostrun.resolve_tool(env, name), "x"], mutating=True)
        with pytest.raises(hostrun.ToolMissing, match="not an allowed tool"):
            runner.authorize(["/usr/bin/" + program, "x"])
    assert runner.calls == []

    class TargetLabeler(hostwrite.SELinuxLabeler):
        def tool(self):
            return "/usr/bin/setfiles"

    build.write(BACKUP, NEW, 0o600)
    build.write(HOOK, OLD, 0o755)
    env.labeler = TargetLabeler(env)
    before = fakes.tree_snapshot(env.root)
    for change in (
        lambda: env.writer.atomic_write(VFIO, NEW, 0o644),
        lambda: env.writer.atomic_copy_in(BACKUP, HOOK, 0o755),
    ):
        with pytest.raises(hostrun.ToolMissing, match="setfiles: it is not an allowed tool"):
            change()
        assert fakes.tree_snapshot(env.root) == before
    build.remove(HOOK)
    os.rmdir(build.local(QEMU_D))
    before = fakes.tree_snapshot(env.root)
    with pytest.raises(hostrun.ToolMissing, match="setfiles: it is not an allowed tool"):
        env.writer.make_dir(QEMU_D, 0o755)
    assert fakes.tree_snapshot(env.root) == before
    assert runner.calls == []
    # Never for the store, which gets no label here
    env.writer.atomic_write(BACKUP, OLD, 0o600)


# (label before, or None; what "restorecon -n -v" prints, with "%s" for the
# path; label after "restorecon"), all recorded with policycoreutils 3.11
_HOOK_LABEL = "system_u:object_r:virt_hook_t:s0"
_RELABELS = [
    (_HOOK_LABEL, "", _HOOK_LABEL),
    ("unconfined_u:object_r:virt_hook_t:s0", "", "unconfined_u:object_r:virt_hook_t:s0"),
    (
        "system_u:object_r:tmp_t:s0",
        "Would relabel %s from system_u:object_r:tmp_t:s0 to system_u:object_r:virt_hook_t:s0\n",
        _HOOK_LABEL,
    ),
    (
        "unconfined_u:object_r:etc_t:s0",
        "Would relabel %s from unconfined_u:object_r:etc_t:s0 to "
        "unconfined_u:object_r:virt_hook_t:s0\n",
        "unconfined_u:object_r:virt_hook_t:s0",
    ),
    (
        "system_u:object_r:container_file_t:s0",
        "%s not reset as customized by admin to system_u:object_r:container_file_t:s0\n",
        "system_u:object_r:container_file_t:s0",
    ),
    (
        "system_u:object_r:virt_content_t:s0",
        "%s not reset as customized by admin to system_u:object_r:virt_content_t:s0\n",
        "system_u:object_r:virt_content_t:s0",
    ),
]


@pytest.mark.parametrize(("label", "output", "after"), _RELABELS)
def test_bluevm_hostwrite_fake_restorecon(tmp_path, label, output, after):
    env, build = _env(tmp_path)
    build.write(HOOK, OLD, 0o755)
    fakes.FakeRestorecon.mislabel(env, HOOK, label=label)
    tool = "/usr/bin/restorecon"
    before = fakes.tree_snapshot(env.root)
    result = env.runner.run([tool, "-n", "-v", HOOK])
    text = output.replace("%s", HOOK)
    assert (result.returncode, result.stdout, result.stderr) == (0, text, "")
    assert env.labeler.check(HOOK) is (not output)
    assert fakes.tree_snapshot(env.root) == before
    result = env.runner.run([tool, HOOK], mutating=True)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert env.labeler.context(HOOK) == after


@pytest.mark.parametrize("options", [[], ["-n", "-v"]])
def test_bluevm_hostwrite_fake_restorecon_missing(tmp_path, options):
    # Also recorded: argv[0] is the name in the message
    env, _build = _env(tmp_path)
    for tool in ("/usr/bin/restorecon", "restorecon"):
        for path, text in (
            (QEMU_D + "/missing", "open(%s) failed: No such file or directory"),
            (
                "/etc/no-such-directory/missing",
                "SELinux: Could not get canonical path for %s restorecon: "
                "No such file or directory.",
            ),
        ):
            result = fakes.FakeRestorecon(env)([tool, *options, path], None)
            wanted = "%s: %s\n" % (tool, text % path)
            assert (result.returncode, result.stdout, result.stderr) == (255, "", wanted)
    with pytest.raises(hostrun.CommandError, match="status 255"):
        env.labeler.check(QEMU_D + "/missing")


def test_bluevm_hostwrite_label_warning(tmp_path):
    # restorecon that exits 0 but says something did not check the label
    env, _build = _env(tmp_path)

    def warns(argv, _input):
        return fakes.command_result(argv, 0, "", "restorecon: SELinux: Could not get context\n")

    env.runner.handlers["restorecon"] = warns
    assert env.labeler.check(VFIO) is False


def test_bluevm_hostwrite_without_selinux(tmp_path):
    env, build = _env(tmp_path, selinux="disabled")
    build.remove("/usr/bin/restorecon")
    assert env.labeler.enabled() is False
    env.writer.atomic_write(VFIO, NEW, 0o644)
    os.rmdir(build.local(QEMU_D))
    assert env.writer.make_dir(QEMU_D, 0o755)
    assert env.writer.state(VFIO).context is None
    assert env.runner.calls == []


def test_bluevm_hostwrite_no_restorecon(tmp_path):
    # Without the tool a labelled write fails before it changes anything
    env, build = _env(tmp_path)
    build.remove("/usr/bin/restorecon")
    os.rmdir(build.local(QEMU_D))
    before = fakes.tree_snapshot(env.root)
    with pytest.raises(hostrun.ToolMissing):
        env.writer.atomic_write(VFIO, NEW, 0o644)
    with pytest.raises(hostrun.ToolMissing):
        env.writer.make_dir(QEMU_D, 0o755)
    assert fakes.tree_snapshot(env.root) == before
    env.writer.atomic_write(BACKUP, NEW, 0o600)


def test_bluevm_hostwrite_xattr(tmp_path):
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)
    values = {VFIO: b"system_u:object_r:etc_t:s0\0"}
    seen = []

    def getxattr(path, name, follow_symlinks=True):
        seen.append((name, follow_symlinks))
        hostpath = "/" + os.path.relpath(path, env.root)
        if hostpath not in values:
            raise OSError(errno.ENODATA, "none")
        return values[hostpath]

    labeler = hostwrite.SELinuxLabeler(env, getxattr=getxattr)
    assert labeler.context(VFIO) == "system_u:object_r:etc_t:s0"
    assert labeler.context(HOOK) is None
    assert seen == [("security.selinux", False)] * 2


####################
# Reading and hash #
####################


def test_bluevm_hostwrite_state(tmp_path):
    env, build = _env(tmp_path)
    assert env.writer.state(VFIO).to_json() == {"exists": False}
    build.write(VFIO, OLD, 0o640)
    state = env.writer.state(VFIO)
    data = state.to_json()
    assert data == {
        "exists": True,
        "ftype": "file",
        "sha256": hashlib.sha256(OLD).hexdigest(),
        "size": len(OLD),
        "mode": 0o640,
        "uid": os.getuid(),
        "gid": os.getgid(),
        "context": None,
    }
    loaded = FileState.from_json(data)
    assert loaded.same_as(state)
    assert state.same_as(loaded)
    assert loaded.size == len(OLD)
    # The size and the label do not decide whether two states are the same
    data.update(size=1, context="x")
    assert FileState.from_json(data).same_as(state)
    for name, value in (("sha256", "0" * 64), ("mode", 0o644), ("uid", 4242), ("gid", 4242)):
        assert not FileState.from_json(dict(data, **{name: value})).same_as(state), name
    assert not FileState(False).same_as(state)
    assert not state.same_as(None)
    assert FileState.from_json({"exists": False}).same_as(FileState(False))
    assert "file" in repr(state)


@pytest.mark.parametrize(
    "change",
    [
        {"exists": None},
        {"exists": 1},
        {"ftype": "socket"},
        {"ftype": None},
        {"mode": "0644"},
        {"mode": True},
        {"uid": None},
        {"gid": 1.5},
        {"sha256": None},
    ],
)
def test_bluevm_hostwrite_state_invalid(change):
    data = {"exists": True, "ftype": "file", "sha256": "0" * 64, "mode": 1, "uid": 0, "gid": 0}
    assert FileState.from_json(data).exists
    with pytest.raises(ValueError, match="."):
        FileState.from_json(dict(data, **change))
    with pytest.raises(ValueError, match="."):
        FileState.from_json([data])


def test_bluevm_hostwrite_read(tmp_path):
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)
    assert env.writer.read(VFIO) == OLD
    assert env.writer.read(VFIO, limit=len(OLD)) == OLD
    with _refused("too-large", VFIO):
        env.writer.read(VFIO, limit=len(OLD) - 1)
    with _refused("missing", HOOK):
        env.writer.read(HOOK)
    build.write("/etc/modprobe.d/b.conf", "")
    assert env.writer.list_dir("/etc/modprobe.d") == ["b.conf", "bluevm-vfio.conf"]
    # A missing directory above gives its own path
    with _refused("missing", "/srv"):
        env.writer.read("/srv/x/y")


def test_bluevm_hostwrite_untrusted_store_file(tmp_path):
    # The content of a store file counts only when no one else can change it
    env, build = _env(tmp_path)
    build.write(BACKUP, OLD, 0o600)
    assert env.writer.read(BACKUP) == OLD
    for mode in (0o620, 0o602):
        build.write(BACKUP, OLD, mode)
        with _refused("unsafe-path", BACKUP):
            env.writer.read(BACKUP)
        with _refused("unsafe-path", BACKUP):
            env.writer.atomic_copy_in(BACKUP, VFIO, 0o644)
        assert not os.path.lexists(build.local(VFIO))
        # It can still be looked at, and saved for a repair by hand
        assert env.writer.state(BACKUP).mode == mode
        copy = env.writer.copy_out(BACKUP, TXDIR + "/record.json.invalid")
        assert (copy.mode, copy.sha256) == (0o600, hashlib.sha256(OLD).hexdigest())
    # A host file may be readable and writable as its owner wants
    build.write(VFIO, OLD, 0o666)
    assert env.writer.read(VFIO) == OLD


def test_bluevm_hostwrite_unprivileged(tmp_path):
    # What root alone can read is not reported as missing
    env, build = _env(tmp_path, euid=1000)
    build.write(HOOK, OLD, 0o755)
    build.write("/var/lib/bluevm/journal.json", "{}")
    for look in (
        lambda: env.writer.state(HOOK),
        lambda: env.writer.read(HOOK),
        lambda: env.writer.list_dir(HOOKS),
        lambda: env.writer.list_dir("/var/lib/bluevm/transactions"),
        lambda: env.labeler.context(HOOK),
    ):
        with pytest.raises(PermissionError):
            look()
    assert env.writer.read("/var/lib/bluevm/journal.json") == b"{}"


@pytest.mark.parametrize("path", [VFIO, HOOK])
def test_bluevm_hostwrite_copies(tmp_path, path):
    # 3 MiB in both directions, in pieces
    env, build = _env(tmp_path)
    data = bytes(range(256)) * (3 << 12)
    assert len(data) == 3 << 20
    digest = hashlib.sha256(data).hexdigest()
    build.write(path, data, 0o644)
    reads = []
    read = os.read
    os.read = lambda fd, size: reads.append(size) or read(fd, size)
    try:
        saved = env.writer.copy_out(path, BACKUP)
        build.write(path, OLD)
        back = env.writer.atomic_copy_in(BACKUP, path, 0o640)
    finally:
        os.read = read
    assert max(reads) == 1 << 20
    assert (saved.sha256, saved.size, saved.mode) == (digest, len(data), 0o600)
    assert (back.sha256, back.size, back.mode) == (digest, len(data), 0o640)
    assert _read(build, path) == data
    assert _mode(build, BACKUP) == 0o600


def test_bluevm_hostwrite_sync(tmp_path, monkeypatch):
    # A file that another program wrote, and its name, reach the disk
    env, build = _env(tmp_path)
    build.write(IMAGE, OLD, 0o600)
    before = fakes.tree_snapshot(env.root)
    env.faults.record = True
    synced, broken = [], []

    def fsync(fd):
        synced.append(os.path.basename(os.readlink("/proc/self/fd/%d" % fd)))
        if synced[-1] in broken:
            raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "fsync", fsync)
    env.writer.sync(IMAGE)
    names = [os.path.basename(IMAGE), "boot"]
    assert synced == names
    assert [(item["point"], item["path"]) for item in env.faults.passed] == [
        (point, IMAGE) for point in ("open-parent", "fsync", "fsync-dir")
    ]
    for name in names:
        broken[:] = [name]
        with _refused("io", IMAGE) as caught:
            env.writer.sync(IMAGE)
        assert caught.value.errno == errno.EIO
    monkeypatch.undo()
    assert fakes.tree_snapshot(env.root) == before
    # It changes nothing: no active step and no entry in the allowlist
    env.active_step = None
    build.write("/etc/passwd", OLD)
    for path in (IMAGE, "/etc/passwd"):
        env.writer.sync(path)
    with _refused("missing", VFIO):
        env.writer.sync(VFIO)
    build.symlink(VFIO, IMAGE)
    for path in (VFIO, "/boot"):
        with _refused("unsafe-path", path):
            env.writer.sync(path)


##########################
# Freeze and thaw /boot  #
##########################

FROZEN = [("freeze", "/boot"), ("thaw", "/boot")]


def _points(env, action):
    """The fault points that ``action`` passes, without those of commands"""
    env.faults.record = True
    env.faults.passed.clear()
    action()
    passed = [item for item in env.faults.passed if not item["point"].startswith("runner")]
    return [(item["point"], item["path"]) for item in passed]


def _boot_env(tmp_path, **kwargs):
    env, build = _env(tmp_path, **kwargs)
    build.mkdir(ENTRIES, 0o700)
    build.write(IMAGE, OLD, 0o600)
    build.write(BACKUP, NEW, 0o600)
    return env, build


def test_bluevm_hostwrite_boot_points(tmp_path):
    # GRUB does not replay the journal: every image that blueVM puts in
    # place or removes is followed by a freeze, before anything else is
    # written. Nothing outside of /boot is.
    env, build = _boot_env(tmp_path)
    calls = env.filesystems.calls
    for copy in (False, True):
        calls.clear()
        points = _points(env, lambda copy=copy: _change(env, IMAGE, copy))
        assert points == [(point, IMAGE) for point in BOOT_POINTS]
        assert calls == FROZEN
    for path in (IMAGE, IMAGE + ".tmp"):
        build.write(path, OLD)
        calls.clear()
        points = _points(env, lambda path=path: env.writer.remove(path))
        assert points == [
            (point, path) for point in ("open-parent", "fsync-dir", "freeze", "thaw", "thawed")
        ]
        assert calls == FROZEN
    # A frozen /boot has the new file, not the temp file
    seen = []
    freeze = env.filesystems.freeze
    env.filesystems.freeze = lambda fd: seen.append(_names(build, "/boot")) or freeze(fd)
    env.writer.atomic_write(IMAGE, NEW, 0o600)
    assert seen == [[os.path.basename(IMAGE), "loader"]]
    # What was changed below /boot by another program
    calls.clear()
    env.active_step = None
    points = _points(env, lambda: env.writer.settle(ENTRIES))
    assert points == [(point, ENTRIES) for point in ("freeze", "thaw", "thawed")]
    assert calls == [("freeze", ENTRIES), ("thaw", ENTRIES)]
    env.active_step = "a step"
    calls.clear()
    build.write(IMAGE, OLD)
    env.writer.sync(IMAGE)
    for path in (VFIO, HOOK, BACKUP):
        _change(env, path, True)
        env.writer.remove(path)
        build.write(BACKUP, NEW, 0o600)
    assert calls == []


BTRFS, EXT4 = FakeFilesystems.BTRFS, FakeFilesystems.EXT4


@pytest.mark.parametrize(
    ("table", "frozen"),
    [
        (FakeFilesystems.DEFAULT, True),
        ({"/": (1, EXT4), "/boot": (2, EXT4)}, True),
        ({"/": (1, BTRFS), "/boot": (2, FakeFilesystems.XFS)}, True),
        # No file system of its own: a frozen "/" stops the computer
        ({"/": (1, EXT4)}, False),
        ({"/": (1, EXT4), "/boot": (1, EXT4)}, False),
        ({"/": (1, BTRFS), "/etc": (2, EXT4), "/boot": (2, EXT4)}, False),
        ({"/": (1, BTRFS), "/var": (2, EXT4), "/boot": (2, EXT4)}, False),
        # Another subvolume of the same btrfs has a number of its own
        ({"/": (1, BTRFS), "/boot": (2, BTRFS)}, False),
        ({"/": (1, BTRFS), "/boot": (2, FakeFilesystems.VFAT)}, False),
    ],
)
def test_bluevm_hostwrite_freezes_only(tmp_path, table, frozen):
    env, build = _boot_env(tmp_path)
    env.filesystems = fakes.FakeFilesystems(env.root, table)
    env.writer.atomic_write(IMAGE, NEW, 0o600)
    env.writer.settle(ENTRIES)
    names = ("freeze", "thaw") if frozen else ("sync",)
    assert env.filesystems.calls == [(name, path) for path in ("/boot", ENTRIES) for name in names]
    assert _read(build, IMAGE) == NEW


@pytest.mark.parametrize("number", [errno.EOPNOTSUPP, errno.EBUSY, errno.EPERM, errno.EIO])
def test_bluevm_hostwrite_freeze_fails(tmp_path, caplog, number):
    # Never a failed step: the change itself is on the disk
    env, build = _boot_env(tmp_path)
    caplog.set_level(logging.INFO, logger="virtinst")
    env.filesystems.errors["freeze"] = [number]
    points = _points(env, lambda: env.writer.atomic_write(IMAGE, NEW, 0o600))
    assert points == [(point, IMAGE) for point in BOOT_POINTS if not point.startswith("thaw")]
    assert env.filesystems.calls == [("freeze", "/boot"), ("sync", "/boot")]
    assert "Could not freeze /boot: [Errno %d]" % number in caplog.text
    assert _read(build, IMAGE) == NEW
    env.filesystems.errors["sync"] = [errno.EIO]
    env.writer.atomic_write(IMAGE, OLD, 0o600)
    assert "Could not sync the file system of /boot: [Errno %d]" % errno.EIO in caplog.text
    assert env.frozen is None


def test_bluevm_hostwrite_frozen_by_others(tmp_path):
    # Whoever has frozen it needs it frozen
    env, _build = _boot_env(tmp_path)
    env.filesystems.frozen.add(2)
    env.writer.settle(ENTRIES)
    assert env.filesystems.calls == [("freeze", ENTRIES), ("sync", ENTRIES)]
    assert env.filesystems.frozen == {2}


@pytest.mark.parametrize("errors", [[errno.EIO, None], [errno.EIO] * 9 + [None], [errno.EINVAL]])
def test_bluevm_hostwrite_thaw_again(tmp_path, errors):
    # EINVAL: somebody else has thawed it
    env, build = _boot_env(tmp_path)
    env.filesystems.errors["thaw"] = list(errors)
    env.writer.atomic_write(IMAGE, NEW, 0o600)
    assert env.filesystems.calls == FROZEN[:1] + FROZEN[1:] * len(errors)
    assert env.frozen is None
    assert _read(build, IMAGE) == NEW


def test_bluevm_hostwrite_stays_frozen(tmp_path):
    # The step fails, and nothing may write there again: such a write would
    # wait for ever, and nobody would see the message
    env, build = _boot_env(tmp_path)
    env.filesystems.errors["thaw"] = [errno.EIO]
    text = (
        "/boot stays frozen, so no program can write there: Input/output error. Run 'sudo "
        "fsfreeze -u /boot' before anything else."
    )
    assert hostwrite.thaw_commands(env) == []
    with _refused("frozen", "/boot") as caught:
        env.writer.settle(ENTRIES)
    assert (str(caught.value), caught.value.errno) == (text, errno.EIO)
    assert env.filesystems.calls == [("freeze", ENTRIES)] + [("thaw", ENTRIES)] * 10
    assert hostwrite.thaw_commands(env) == ["sudo fsfreeze -u /boot"]
    assert signal.pthread_sigmask(signal.SIG_BLOCK, ()) == set()
    before = fakes.tree_snapshot(build.local("/boot"))
    for change in (
        lambda: env.writer.atomic_write(IMAGE, NEW, 0o600),
        lambda: env.writer.atomic_copy_in(BACKUP, IMAGE, 0o600),
        lambda: env.writer.remove(IMAGE),
        lambda: env.writer.remove_temp_files(IMAGE),
        lambda: env.runner.run(["/usr/bin/restorecon", IMAGE], mutating=True),
    ):
        with _refused("frozen", "/boot"):
            change()
    assert fakes.tree_snapshot(build.local("/boot")) == before
    assert env.writer.state(IMAGE).exists
    env.labeler.enabled = lambda: False
    env.writer.atomic_write(VFIO, NEW, 0o644)
    assert _read(build, VFIO) == NEW


@pytest.mark.parametrize("crash", [False, True])
def test_bluevm_hostwrite_thaws_after_fault(tmp_path, crash):
    env, _build = _boot_env(tmp_path)
    env.faults.at("thaw", path=IMAGE, crash=crash)
    with pytest.raises(fakes.SimulatedCrash if crash else fakes.FaultInjected):
        env.writer.atomic_write(IMAGE, NEW, 0o600)
    assert env.filesystems.calls == FROZEN
    assert env.filesystems.frozen == set()
    assert signal.pthread_sigmask(signal.SIG_BLOCK, ()) == set()


def test_bluevm_hostwrite_freeze_undisturbed(tmp_path, monkeypatch):
    # A signal waits until /boot is thawed (the fake checks the mask), an
    # earlier mask comes back, and no log line is written in between: the
    # log can be a pipe that nobody reads
    env, _build = _boot_env(tmp_path)
    calls = env.filesystems.calls
    handled = []
    old = signal.signal(signal.SIGUSR1, lambda *_args: handled.append(len(calls)))
    freeze = env.filesystems.freeze

    def interrupted(directory):
        freeze(directory)
        signal.pthread_kill(threading.get_ident(), signal.SIGUSR1)

    monkeypatch.setattr(env.filesystems, "freeze", interrupted)
    records = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append((record.getMessage(), set(env.filesystems.frozen)))

    handler = _Handler()
    log.addHandler(handler)
    level = log.level
    log.setLevel(logging.DEBUG)
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR2])
    try:
        env.writer.settle(ENTRIES)
        assert signal.pthread_sigmask(signal.SIG_BLOCK, ()) == mask | {signal.SIGUSR2}
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        log.setLevel(level)
        log.removeHandler(handler)
        signal.signal(signal.SIGUSR1, old)
    assert handled == [2]
    assert records == [("Froze and thawed /boot", set())]


def test_bluevm_hostwrite_settle_unknown(tmp_path, caplog):
    # What only makes the freeze impossible is no error of the change
    env, build = _boot_env(tmp_path)
    caplog.set_level(logging.INFO, logger="virtinst")
    env.writer.settle("/boot/other")
    build.mkdir(ENTRIES, 0o770)
    env.writer.settle(ENTRIES)
    assert env.filesystems.calls == []
    assert "Could not settle /boot/other: /boot/other does not exist." in caplog.text
    assert "Could not settle %s: %s is not safe to use" % (ENTRIES, ENTRIES) in caplog.text
    # The mount point is not known without a look at all the others
    build.mkdir("/var", 0o775)
    env.writer.settle("/boot")
    assert env.filesystems.calls == [("sync", "/boot")]
    assert "The file system of /boot is not known: /var is not safe to use" in caplog.text


@pytest.mark.parametrize(
    ("mounts", "wanted"),
    [
        ([("/", "rw,relatime"), ("/boot", "rw,seclabel,relatime")], None),
        ([("/", "rw,relatime"), ("/boot", "ro,seclabel,relatime")], "ro"),
        # ext4 stops all writes after an error, and only this word says so
        ([("/boot", "rw,seclabel,relatime,emergency_ro")], "emergency_ro"),
        ([("/boot", "ro,emergency_ro")], "emergency_ro"),
        # Without a mount of its own /boot is on the root file system
        ([("/", "ro,relatime"), ("/boot/efi", "rw")], "ro"),
        ([("/", "rw,relatime"), ("/boot/efi", "ro")], None),
        ([("/", "ro,relatime"), ("/boot", "rw,relatime")], None),
        # The last mount hides the others
        ([("/boot", "ro"), ("/boot", "rw")], None),
        ([("/boot", "rw"), ("/boot", "ro")], "ro"),
        # Whole words only
        ([("/boot", "rw,errors=remount-ro,prjquota")], None),
        ([], None),
    ],
)
def test_bluevm_hostwrite_boot_read_only(tmp_path, mounts, wanted):
    env, build = _env(tmp_path)
    build.mounts([("/dev/sda2", path, "ext4", options) for path, options in mounts])
    assert hostwrite.boot_read_only(env.hostfs) == wanted
    build.remove("/proc/mounts")
    assert hostwrite.boot_read_only(env.hostfs) is None


@pytest.mark.parametrize(
    ("error", "wanted"),
    [
        (OSError(errno.EROFS, "any text"), errno.EROFS),
        (OSError(errno.ENOSPC, "any text"), errno.ENOSPC),
        (HostWriteError(IMAGE, "io", "any text", errno.ENOSPC), errno.ENOSPC),
        (HostWriteError(IMAGE, "io", "any text", errno.EIO), None),
        (OSError(errno.EIO, "Input/output error"), None),
        (ValueError("no errno"), None),
        # Of a program there is only the text
        ("mv: cannot move 'a' to 'b': Read-only file system", errno.EROFS),
        ("sed: couldn't flush <unknown>: No space left on device", errno.ENOSPC),
        ("sed: couldn't open file: Permission denied", None),
        ("", None),
    ],
)
def test_bluevm_hostwrite_room_error(error, wanted):
    assert hostwrite.room_error(error) == wanted


##########
# Remove #
##########


def test_bluevm_hostwrite_remove(tmp_path):
    env, build = _env(tmp_path)
    build.write(VFIO, OLD)
    state = env.writer.state(VFIO)
    for change in (
        lambda: build.write(VFIO, NEW),
        lambda: build.write(VFIO, OLD, 0o600),
    ):
        change()
        with _refused("changed", VFIO):
            env.writer.remove(VFIO, expect=state)
        assert os.path.exists(build.local(VFIO))
    build.write(VFIO, OLD)
    env.writer.remove(VFIO, expect=state)
    assert not os.path.lexists(build.local(VFIO))
    with _refused("missing", VFIO):
        env.writer.remove(VFIO)
    for point in ("open-parent", "fsync-dir"):
        build.write(VFIO, OLD)
        env.faults = fakes.FaultPlan().at(point, path=VFIO)
        with pytest.raises(fakes.FaultInjected):
            env.writer.remove(VFIO)
        assert os.path.exists(build.local(VFIO)) is (point == "open-parent")


def test_bluevm_hostwrite_remove_temp_files(tmp_path):
    env, build = _env(tmp_path)
    ours = [
        HOOKS + "/.bluevm-bluevm.0123abcd.tmp",
        QEMU_D + "/.bluevm-bluevm.00000002.tmp",
    ]
    others = [
        HOOKS + "/.bluevm-other.0123abcd.tmp",
        HOOKS + "/.bluevm-bluevm.0123abcd.tmp.txt",
        HOOKS + "/.bluevm-bluevm.0123ABCD.tmp",
        HOOKS + "/.bluevm-bluevm.123.tmp",
        QEMU_D + "/.bluevm-bluevm-old.0123abcd.tmp",
        "/etc/modprobe.d/.bluevm-bluevm-vfio.conf.0123abcd.tmp",
        HOOK,
    ]
    for path in ours + others:
        build.write(path, NEW)
    before = fakes.tree_snapshot(env.root)
    env.active_step = None
    assert env.writer.temp_files(HOOK) == sorted(ours)
    assert env.writer.temp_files("/etc/libvirt/nowhere/bluevm") == []
    with pytest.raises(hostrun.HostChangeOutsideStep):
        env.writer.remove_temp_files(HOOK)
    assert fakes.tree_snapshot(env.root) == before
    env.active_step = "a step"
    assert env.writer.remove_temp_files(HOOK) == sorted(ours)
    assert [path for path in ours if os.path.lexists(build.local(path))] == []
    assert [path for path in others if not os.path.lexists(build.local(path))] == []
    assert env.writer.remove_temp_files(HOOK) == []
    assert env.writer.remove_temp_files(VFIO) == [others[5]]
    # The point of the ".": "bluevm" is not a pattern
    build.write("/boot/.bluevm-initramfs-6x18.1-300.fc45.x86_64.img.0123abcd.tmp", NEW)
    assert env.writer.remove_temp_files(IMAGE) == []


###############
# Directories #
###############


@pytest.mark.parametrize("mask", [0o077, 0o002])
def test_bluevm_hostwrite_make_dir(tmp_path, mask):
    env, build = _env(tmp_path)
    os.rmdir(build.local(QEMU_D))
    os.rmdir(build.local(HOOKS))
    with _umask(mask):
        assert env.writer.make_dir(HOOKS, 0o755) is True
        assert env.writer.make_dir(QEMU_D, 0o750) is True
        assert env.writer.make_dir("/run/bluevm/hugepages", 0o700) is True
    assert (_mode(build, HOOKS), _mode(build, QEMU_D)) == (0o755, 0o750)
    assert _mode(build, "/run/bluevm/hugepages") == 0o700
    # The label comes after the mode, and never for the store
    tool = "/usr/bin/restorecon"
    assert env.runner.calls == [[tool, HOOKS], [tool, QEMU_D]]


def test_bluevm_hostwrite_make_dir_exists(tmp_path):
    env, build = _env(tmp_path)
    build.mkdir(HOOKS, 0o700)
    assert env.writer.make_dir(HOOKS, 0o755) is False
    assert _mode(build, HOOKS) == 0o700
    assert env.runner.calls == []
    # A crash right after the mkdir leaves a store directory at 0700
    build.mkdir("/run/bluevm", 0o700)
    assert env.writer.make_dir("/run/bluevm", 0o755) is False
    assert _mode(build, "/run/bluevm") == 0o755
    # Something else in its place
    build.remove(QEMU_D)
    build.write(QEMU_D, "a file\n")
    with _refused("unsafe-path", QEMU_D):
        env.writer.make_dir(QEMU_D, 0o755)
    build.remove(QEMU_D)
    build.symlink(QEMU_D, "/srv")
    with _refused("unsafe-path", QEMU_D):
        env.writer.make_dir(QEMU_D, 0o755)
    # A store directory of someone else is not ours to correct
    build.mkdir("/run/bluevm", 0o700)
    env.trusted_uid += 1
    with _refused("unsafe-path"):
        env.writer.make_dir("/run/bluevm", 0o755)


def test_bluevm_hostwrite_make_dir_finish(tmp_path):
    # What an interrupted call has left, with a file that came in since
    env, build = _env(tmp_path)
    build.mkdir(QEMU_D, 0o700)
    build.write(HOOK, NEW)
    fakes.FakeRestorecon.mislabel(env, QEMU_D)
    assert env.writer.make_dir(QEMU_D, 0o755, finish=True) is False
    assert (_mode(build, QEMU_D), _read(build, HOOK)) == (0o755, NEW)
    tool = "/usr/bin/restorecon"
    assert env.runner.calls == [[tool, QEMU_D]]
    assert env.labeler.context(QEMU_D) == fakes.FakeRestorecon.policy_label(QEMU_D)
    # Nothing is left to do
    assert env.writer.make_dir(QEMU_D, 0o755, finish=True) is False
    assert env.runner.calls == [[tool, QEMU_D]]


@pytest.mark.parametrize("point", ["open-parent", "chown", "chmod", "fsync-dir", "label"])
def test_bluevm_hostwrite_make_dir_faults(tmp_path, point):
    env, build = _env(tmp_path)
    os.rmdir(build.local(QEMU_D))
    env.faults = fakes.FaultPlan(record=True).at(point, path=QEMU_D)
    with pytest.raises(fakes.FaultInjected):
        env.writer.make_dir(QEMU_D, 0o755)
    assert os.path.isdir(build.local(QEMU_D)) is (point != "open-parent")
    passed = [item["point"] for item in env.faults.passed]
    wanted = ["open-parent", "chown", "chmod", "fsync-dir", "label"]
    assert passed == wanted[: wanted.index(point) + 1]
    assert env.writer.remove_dir_if_empty(QEMU_D) is True


def test_bluevm_hostwrite_remove_dir_if_empty(tmp_path):
    env, build = _env(tmp_path)
    build.write(QEMU_D + "/other", OLD)
    assert env.writer.remove_dir_if_empty(QEMU_D) is False
    assert _names(build, QEMU_D) == ["other"]
    build.remove(QEMU_D + "/other")
    assert env.writer.remove_dir_if_empty(QEMU_D) is True
    assert not os.path.lexists(build.local(QEMU_D))
    # Gone already, also together with the directory above it
    assert env.writer.remove_dir_if_empty(QEMU_D) is True
    assert env.writer.remove_dir_if_empty(HOOKS) is True
    assert env.writer.remove_dir_if_empty(QEMU_D) is True
    build.write(HOOKS, "a file\n")
    with _refused("unsafe-path", HOOKS):
        env.writer.remove_dir_if_empty(HOOKS)
    build.remove(HOOKS)
    build.symlink(HOOKS, "/srv")
    with _refused("unsafe-path", HOOKS):
        env.writer.remove_dir_if_empty(HOOKS)


############
# Tripwire #
############


def test_bluevm_hostwrite_tripwire(tmp_path):
    env, _build = _env(tmp_path)
    writer, labeler = env.writer, env.labeler
    stub = types.SimpleNamespace(root="/")
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(hostrun.HostAccessForbidden):
            hostwrite.HostWriter(stub)
        with pytest.raises(hostrun.HostAccessForbidden):
            hostwrite.SELinuxLabeler(stub)
    # An env whose root changes later is caught at every call
    env.root = "/"
    for change in (
        lambda: writer.atomic_write(VFIO, NEW, 0o644),
        lambda: writer.remove(VFIO),
        lambda: writer.make_dir(HOOKS, 0o755),
        lambda: writer.state(VFIO),
        lambda: writer.read(VFIO),
        lambda: writer.list_dir("/etc"),
        lambda: writer.settle("/boot"),
        lambda: labeler.context(VFIO),
    ):
        with fakes.expect_violations("HostAccessForbidden"), pytest.raises(
            hostrun.HostAccessForbidden
        ):
            change()
