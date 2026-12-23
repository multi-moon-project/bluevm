# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import errno
import functools
import inspect
import os
import socket
import stat

import pytest

from virtinst.bluevm import hostfs as hostfsmod
from virtinst.bluevm import hostrun
from virtinst.bluevm.cpulist import format_cpulist, parse_cpulist
from virtinst.bluevm.hostfs import HostAccessForbidden, HostFS, RootOnlyRead

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import


#################
# CPU list text #
#################


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0-3,8", [0, 1, 2, 3, 8]),
        ("0,8", [0, 8]),
        ("5", [5]),
        ("0-0", [0]),
        ("3,1,1-2", [1, 2, 3]),
        ("0-15\n", list(range(16))),
        (" 0-7,^3 ", [0, 1, 2, 4, 5, 6, 7]),
        ("^3,0-7", [0, 1, 2, 4, 5, 6, 7]),
        ("0-15,^2-5,^9", [0, 1, 6, 7, 8, 10, 11, 12, 13, 14, 15]),
        ("0-3,^0-3", []),
        ("1 , 2", [1, 2]),
        ("", []),
        (" \n", []),
        (None, []),
    ],
)
def test_bluevm_parse_cpulist(text, expected):
    assert parse_cpulist(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "a",
        "1-",
        "-1",
        "3-1",
        "1,,2",
        "0-3,",
        ",0",
        "^",
        "^-1",
        "0-7:2",
        "1-2-3",
        "0x1",
        # Only ASCII digits: int() alone accepts all of these
        "1_0",
        "+3",
        "1-+3",
        "1- 3",
        "1 -3",
        "^ 3",
        "\u0663",
        "\uff13",
        "0-\u0663",
        "\u00a03",
    ],
)
def test_bluevm_parse_cpulist_invalid(text):
    with pytest.raises(ValueError, match="Invalid CPU list"):
        parse_cpulist(text)


@pytest.mark.parametrize(
    ("cpus", "expected"),
    [
        ([0, 1, 2, 3, 8], "0-3,8"),
        ([8, 3, 2, 1, 0], "0-3,8"),
        ([3, 1, 2, 2], "1-3"),
        ([0, 2, 4], "0,2,4"),
        ([5], "5"),
        ([], ""),
        (frozenset([9, 8, 0]), "0,8-9"),
        (range(16), "0-15"),
        ((cpu for cpu in (16, 17, 24)), "16-17,24"),
        (["3", "4"], "3-4"),
    ],
)
def test_bluevm_format_cpulist(cpus, expected):
    assert format_cpulist(cpus) == expected


@pytest.mark.parametrize("text", ["0-3,8", "0,8", "0-7,16-23", "1,3,5-6,^5", "", "31"])
def test_bluevm_cpulist_round_trip(text):
    cpus = parse_cpulist(text)
    assert parse_cpulist(format_cpulist(cpus)) == cpus


##########
# HostFS #
##########


def _assert_forbidden(root):
    """
    HostFS(root) raises HostAccessForbidden, a RuntimeError, and the
    isolation fixture records it as a violation
    """
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(RuntimeError, match="must not read the real host") as error:
            if root is None:
                HostFS()
            else:
                HostFS(root)
    assert type(error.value) is HostAccessForbidden


def test_bluevm_hostfs_forbidden_class():
    # One class for every tripwire of bluevm-host (T-NF-07): hostrun
    # re-exports it, and callers that expect a RuntimeError still catch it
    assert issubclass(HostAccessForbidden, RuntimeError)
    assert hostrun.HostAccessForbidden is HostAccessForbidden
    assert hostrun.tripwire_armed is hostfsmod.tripwire_armed
    assert getattr(hostfsmod, "_tripwire_armed") is hostfsmod.tripwire_armed
    # A lenient read of a root-only path is a test failure, never data
    assert issubclass(RootOnlyRead, AssertionError)
    assert HostAccessForbidden in fakes.VIOLATION_CLASSES
    assert RootOnlyRead in fakes.VIOLATION_CLASSES


def test_bluevm_hostfs_tripwire_armed(monkeypatch):
    # Either variable arms it, also alone
    assert hostfsmod.tripwire_armed()
    monkeypatch.delenv("VIRTINST_TEST_SUITE", raising=False)
    assert hostfsmod.tripwire_armed()
    monkeypatch.setenv("VIRTINST_TEST_SUITE", "1")
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert hostfsmod.tripwire_armed()
    monkeypatch.delenv("VIRTINST_TEST_SUITE")
    assert not hostfsmod.tripwire_armed()


def test_bluevm_hostfs_tripwire(tmp_path, monkeypatch):
    # The test suite must never read the real host. Some upstream test
    # modules remove VIRTINST_TEST_SUITE, so set it here.
    monkeypatch.setenv("VIRTINST_TEST_SUITE", "1")
    # The root is resolved like the kernel does, without os.path.realpath()
    _forbid_realpath(monkeypatch)
    _assert_forbidden(None)
    _assert_forbidden("/")
    # Other spellings of the real root: "//", more ".." than names ("/.."
    # is "/"), symlinks to "/" and a relative link that climbs to "/". A
    # ".." after a symlink goes up from its target, as in the kernel, even
    # where the normalized path would be a fake tree. Only the fake tree and
    # its parents are looked up.
    links = {"rootlink": "/", "slashes": "//.//", "climb": "../" * 64}
    for name, target in links.items():
        (tmp_path / name).symlink_to(target)
    roots = ["/", "/..", "//", str(tmp_path) + "/.." * 64]
    roots += [str(tmp_path / name) for name in links] + [str(tmp_path / "rootlink") + "/.."]
    # A relative root is made absolute without normalizing its text
    monkeypatch.chdir(tmp_path)
    roots.append("rootlink/..")
    for root in roots:
        _assert_forbidden(root)
        assert HostFS.leads_to_host_root(root), root
    # A fake tree is fine
    assert HostFS(str(tmp_path)).root == str(tmp_path)
    assert not fakes.violations()


def test_bluevm_hostfs_tripwire_without_testsuite_env(monkeypatch):
    # tests/test_urls.py and tests/test_inject.py remove VIRTINST_TEST_SUITE
    # for the rest of the session. pytest's PYTEST_CURRENT_TEST still arms
    # the tripwire while a test runs.
    monkeypatch.delenv("VIRTINST_TEST_SUITE", raising=False)
    assert "PYTEST_CURRENT_TEST" in os.environ
    for root in ["/", "//"]:
        _assert_forbidden(root)


def test_bluevm_hostfs_paths(tmp_path, monkeypatch):
    root = str(tmp_path)
    hostfs = HostFS(root)
    assert hostfs.root == root
    assert root in repr(hostfs)
    expected = os.path.join(root, "sys", "kernel", "iommu_groups")
    assert hostfs.path("/sys/kernel/iommu_groups") == expected
    assert hostfs.path("sys/kernel/iommu_groups") == expected
    # Paths are normalized
    assert hostfs.path("/sys/kernel/../kernel/iommu_groups/") == expected
    assert hostfs.path("/") == root
    assert hostfs.path("") == root
    assert hostfs.path("/sys/..") == root

    # A relative root is made absolute; a path object works too
    monkeypatch.chdir(tmp_path)
    assert HostFS("fake").root == os.path.join(root, "fake")
    assert HostFS(tmp_path / "fake").root == os.path.join(root, "fake")


def _attribute_and_rights(hostfs):
    """getxattr() and may_open() of ``hostfs`` as methods that take only a host path"""
    return [
        functools.partial(hostfs.getxattr, name="user.bluevm"),
        functools.partial(hostfs.may_open, mode=os.R_OK),
    ]


def test_bluevm_hostfs_path_outside_root(tmp_path):
    (tmp_path / "root" / "sys").mkdir(parents=True)
    (tmp_path / "root2").mkdir()
    (tmp_path / "secret").write_text("outside\n")
    hostfs = HostFS(str(tmp_path / "root"))

    # ".." never leaves the root, also not into a sibling with the same prefix
    for hostpath in ["/..", "../secret", "/sys/../../secret", "/../root2", "/sys/../.."]:
        with pytest.raises(ValueError, match="leaves the HostFS root"):
            hostfs.path(hostpath)
    # The read methods refuse such paths instead of reading outside the root,
    # the strict ones and check_access() too
    methods = [
        hostfs.exists,
        hostfs.isdir,
        hostfs.read_text,
        hostfs.listdir,
        hostfs.readlink_basename,
        hostfs.read_bytes,
        hostfs.lstat,
        hostfs.readlink,
        hostfs.listdir_strict,
        hostfs.resolve,
        hostfs.walk,
    ]
    methods += _attribute_and_rights(hostfs)
    for method in methods:
        with pytest.raises(ValueError, match="leaves the HostFS root"):
            method("/../secret")
    denying = HostFS(str(tmp_path / "root"), deny=[("/sys", hostfsmod.DENY_DIR)])
    for access in ("stat", "list", "read"):
        with pytest.raises(ValueError, match="leaves the HostFS root"):
            denying.check_access("/../secret", access)


def test_bluevm_hostfs_read(tmp_path):
    (tmp_path / "sys" / "devices" / "cpu_core").mkdir(parents=True)
    (tmp_path / "sys" / "devices" / "cpu_core" / "cpus").write_text("0-15\n")
    (tmp_path / "sys" / "kernel" / "iommu_groups" / "1").mkdir(parents=True)
    (tmp_path / "sys" / "kernel" / "iommu_groups" / "0").mkdir()
    (tmp_path / "sys" / "kernel" / "iommu_groups" / "10").mkdir()
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc" / "meminfo").write_text(
        "MemTotal:       32559108 kB\nHugepagesize:       2048 kB\n"
    )
    (tmp_path / "proc" / "binary").write_bytes(b"\xff\xfeok\n")
    hostfs = HostFS(str(tmp_path))

    assert hostfs.exists("/sys/devices/cpu_core/cpus")
    assert hostfs.exists("/sys/kernel/iommu_groups")
    assert not hostfs.exists("/sys/devices/cpu_atom/cpus")
    assert hostfs.isdir("/sys/kernel/iommu_groups")
    assert not hostfs.isdir("/sys/devices/cpu_core/cpus")
    assert not hostfs.isdir("/sys/module/vfio_pci")

    # read_text strips surrounding whitespace, not inner lines
    assert hostfs.read_text("/sys/devices/cpu_core/cpus") == "0-15"
    assert hostfs.read_text("/proc/meminfo").splitlines() == [
        "MemTotal:       32559108 kB",
        "Hugepagesize:       2048 kB",
    ]
    assert hostfs.read_text("/proc/binary") == "\ufffd\ufffdok"
    # Read errors give the default instead of raising
    assert hostfs.read_text("/sys/devices/cpu_atom/cpus") is None
    assert hostfs.read_text("/sys/devices/cpu_atom/cpus", default="") == ""
    assert hostfs.read_text("/sys/kernel/iommu_groups", default="dir") == "dir"

    # listdir is sorted as strings, [] on any error
    assert hostfs.listdir("/sys/kernel/iommu_groups") == ["0", "1", "10"]
    assert hostfs.listdir("/sys/bus/pci/devices") == []
    assert hostfs.listdir("/proc/meminfo") == []


def test_bluevm_hostfs_readlink_basename(tmp_path):
    devices = tmp_path / "sys" / "bus" / "pci" / "devices"
    drivers = tmp_path / "sys" / "bus" / "pci" / "drivers"
    (drivers / "vfio-pci").mkdir(parents=True)
    for addr in ("0000:01:00.0", "0000:01:00.1", "0000:00:02.0", "0000:05:00.0"):
        (devices / addr).mkdir(parents=True)
    # A relative link like the kernel's, a dangling link with a trailing
    # slash, an absolute dangling link and a link to the root directory.
    # Only the link text is read, never the target.
    (devices / "0000:01:00.0" / "driver").symlink_to("../../../../bus/pci/drivers/vfio-pci")
    (devices / "0000:01:00.1" / "driver").symlink_to("../../drivers/snd_hda_intel/")
    (devices / "0000:00:02.0" / "driver").symlink_to(drivers / "i915")
    (devices / "0000:05:00.0" / "driver").symlink_to("/")
    (devices / "0000:05:00.0" / "class").write_text("0x0c0330\n")
    hostfs = HostFS(str(tmp_path))

    base = "/sys/bus/pci/devices/"
    assert hostfs.readlink_basename(base + "0000:01:00.0/driver") == "vfio-pci"
    assert hostfs.readlink_basename(base + "0000:01:00.1/driver") == "snd_hda_intel"
    assert hostfs.readlink_basename(base + "0000:00:02.0/driver") == "i915"
    assert hostfs.readlink_basename(base + "0000:05:00.0/driver") is None
    # Not a symlink, or missing
    assert hostfs.readlink_basename(base + "0000:05:00.0/class") is None
    assert hostfs.readlink_basename(base + "0000:04:00.0/driver") is None


def _root_and_outside(tmp_path):
    """
    Return a fake root and a scratch directory next to it, outside the
    root. The symlink tests link into these only, never to the real host.
    """
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    (outside / "drivers" / "vfio-pci").mkdir(parents=True)
    (outside / "secret").write_text("outside\n")
    return root, outside


def _assert_leaves_root(hostfs, hostpaths, why=""):
    """
    The methods that follow every symlink refuse each of ``hostpaths``,
    with the reason ``why`` in the message
    """
    methods = [hostfs.exists, hostfs.isdir, hostfs.read_text, hostfs.listdir]
    methods += [hostfs.read_bytes, hostfs.listdir_strict, hostfs.resolve, hostfs.walk]
    for hostpath in hostpaths:
        for method in methods:
            with pytest.raises(ValueError, match="leaves the HostFS root.*" + why):
                method(hostpath)


def _forbid_realpath(patch):
    """
    With the monkeypatch ``patch``, fail when code of the hostfs module
    calls os.path.realpath(), directly or through other functions. Other
    callers, like a test plugin that checks each new HostFS, get the
    real function.
    """
    real = os.path.realpath

    def realpath(path, *args, **kwargs):
        frame = inspect.currentframe().f_back
        while frame is not None:
            if frame.f_globals.get("__name__") == hostfsmod.__name__:
                raise AssertionError("os.path.realpath(%r) was called" % (path,))
            frame = frame.f_back
        return real(path, *args, **kwargs)

    patch.setattr(os.path, "realpath", realpath)


def _guard_symlink_loops(patch):
    """
    With the monkeypatch ``patch``, fail after 10000 os.readlink calls: a
    lookup without a symlink limit would never end on the symlink loops of
    these tests
    """
    calls = []
    real = os.readlink

    def readlink(path, *args, **kwargs):
        calls.append(path)
        assert len(calls) < 10000, "endless symlink lookup"
        return real(path, *args, **kwargs)

    patch.setattr(os, "readlink", readlink)


def _record_fs_calls(patch):
    """
    With the monkeypatch context ``patch``, record the paths passed to
    os.lstat, os.stat, os.readlink, os.listdir, os.getxattr, os.access,
    os.open and the hostfs module's open(), and fail when the hostfs module
    calls os.path.realpath(). Return the list that the paths go to.
    """
    calls = []

    def recorder(func):
        def record(path, *args, **kwargs):
            calls.append(path)
            return func(path, *args, **kwargs)

        return record

    for name in ("lstat", "stat", "readlink", "listdir", "getxattr", "access", "open"):
        patch.setattr(os, name, recorder(getattr(os, name)))
    patch.setattr(hostfsmod, "open", recorder(open), raising=False)
    _forbid_realpath(patch)
    _guard_symlink_loops(patch)
    return calls


def _outside_calls(calls, realroot):
    """The paths in ``calls`` that are neither ``realroot`` nor below it"""
    return [path for path in calls if path != realroot and not path.startswith(realroot + "/")]


def test_bluevm_hostfs_symlink_relative_outside(tmp_path):
    root, outside = _root_and_outside(tmp_path)
    (outside / "lnk").symlink_to("x")
    (tmp_path / "root2").mkdir()
    # Relative links to siblings of the root, one with the same prefix
    (root / "sys").symlink_to("../outside")
    (root / "twin").symlink_to("../root2")
    # A ".." above the root raises even when the path comes back into it
    (root / "reenter").symlink_to("../root")
    (root / "up").symlink_to("..")
    hostfs = HostFS(str(root))

    # path() checks the text only
    assert hostfs.path("/sys/secret") == str(root / "sys" / "secret")
    _assert_leaves_root(
        hostfs, ["/sys", "/sys/secret", "/sys/drivers/vfio-pci", "/twin", "/reenter", "/up/root"]
    )
    # readlink_basename reads a link inside the root, wherever it points...
    assert hostfs.readlink_basename("/sys") == "outside"
    # ...but not a link whose directory resolves outside
    with pytest.raises(ValueError, match="leaves the HostFS root"):
        hostfs.readlink_basename("/sys/lnk")


def test_bluevm_hostfs_symlink_absolute(tmp_path):
    # Like a fake tree that links driver -> /sys/bus/pci/drivers/vfio-pci,
    # but the absolute targets are scratch directories, not the real host
    root, outside = _root_and_outside(tmp_path)
    devices = root / "sys" / "bus" / "pci" / "devices"
    i915 = root / "sys" / "bus" / "pci" / "drivers" / "i915"
    i915.mkdir(parents=True)
    (i915 / "bind").write_text("\n")
    (tmp_path / "root2").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    links = {
        # Outside, also with the root's name as a prefix
        "0000:01:00.0": outside / "drivers" / "vfio-pci",
        "0000:01:00.1": tmp_path / "root2",
        # The tree's own location, also spelled with "//" and "/./"
        "0000:00:02.0": i915,
        "0000:00:02.1": str(tmp_path) + "//./root/sys/bus/pci/drivers/i915",
        # Through a symlink to the root that lies outside the root
        "0000:00:02.2": alias / "sys" / "bus" / "pci" / "drivers" / "i915",
    }
    for addr, target in links.items():
        (devices / addr).mkdir(parents=True)
        (devices / addr / "driver").symlink_to(target)

    base = "/sys/bus/pci/devices/"
    outside_paths = [base + "0000:01:00.0/driver", base + "0000:01:00.0/driver/x"]
    outside_paths.append(base + "0000:01:00.1/driver")
    for hostfs in (HostFS(str(root)), HostFS(str(alias))):
        _assert_leaves_root(hostfs, outside_paths)
        assert hostfs.readlink_basename(base + "0000:01:00.0/driver") == "vfio-pci"
        for driver in (base + "0000:00:02.0/driver", base + "0000:00:02.1/driver"):
            assert hostfs.exists(driver)
            assert hostfs.isdir(driver)
            assert hostfs.listdir(driver) == ["bind"]
            assert hostfs.read_text(driver + "/bind") == ""
            assert hostfs.readlink_basename(driver) == "i915"
    # The alias is the root as given only to HostFS(alias), however that
    # spells it: targets are compared with the names of the normalized
    # path. For any other HostFS, finding out where the alias leads means
    # reading outside the root.
    _assert_leaves_root(HostFS(str(root)), [base + "0000:00:02.2/driver"])
    for given in (str(alias), str(alias) + "/.", str(alias) + "//", str(alias) + "/./"):
        assert HostFS(given).listdir(base + "0000:00:02.2/driver") == ["bind"]


def test_bluevm_hostfs_symlink_absolute_names(tmp_path, monkeypatch):
    # An absolute target is inside only when its names start with all the
    # names of the root, compared one by one before anything is looked at.
    # So "/", an ancestor of the root, the root's name below another
    # directory and a ".." before the root's last name all point outside;
    # the kernel would read tmp_path/root/x through "dotdot".
    root = tmp_path / "a" / "root"
    (root / "sub").mkdir(parents=True)
    (root / "x").write_text("inside\n")
    for outside in (tmp_path / "root", tmp_path / "a" / "outside" / "root"):
        outside.mkdir(parents=True)
        (outside / "x").write_text("outside\n")
    links = {
        "slash": "/",
        "slashes": "//",
        "ancestor": str(tmp_path),
        "parent": str(tmp_path / "a"),
        "elsewhere": str(tmp_path / "a" / "outside" / "root" / "x"),
        "dotdot": str(tmp_path / "a") + "/../root/x",
        # A ".." after the root's names is a step inside the view
        "inside": str(root / "sub") + "/../x",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)
    hostfs = HostFS(str(root))
    realroot = os.path.realpath(root)

    with monkeypatch.context() as patch:
        calls = _record_fs_calls(patch)
        # Never anything below "/" itself, so that even a lookup that went
        # there could only stat it
        for method in (hostfs.exists, hostfs.isdir):
            for hostpath in ("/slash", "/slashes"):
                with pytest.raises(ValueError, match="leaves the HostFS root"):
                    method(hostpath)
        nowhere = "/nonexistent-bluevm-hostfs-test"
        hostpaths = ["/slash" + nowhere, "/slashes" + nowhere, "/ancestor", "/ancestor/a/root/x"]
        hostpaths += ["/parent", "/parent/root/x", "/elsewhere", "/dotdot"]
        _assert_leaves_root(hostfs, hostpaths)
        assert hostfs.read_text("/inside") == "inside"
    assert os.path.join(realroot, "x") in calls
    assert _outside_calls(calls, realroot) == []


def test_bluevm_hostfs_symlink_dangling_outside(tmp_path):
    # Whether the target of a dangling link exists depends on the machine,
    # so a dangling link that points outside raises like any other
    root, outside = _root_and_outside(tmp_path)
    (root / "sys").mkdir()
    (root / "sys" / "abs").symlink_to(outside / "missing")
    (root / "sys" / "rel").symlink_to("../../nowhere/x")
    (root / "sys" / "inside").symlink_to("missing")
    hostfs = HostFS(str(root))

    _assert_leaves_root(hostfs, ["/sys/abs", "/sys/abs/x", "/sys/rel"])
    assert hostfs.readlink_basename("/sys/abs") == "missing"
    assert hostfs.readlink_basename("/sys/rel") == "x"
    # A dangling link inside the root is just missing
    assert not hostfs.exists("/sys/inside")
    assert not hostfs.isdir("/sys/inside")
    assert hostfs.read_text("/sys/inside", default="none") == "none"
    assert hostfs.listdir("/sys/inside") == []
    assert hostfs.readlink_basename("/sys/inside") == "missing"


def test_bluevm_hostfs_symlink_inside(tmp_path, monkeypatch):
    _guard_symlink_loops(monkeypatch)
    root, _outside = _root_and_outside(tmp_path)
    # A chain that ends inside: relative, absolute into the tree, relative
    (root / "data").mkdir()
    (root / "data" / "file").write_text("inside\n")
    (root / "c1").symlink_to("c2")
    (root / "c2").symlink_to(root / "c3")
    (root / "c3").symlink_to("data")
    # sysfs-like relative links: device -> devices tree, driver -> bus tree
    pcidir = root / "sys" / "devices" / "pci0000:00" / "0000:01:00.0"
    pcidir.mkdir(parents=True)
    (pcidir / "class").write_text("0x030000\n")
    (root / "sys" / "bus" / "pci" / "drivers" / "vfio-pci").mkdir(parents=True)
    (root / "sys" / "bus" / "pci" / "devices").mkdir()
    (root / "sys" / "bus" / "pci" / "devices" / "0000:01:00.0").symlink_to(
        "../../../devices/pci0000:00/0000:01:00.0"
    )
    (pcidir / "driver").symlink_to("../../../bus/pci/drivers/vfio-pci")
    # A symlink loop fails like a missing file
    (root / "loop_a").symlink_to("loop_b")
    (root / "loop_b").symlink_to("loop_a")
    # The root itself may be a symlink to the tree
    rootlink = tmp_path / "rootlink"
    rootlink.symlink_to(root)

    devdir = "/sys/bus/pci/devices/0000:01:00.0"
    for hostfs in (HostFS(str(root)), HostFS(str(rootlink))):
        assert hostfs.exists("/c1")
        assert hostfs.isdir("/c1")
        assert hostfs.listdir("/c1") == ["file"]
        assert hostfs.read_text("/c1/file") == "inside"
        assert hostfs.readlink_basename("/c1") == "c2"
        assert hostfs.readlink_basename("/c2") == "c3"
        assert hostfs.readlink_basename("/c1/file") is None

        assert hostfs.isdir(devdir)
        assert hostfs.read_text(devdir + "/class") == "0x030000"
        assert hostfs.isdir(devdir + "/driver")
        assert hostfs.readlink_basename(devdir + "/driver") == "vfio-pci"

        assert not hostfs.exists("/loop_a")
        assert not hostfs.isdir("/loop_a")
        assert hostfs.read_text("/loop_a/x") is None
        assert hostfs.listdir("/loop_a") == []
        assert hostfs.readlink_basename("/loop_a") == "loop_b"

        # The root is the top directory of the view, not a link in it
        assert hostfs.listdir("/") == ["c1", "c2", "c3", "data", "loop_a", "loop_b", "sys"]
        assert hostfs.readlink_basename("/") is None


def test_bluevm_hostfs_readlink_outside_link(tmp_path):
    # readlink_basename reads the link text and never follows the link:
    # the outside target is a link itself, so following would give "final"
    root, outside = _root_and_outside(tmp_path)
    (outside / "hop").symlink_to("final")
    (root / "abs").symlink_to(outside / "hop")
    (root / "rel").symlink_to("../outside/hop")
    hostfs = HostFS(str(root))

    assert hostfs.readlink_basename("/abs") == "hop"
    assert hostfs.readlink_basename("/rel") == "hop"
    _assert_leaves_root(hostfs, ["/abs", "/rel"])


def test_bluevm_hostfs_symlink_dotdot(tmp_path, monkeypatch):
    # As in the kernel, ".." goes to the parent of the directory reached so
    # far: ldir/../marker is sub/marker, not the marker next to ldir. "."
    # and "" are no steps. And a name that is not a directory, of any kind,
    # or is missing stops the lookup before any ".." after it.
    # pylint: disable=protected-access
    (tmp_path / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "sub" / "marker").write_text("kernel\n")
    (tmp_path / "marker").write_text("text\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "file").write_text("inside\n")
    os.mkfifo(tmp_path / "fifo")
    # Bound by a relative name: an AF_UNIX socket path has room for 108
    # bytes only, which a deep --basetemp would pass
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("sock")
    links = {
        "ldir": "sub/deep",
        "hop": "ldir/../marker",
        "dot": "sub/deep/./../marker",
        "empty": "sub/deep//../marker",
        "dotup": "sub/./../marker",
        "emptyup": "sub//../marker",
        "absdot": str(tmp_path / "sub") + "/./../marker",
        "notdir": "data/file/../file",
        "fifodir": "fifo/../data/file",
        "sockdir": "sock/../data/file",
        "slash": "data/file/",
        "abs_slash": str(tmp_path / "data" / "file") + "/",
        "gone": "missing/../data/file",
    }
    for name, target in links.items():
        (tmp_path / name).symlink_to(target)
    hostfs = HostFS(str(tmp_path))

    found = {"/hop": "kernel", "/dot": "kernel", "/empty": "kernel"}
    found.update({"/dotup": "text", "/emptyup": "text", "/absdot": "text"})
    for hostpath, text in found.items():
        assert hostfs.read_text(hostpath) == text
    failing = {
        "/notdir": errno.ENOTDIR,
        "/fifodir": errno.ENOTDIR,
        "/sockdir": errno.ENOTDIR,
        "/slash": errno.ENOTDIR,
        "/abs_slash": errno.ENOTDIR,
        "/gone": errno.ENOENT,
        "/nothing/x": errno.ENOENT,
    }
    for hostpath, errnum in failing.items():
        assert not hostfs.exists(hostpath)
        assert hostfs.read_text(hostpath) is None
        with pytest.raises(OSError) as error:
            hostfs._follow(hostpath)
        assert error.value.errno == errnum
        # The kernel's own lookup of the same paths fails the same way
        with pytest.raises(OSError) as kernel:
            os.stat(hostfs.path(hostpath))
        assert kernel.value.errno == errnum
    # "." and "" before ".." do not keep the lookup in the root either
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "dotclimb").symlink_to("./../marker")
    (tmp_path / "root" / "emptyclimb").symlink_to("sub//../../marker")
    (tmp_path / "root" / "sub").mkdir()
    (tmp_path / "root" / "absclimb").symlink_to(str(tmp_path / "root") + "//../marker")
    _assert_leaves_root(HostFS(str(tmp_path / "root")), ["/dotclimb", "/emptyclimb", "/absclimb"])


def test_bluevm_hostfs_symlink_loops(tmp_path, monkeypatch):
    # A symlink loop is ELOOP as in the kernel, a read error, and nothing
    # after it is followed. os.path.realpath() before Python 3.13 stopped at
    # the loop and collapsed the ".." after it as text, so esc_file led to
    # the outside secret through "evil".
    # pylint: disable=protected-access
    root, _outside = _root_and_outside(tmp_path)
    (root / "d").mkdir()
    links = {
        "loop_a": "loop_b",
        "loop_b": "loop_a",
        "evil": "../outside",
        "esc_file": "loop_a/../evil/secret",
        "esc_dir": "loop_a/../evil/drivers",
        "self": "self",
        # One name deeper on every turn, a loop through "..", a ring of three
        "grow": "grow/x",
        "d/l": "../d/l",
        "r1": "r2",
        "r2": "r3",
        "r3": "r1",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)
    hostfs = HostFS(str(root))

    loops = ["/esc_file", "/esc_dir", "/esc_dir/vfio-pci", "/self", "/grow", "/d/l", "/r1/x"]
    with monkeypatch.context() as patch:
        # The read methods never call os.path.realpath(): the Python version
        # does not matter
        _forbid_realpath(patch)
        _guard_symlink_loops(patch)
        for hostpath in loops:
            assert not hostfs.exists(hostpath)
            assert not hostfs.isdir(hostpath)
            assert hostfs.read_text(hostpath) is None
            assert hostfs.listdir(hostpath) == []
            with pytest.raises(OSError) as error:
                hostfs._follow(hostpath)
            assert error.value.errno == errno.ELOOP
        assert hostfs.readlink_basename("/esc_file") == "secret"
        assert hostfs.readlink_basename("/esc_dir/vfio-pci") is None
        _assert_leaves_root(hostfs, ["/evil/secret", "/evil/drivers/vfio-pci"])


def _chain(directory, prefix, count, target, absolute=()):
    """
    Make the symlinks prefix1 -> prefix2 -> ... -> prefix<count> -> target.
    The links numbered in ``absolute`` name the next one by its absolute
    path.
    """
    for i in range(1, count + 1):
        link = target if i == count else "%s%d" % (prefix, i + 1)
        if i != count and i in absolute:
            link = str(directory / link)
        (directory / ("%s%d" % (prefix, i))).symlink_to(link)
    return prefix + "1"


def test_bluevm_hostfs_symlink_hop_limit(tmp_path, monkeypatch):
    # As in the kernel, one lookup follows at most 40 symlinks in all,
    # absolute ones too. A lookup without that limit would never end on the
    # loops here: the guard makes it fail fast.
    # pylint: disable=protected-access
    _guard_symlink_loops(monkeypatch)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("ok\n")
    hostfs = HostFS(str(tmp_path))

    # Absolute loops, and chains of absolute links or of both kinds
    (tmp_path / "self").symlink_to(tmp_path / "self")
    (tmp_path / "ping").symlink_to(tmp_path / "pong")
    (tmp_path / "pong").symlink_to(tmp_path / "ping")
    target = str(tmp_path / "d" / "f")
    every, odd = range(1, 42), range(1, 42, 2)
    chains = {
        _chain(tmp_path, "abs", 40, target, absolute=every): "ok",
        _chain(tmp_path, "absover", 41, target, absolute=every): None,
        _chain(tmp_path, "mix", 40, target, absolute=odd): "ok",
        _chain(tmp_path, "mixover", 41, target, absolute=odd): None,
        _chain(tmp_path, "rel", 20, "abs21"): "ok",
        _chain(tmp_path, "relover", 21, "abs21"): None,
    }
    for name, text in chains.items():
        assert hostfs.read_text("/" + name) == text
    for hostpath in ("/self", "/ping", "/self/x", "/absover1", "/mixover1", "/relover1"):
        assert not hostfs.exists(hostpath)
        with pytest.raises(OSError) as error:
            hostfs._follow(hostpath)
        assert error.value.errno == errno.ELOOP
        with pytest.raises(OSError) as kernel:
            os.stat(hostfs.path(hostpath))
        assert kernel.value.errno == errno.ELOOP

    assert hostfs.read_text("/" + _chain(tmp_path, "a", 40, "d/f")) == "ok"
    assert hostfs.read_text("/" + _chain(tmp_path, "b", 41, "d/f")) is None
    # All symlinks of the path share the budget: 20 to the directory, then
    # 20 or 21 to the file in it
    dirlink = "/" + _chain(tmp_path, "x", 20, "d")
    assert hostfs.read_text(dirlink + "/" + _chain(tmp_path / "d", "y", 20, "f")) == "ok"
    over = dirlink + "/" + _chain(tmp_path / "d", "z", 21, "f")
    assert hostfs.read_text(over) is None
    with pytest.raises(OSError) as error:
        hostfs._follow(over)
    assert error.value.errno == errno.ELOOP
    # The last link is not followed by readlink_basename()
    assert hostfs.readlink_basename(over) == "z2"


def test_bluevm_hostfs_outside_untouched(tmp_path, monkeypatch):
    # Below a fake root, the read methods open, list, stat, lstat, readlink,
    # getxattr and access only the resolved root and paths below it, also on
    # the way to a ValueError: each step is checked before it is taken
    root, outside = _root_and_outside(tmp_path)
    (root / "data").mkdir()
    (root / "data" / "file").write_text("inside\n")
    rootlink = tmp_path / "rootlink"
    rootlink.symlink_to(root)
    links = {
        "inside": "data",
        "given": rootlink / "data",
        "rel": "../outside",
        "abs": outside / "drivers",
        "dangling": outside / "missing",
        "reenter": "../root/data",
        "loop_a": "loop_b",
        "loop_b": "loop_a",
        "evil": "../outside",
        "esc": "loop_a/../evil/secret",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)
    hostpaths = [
        "/",
        "/data/file",
        "/inside/file",
        "/given/file",
        "/rel",
        "/rel/secret",
        "/abs/vfio-pci",
        "/dangling",
        "/reenter/file",
        "/esc",
        "/evil/secret",
        "/missing/x",
    ]
    realroot = os.path.realpath(root)
    for hostfs in (HostFS(str(root)), HostFS(str(rootlink))):
        methods = [hostfs.exists, hostfs.isdir, hostfs.read_text, hostfs.listdir]
        methods.append(hostfs.readlink_basename)
        # The strict methods raise the read errors instead
        methods += [hostfs.read_bytes, hostfs.lstat, hostfs.readlink]
        methods += [hostfs.listdir_strict, hostfs.resolve, hostfs.walk]
        methods += _attribute_and_rights(hostfs)
        with monkeypatch.context() as patch:
            calls = _record_fs_calls(patch)
            for hostpath in hostpaths:
                for method in methods:
                    try:
                        method(hostpath)
                    except (ValueError, OSError):
                        pass
        assert os.path.join(realroot, "data", "file") in calls
        assert _outside_calls(calls, realroot) == []


def test_bluevm_hostfs_root_resolved_once(tmp_path):
    # The root is resolved when the HostFS is created and the read methods
    # walk from there: re-pointing a root symlink later does not move the
    # view, also not for absolute links through either spelling of the root
    first = tmp_path / "first"
    second = tmp_path / "second"
    for top in (first, second):
        (top / "sys").mkdir(parents=True)
        (top / "sys" / "name").write_text(top.name + "\n")
    (second / "sys" / "extra").write_text("second\n")
    rootlink = tmp_path / "rootlink"
    rootlink.symlink_to(first)
    (first / "real").symlink_to(first / "sys")
    (first / "given").symlink_to(rootlink / "sys")
    hostfs = HostFS(str(rootlink))
    rootlink.unlink()
    rootlink.symlink_to(second)

    for hostdir in ("/sys", "/real", "/given"):
        assert hostfs.read_text(hostdir + "/name") == "first"
        assert hostfs.listdir(hostdir) == ["name"]
        assert not hostfs.exists(hostdir + "/extra")
    assert hostfs.listdir("/") == ["given", "real", "sys"]


def _assert_no_symlink_in(path):
    """No name of the absolute ``path`` that exists is a symlink"""
    while path != os.sep:
        assert not os.path.islink(path), path
        path = os.path.dirname(path)


def test_bluevm_hostfs_root_like_kernel(tmp_path, monkeypatch):
    # The root path is resolved once, the way the kernel looks it up, so
    # the view does not depend on the Python version: os.path.realpath()
    # before 3.13 stopped at a symlink loop and collapsed a ".." after it
    # as text, and later versions still collapse it after the loop.
    # pylint: disable=protected-access
    _forbid_realpath(monkeypatch)
    _guard_symlink_loops(monkeypatch)
    real = tmp_path / "real"
    (real / "root" / "sys").mkdir(parents=True)
    (real / "root" / "sys" / "name").write_text("root\n")
    (tmp_path / "outside" / "sub").mkdir(parents=True)
    (tmp_path / "outside" / "secret").write_text("outside\n")
    (tmp_path / "file").write_text("file\n")
    x = tmp_path / "x"
    x.mkdir()
    links = {
        # An ancestor symlink, and "..", "." and "" in link targets
        "alias": str(real),
        "rel": "../real/./root//",
        "abs": str(tmp_path) + "//x/../real/root/",
        "deep": "alias/root/sys/..",
        # The kernel never gets past the loop, or past the file
        "loop": "loop",
        "l": "loop/../../outside",
        "m": "loop/../evil/sub",
        "evil": "../outside",
        "notdir": "../file/../real/root",
        "tofile": "../file",
        # Missing, and a ".." after it: the kernel cannot tell where it ends
        "gone": "missing/../real/root",
        "gone2": "missing/y/../real/root",
    }
    for name, target in links.items():
        (x / name).symlink_to(target)

    # ".." in the root path itself: after a symlink it goes up from the
    # link's target. The normalized path, which path() uses, leads to the
    # same directory here.
    ok = [
        x / "alias" / "root" / "sys" / "..",
        real / "root" / "sys" / "..",
        x / "rel" / "sys" / "..",
    ]
    for root in [real / "root", x / "alias" / "root", x / "rel", x / "abs", x / "deep"] + ok:
        hostfs = HostFS(str(root))
        assert hostfs.root == os.path.normpath(root)
        assert os.path.samestat(os.stat(hostfs._realroot), os.stat(root))
        _assert_no_symlink_in(hostfs._realroot)
        assert hostfs.read_text("/sys/name") == "root"
    failing = {
        x / "l": errno.ELOOP,
        x / "m": errno.ELOOP,
        x / "loop" / "..": errno.ELOOP,
        x / "notdir": errno.ENOTDIR,
        tmp_path / "file" / "root": errno.ENOTDIR,
        tmp_path / "file" / "..": errno.ENOTDIR,
        # A trailing "/" or "/." needs a directory (pathlib drops both)
        str(tmp_path / "file") + "/": errno.ENOTDIR,
        str(tmp_path / "file") + "/.": errno.ENOTDIR,
        str(x / "tofile") + "/": errno.ENOTDIR,
        x / "gone": errno.ENOENT,
        x / "gone2": errno.ENOENT,
        tmp_path / "missing" / ".." / "real" / "root": errno.ENOENT,
        tmp_path / "missing" / "y" / "..": errno.ENOENT,
        # Only a missing name stands for a root made later
        tmp_path / ("a" * 300): errno.ENAMETOOLONG,
        # The kernel checks the text before any lookup: an empty one, and
        # one of PATH_MAX bytes or more, also after a missing name or where
        # it would lead to "/"
        "": errno.ENOENT,
        _text_of_size(str(tmp_path / "missing"), 4096): errno.ENAMETOOLONG,
        "/" + "../" * 1365: errno.ENAMETOOLONG,
    }
    for root, errnum in failing.items():
        with pytest.raises(OSError) as kernel:
            os.stat(root)
        with pytest.raises(OSError) as error:
            HostFS(str(root))
        assert error.value.errno == kernel.value.errno == errnum
        assert not HostFS.leads_to_host_root(str(root))
    # One byte less is a root made later
    longest = _text_of_size(str(tmp_path / "missing"), 4095)
    with pytest.raises(FileNotFoundError):
        os.stat(longest)
    assert HostFS(longest).root == longest
    assert HostFS(longest).read_text("/x") is None
    # The normalized path leads elsewhere than the kernel goes: the kernel
    # finds the first two, but their text leads to a root made later or
    # through a file; for the last, the two places of a later root differ
    (tmp_path / "y").mkdir()
    (tmp_path / "y" / "alias").symlink_to(real)
    (tmp_path / "y" / "real").write_text("file\n")
    differ = [
        x / "alias" / ".." / "real" / "root",
        tmp_path / "y" / "alias" / ".." / "real" / "root",
    ]
    assert all(os.path.isdir(root) for root in differ)
    for root in differ + [x / "alias" / ".." / "new"]:
        with pytest.raises(ValueError, match="but the normalized path"):
            HostFS(str(root))

    # A relative root is made absolute without normalizing its text first
    monkeypatch.chdir(x)
    hostfs = HostFS("alias/root/sys/..")
    assert (hostfs.root, hostfs._realroot) == (str(x / "alias" / "root"), str(real / "root"))
    with pytest.raises(OSError) as error:
        HostFS("loop/..")
    assert error.value.errno == errno.ELOOP
    # The kernel finds tmp_path, the normalized path is x
    with pytest.raises(ValueError, match="but the normalized path"):
        HostFS("alias/..")
    # The kernel limits the text it is given, not the path with the cwd
    relative = _text_of_size("missing", 4095)
    with pytest.raises(FileNotFoundError):
        os.stat(relative)
    assert HostFS(relative).root == str(x / relative)
    with pytest.raises(OSError) as kernel:
        os.stat(relative + "n")
    with pytest.raises(OSError) as error:
        HostFS(relative + "n")
    assert error.value.errno == kernel.value.errno == errno.ENAMETOOLONG


def _text_of_size(base, size):
    """``base`` and names below it, ``size`` bytes long"""
    rest = size - len(os.fsencode(base))
    count = -(-rest // 201)
    lengths = [(rest - count) // count] * count
    for index in range((rest - count) % count):
        lengths[index] += 1
    text = base + "".join("/" + "n" * length for length in lengths)
    assert len(os.fsencode(text)) == size
    return text


def test_bluevm_hostfs_root_made_later(tmp_path, monkeypatch):
    # A root that does not exist yet stands for the path where it will be,
    # like the kernel would look it up then; until then nothing is found
    # pylint: disable=protected-access
    _forbid_realpath(monkeypatch)
    (tmp_path / "real").mkdir()
    x = tmp_path / "x"
    x.mkdir()
    (x / "alias").symlink_to(tmp_path / "real")
    (x / "dangling").symlink_to("later/./sub//")
    roots = {
        tmp_path / "late" / "a" / "b": tmp_path / "late" / "a" / "b",
        x / "alias" / "new": tmp_path / "real" / "new",
        x / "dangling": x / "later" / "sub",
    }
    for root, where in roots.items():
        hostfs = HostFS(str(root))
        assert hostfs._realroot == str(where)
        assert not hostfs.exists("/")
        assert hostfs.read_text("/f") is None
        assert hostfs.listdir("/") == []
        where.mkdir(parents=True)
        (where / "f").write_text("late\n")
        assert os.path.samestat(os.stat(root), os.stat(where))
        assert hostfs.read_text("/f") == "late"
        assert hostfs.listdir("/") == ["f"]
    # A root that is not a directory is refused until it is one
    filed = tmp_path / "filed"
    filed.write_text("f\n")
    hostfs = HostFS(str(filed))
    _assert_leaves_root(hostfs, ["/", "/f"])
    # Renamed, not removed: the new directory cannot reuse its inode
    os.rename(filed, tmp_path / "filed.old")
    filed.mkdir()
    (filed / "f").write_text("late\n")
    assert hostfs.read_text("/f") == "late"


def test_bluevm_hostfs_root_replaced(tmp_path, monkeypatch):
    # Before each lookup the read methods check the resolved root itself: a
    # directory, not a symlink, the same one as when it was first seen. A
    # root replaced later by a symlink or another directory, or made later
    # as a symlink, does not move the view; nothing but the root itself is
    # looked at. Once pinned, that also holds when a directory above the
    # root is replaced by a symlink.
    root, outside = _root_and_outside(tmp_path)
    (root / "secret").write_text("inside\n")
    (outside / "sub").mkdir()
    (outside / "sub" / "secret").write_text("outside\n")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "secret").write_text("other\n")
    dotted, above = tmp_path / "dotted", tmp_path / "above"
    for directory in (dotted, above):
        (directory / "sub").mkdir(parents=True)
    late, late_dir, late_slash = tmp_path / "late", tmp_path / "latedir", tmp_path / "lateslash"
    gone = tmp_path / "gone"
    gone.mkdir()
    replaced = HostFS(str(root))
    swapped = HostFS(str(tmp_path / "other"))
    # Pinned when the HostFS is created, also with a ".." in the root path
    swapped_dotdot = HostFS(str(dotted / "sub") + "/..")
    swapped_above = HostFS(str(above / "sub"))
    made_link = HostFS(str(late))
    made_dir = HostFS(str(late_dir))
    made_slash = HostFS(str(late_slash))
    removed = HostFS(str(gone))
    # First seen at its first read: pinned then
    late_dir.mkdir()
    (late_dir / "secret").write_text("late\n")
    assert made_dir.read_text("/secret") == "late"

    os.rename(root, str(root) + ".old")
    root.symlink_to(outside)
    os.rename(tmp_path / "other", tmp_path / "other.old")
    os.rename(str(root) + ".old", tmp_path / "other")
    os.rename(dotted, str(dotted) + ".old")
    dotted.mkdir()
    os.rename(above, str(above) + ".old")
    above.symlink_to(outside)
    late.symlink_to(outside)
    os.rename(late_dir, str(late_dir) + ".old")
    (tmp_path / "late.new").mkdir()
    os.rename(tmp_path / "late.new", late_dir)
    late_slash.symlink_to("/")
    gone.rmdir()

    # The reason says what the root is now: a symlink is refused as one,
    # whatever its inode number. The old directories still exist, so no
    # new one can have their inode numbers.
    symlink, other = "is a symlink or not a directory now", "is another directory now"
    views = {
        replaced: (root, symlink),
        swapped: (tmp_path / "other", other),
        swapped_dotdot: (dotted, other),
        swapped_above: (above / "sub", other),
        made_link: (late, symlink),
        made_dir: (late_dir, other),
    }
    for hostfs, (where, why) in views.items():
        with monkeypatch.context() as patch:
            calls = _record_fs_calls(patch)
            _assert_leaves_root(hostfs, ["/secret", "/"], why)
            with pytest.raises(ValueError, match=why):
                hostfs.readlink_basename("/secret")
        assert set(calls) == {str(where)}
    # Through a link to "/" too, the root is checked before anything else
    with monkeypatch.context() as patch:
        calls = _record_fs_calls(patch)
        for method in (made_slash.exists, made_slash.isdir):
            with pytest.raises(ValueError, match="symlink or not a directory"):
                method("/nonexistent-bluevm-hostfs-test")
    assert set(calls) == {str(late_slash)}
    # A root that is gone is a read error, like any missing name
    assert not removed.exists("/")
    assert removed.read_text("/x") is None
    assert removed.listdir("/") == []
    assert removed.readlink_basename("/x") is None


def _lstat_root_as(patch, root, **fields):
    """
    With the monkeypatch ``patch``, make os.lstat() of the path ``root``
    report the stat fields given by name (st_mode, st_ino, st_dev) instead
    of the real ones. Every other path is looked up as usual.
    """
    real = os.lstat

    def lstat(path, *args, **kwargs):
        st = real(path, *args, **kwargs)
        if path != root:
            return st
        values = list(st)
        for name, value in fields.items():
            values[getattr(stat, name.upper())] = value
        return os.stat_result(values)

    patch.setattr(os, "lstat", lstat)


def test_bluevm_hostfs_root_pinned(tmp_path, monkeypatch):
    # The pinned root must keep both its st_dev and its st_ino, and a
    # symlink or a file is refused even with the pinned numbers. A test
    # cannot make either on one filesystem: it takes another filesystem
    # with the same inode number, or a symlink that gets the inode number
    # of the removed root. So os.lstat() reports them for the root itself;
    # the paths below it are looked up as usual.
    # pylint: disable=protected-access
    (tmp_path / "secret").write_text("inside\n")
    hostfs = HostFS(str(tmp_path))
    st = os.lstat(tmp_path)
    changes = [
        ({"st_dev": st.st_dev + 1}, "is another directory now"),
        ({"st_ino": st.st_ino + 1}, "is another directory now"),
        ({"st_mode": stat.S_IFLNK | 0o777}, "is a symlink or not a directory now"),
        ({"st_mode": stat.S_IFREG | 0o644}, "is a symlink or not a directory now"),
    ]
    for fields, why in changes:
        with monkeypatch.context() as patch:
            _lstat_root_as(patch, hostfs._realroot, **fields)
            _assert_leaves_root(hostfs, ["/secret", "/"], why)
            with pytest.raises(ValueError, match=why):
                hostfs.readlink_basename("/secret")
        # The root as it really is, the pinned directory
        assert hostfs.read_text("/secret") == "inside"


def test_bluevm_hostfs_host_root_unresolved(tmp_path, monkeypatch):
    # The real root holds every path, so the read methods use path() as it
    # is and never resolve symlinks there: magic links such as
    # /proc/<pid>/fd/<n> keep working. A fake tree stands in for the real
    # root, so the tripwire stays armed and the real host is never read.
    # pylint: disable=protected-access
    hostfs = HostFS(str(tmp_path))
    hostfs._is_host_root = True
    hostpaths = ["/proc/self/fd/0", "/sys/bus/pci/devices/0000:01:00.0/driver", "/"]
    with monkeypatch.context() as patch:
        calls = _record_fs_calls(patch)
        for hostpath in hostpaths:
            assert hostfs._follow(hostpath) == hostfs.path(hostpath)
            assert hostfs._follow(hostpath, last=False) == hostfs.path(hostpath)
    assert not calls


def test_bluevm_hostfs_unusable_names(tmp_path, monkeypatch):
    # As with os.path.exists() and isdir(), a path with a NUL byte or with a
    # name that cannot be encoded (a lone surrogate) names no file, below a
    # fake root and below the real root (a fake tree stands in for it). The
    # other read methods refuse it like open() does. Both are checked before
    # normalizing, which would drop "\0/.." and leave a path to the root.
    # pylint: disable=protected-access
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "file").write_text("content\n")
    (tmp_path / "dir" / "link").symlink_to("file")
    fake = HostFS(str(tmp_path))
    real = HostFS(str(tmp_path))
    real._is_host_root = True
    hostpaths = ["/dir\0", "/dir/\0x", "/\0/..", "/dir/\0/../file", "/dir/\0/../link", "\0/.."]
    hostpaths += ["/\ud800", "/\ud800/..", "/dir/\ud800/../file", "\ud800/.."]
    # With both, the encoding fails first, wherever the NUL byte is
    hostpaths += ["/\ud800\0", "/dir/\0\ud800/../file"]
    for hostpath in hostpaths:
        # What open() does with the same text
        with pytest.raises(ValueError) as opened:
            with open(str(tmp_path) + "/" + hostpath, encoding="utf-8"):
                pass
        for hostfs in (fake, real):
            with monkeypatch.context() as patch:
                calls = _record_fs_calls(patch)
                assert not hostfs.exists(hostpath)
                assert not hostfs.isdir(hostpath)
                methods = [hostfs.read_text, hostfs.listdir, hostfs.readlink_basename]
                for method in methods + _attribute_and_rights(hostfs):
                    with pytest.raises(type(opened.value)) as error:
                        method(hostpath)
                    assert str(error.value).split(":")[-1] == str(opened.value).split(":")[-1]
            assert not calls


def test_bluevm_hostfs_undecodable_names(tmp_path):
    # A name with bytes that are not UTF-8 is a usable name: os.listdir()
    # gives each such byte as a lone surrogate ("\udcff" for 0xff) that
    # encodes back to it, and open() and os.path.exists() take it. So do
    # host paths, symlink targets and the root path.
    # pylint: disable=protected-access
    esc = os.fsencode(tmp_path / "esc")
    os.makedirs(esc + b"/\xff")
    with open(esc + b"/\xff/file", "w", encoding="utf-8") as f:
        f.write("escaped\n")
    os.symlink(b"\xff", esc + b"/rel")
    os.symlink(esc + b"/\xff", esc + b"/\xff/abs")
    name = os.fsdecode(b"\xff")
    assert name == "\udcff"
    hostfs = HostFS(str(tmp_path))
    assert os.path.exists(hostfs.path("/esc/" + name))
    assert hostfs.exists("/esc/" + name)
    assert hostfs.isdir("/esc/" + name)
    assert hostfs.listdir("/esc") == ["rel", name]
    assert hostfs.read_text("/esc/%s/file" % name) == "escaped"
    assert hostfs.read_text("/esc/rel/file") == "escaped"
    assert hostfs.readlink_basename("/esc/rel") == name
    # The root has such a name, also in an absolute target
    named = HostFS(str(tmp_path / "esc" / name))
    assert named._realroot == str(tmp_path / "esc" / name)
    assert named.listdir("/") == ["abs", "file"]
    assert named.read_text("/abs/file") == "escaped"


def test_bluevm_hostfs_root_unusable_names(tmp_path, monkeypatch):
    # A root path with a NUL byte or a name that cannot be encoded raises
    # when the HostFS is created, like the kernel's lookup with os.stat():
    # UnicodeEncodeError, checked first, or ValueError. Also after a missing
    # name, which is never looked up, and where normalizing would drop the
    # name: nothing is looked up at all.
    names = ["\0x", "missing/\0x", "missing/\0/..", "\ud800", "missing/\ud800"]
    names += ["missing/\ud800/..", "missing/\ud800\0", "missing/\0\ud800"]
    # Anywhere in the text: also after a ".."
    names += ["missing/../\0x", "missing/../\ud800"]
    monkeypatch.chdir(tmp_path)
    for root in [str(tmp_path) + "/" + name for name in names] + names:
        with pytest.raises(ValueError) as kernel:
            os.stat(root)
        with monkeypatch.context() as patch:
            calls = _record_fs_calls(patch)
            with pytest.raises(ValueError) as error:
                HostFS(root)
        assert not calls
        encoding = isinstance(kernel.value, UnicodeEncodeError)
        assert isinstance(error.value, UnicodeEncodeError) == encoding, repr(root)
        if encoding:
            # The same position in the same text: the root as given, not
            # made absolute first (the NUL message differs on purpose)
            assert str(error.value) == str(kernel.value)
        assert not HostFS.leads_to_host_root(root)
    # The text is checked before the working directory is needed, as
    # os.stat() does: also when the working directory was removed
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    for root in names:
        with pytest.raises(ValueError) as kernel:
            os.stat(root)
        with pytest.raises(ValueError) as error:
            HostFS(root)
        encoding = isinstance(kernel.value, UnicodeEncodeError)
        assert isinstance(error.value, UnicodeEncodeError) == encoding, repr(root)


def test_bluevm_hostfs_leads_to_host_root(tmp_path, monkeypatch):
    # The tripwire's test, without creating a HostFS: like the kernel, "//",
    # "/.." and symlinks to "/" are the real root too. Only the names of the
    # root path are looked up, never "/" itself or anything below it.
    (tmp_path / "rootlink").symlink_to("/")
    (tmp_path / "climb").symlink_to("../" * 64)
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "dir").mkdir()
    top = str(tmp_path)
    leading = ["/", "//", "/..", "/./", top + "/.." * 64, tmp_path / "rootlink"]
    leading += [top + "/climb", top + "/rootlink/..", top + "/dir/../rootlink"]
    # 4095 bytes, the longest text the kernel takes
    leading.append("/" + "../" * 1364 + "..")
    # A root the kernel cannot look up gives False: HostFS() raises for it,
    # here for a text of 4096 bytes
    others = [top, top + "/dir", top + "/missing/x", top + "/loop", top + "/loop/.."]
    others += ["", "/\0", "/\ud800", "/" + "../" * 1365]
    with monkeypatch.context() as patch:
        calls = _record_fs_calls(patch)
        patch.chdir(tmp_path)
        for root in leading + ["rootlink/..", "climb"]:
            assert HostFS.leads_to_host_root(root), root
        for root in others + ["dir", "loop"]:
            assert not HostFS.leads_to_host_root(root), root
    assert calls
    for path in calls:
        assert path != os.sep
        assert path == top or path.startswith(top + "/") or top.startswith(path + "/"), path


def _deny_tree(tmp_path):
    """
    A fake root with a path of each kind of hostrun.ROOT_ONLY_PATHS, paths
    next to them that no entry matches, and symlinks that lead into them
    """
    root = tmp_path / "root"
    entries = root / "boot" / "loader" / "entries"
    (entries / "sub").mkdir(parents=True)
    (entries / "a.conf").write_text("title A\n")
    (entries / "sub" / "b.conf").write_text("title B\n")
    (root / "boot" / "initramfs-6.1.img").write_bytes(b"image")
    (root / "boot" / "vmlinuz-6.1").write_bytes(b"kernel")
    (root / "boot" / "sub").mkdir()
    (root / "boot" / "sub" / "initramfs-6.1.img").write_bytes(b"nested")
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "usr" / "bin" / "bash").write_bytes(b"ELF")
    proc = root / "proc"
    (proc / "42" / "fd").mkdir(parents=True)
    (proc / "42" / "fd" / "0").write_text("")
    (proc / "42" / "exe").symlink_to("../../usr/bin/bash")
    (proc / "42" / "environ").write_bytes(b"A=1\0")
    (proc / "1").mkdir()
    (proc / "1" / "environ").write_bytes(b"B=2\0")
    (root / "links").mkdir()
    links = {
        "entries": "../boot/loader/entries",
        "conf": "../boot/loader/entries/a.conf",
        "up": "../boot/loader/entries/..",
        "image": "../boot/initramfs-6.1.img",
        "exe": "../proc/42/exe",
        "bash": "../usr/bin/bash",
    }
    for name, target in links.items():
        (root / "links" / name).symlink_to(target)
    return root


def _denied(method, hostpath):
    """A strict method raises PermissionError (EACCES) like the host"""
    with pytest.raises(PermissionError) as error:
        method(hostpath)
    assert error.value.errno == errno.EACCES
    assert error.value.filename == hostpath


def _root_only(method, hostpath):
    """A lenient method raises RootOnlyRead, a recorded harness violation"""
    with fakes.expect_violations("RootOnlyRead"):
        with pytest.raises(RootOnlyRead, match="readable by root only"):
            method(hostpath)


def _name_as_attribute(path, _name, follow_symlinks=True):
    """An os.getxattr() that gives the last name of the path it is asked about"""
    assert not follow_symlinks
    return os.fsencode(os.path.basename(path))


def test_bluevm_hostfs_deny_kinds(tmp_path):
    # The denying HostFS of an unprivileged HostEnv (T-NF-02): each kind
    # takes away what Fedora gives root only, at each step of the walk and
    # through symlinks too. A denied strict method raises PermissionError
    # like the host; a denied lenient method raises RootOnlyRead, because
    # it would turn "denied" into "missing". For may_open() it is a no.
    root = _deny_tree(tmp_path)
    hostfs = HostFS(str(root), deny=hostrun.ROOT_ONLY_PATHS, getxattr=_name_as_attribute)
    follow = [hostfs.read_bytes, hostfs.listdir_strict, hostfs.resolve, hostfs.walk]
    lenient = [hostfs.exists, hostfs.isdir, hostfs.read_text, hostfs.listdir]
    getxattr, may_open = _attribute_and_rights(hostfs)
    assert stat.S_ISDIR(hostfs.lstat("/").st_mode)
    assert getxattr("/") == b"root"
    assert may_open("/")
    assert hostfs.resolve("/") == "/"

    # "dir": the directory itself can be looked at, not listed
    entries = "/boot/loader/entries"
    assert stat.S_ISDIR(hostfs.lstat(entries).st_mode)
    assert hostfs.exists(entries)
    assert hostfs.isdir(entries)
    assert hostfs.resolve(entries) == entries
    assert hostfs.isdir("/links/entries")
    assert hostfs.listdir("/boot/loader") == ["entries"]
    assert may_open("/boot/loader")
    for hostpath in (entries, "/links/entries", "/proc/42/fd"):
        _denied(hostfs.listdir_strict, hostpath)
        _root_only(hostfs.listdir, hostpath)
        assert getxattr(hostpath) == os.fsencode(os.path.basename(hostpath))
        assert may_open(hostpath) is False
    assert hostfs.isdir("/proc/42/fd")
    # Nothing below it is reached, a missing name and ".." included
    below = [entries + name for name in ("/a.conf", "/sub", "/sub/b.conf", "/missing")]
    below += ["/proc/42/fd/0"]
    for hostpath in below:
        for method in follow + [hostfs.lstat, hostfs.readlink, getxattr]:
            _denied(method, hostpath)
        for method in lenient + [hostfs.readlink_basename]:
            _root_only(method, hostpath)
        assert may_open(hostpath) is False
    for hostpath in ("/links/conf", "/links/up"):
        for method in follow:
            _denied(method, hostpath)
        for method in lenient:
            _root_only(method, hostpath)
        # The link itself is not denied
        assert stat.S_ISLNK(hostfs.lstat(hostpath).st_mode)
        assert hostfs.readlink(hostpath).startswith("../boot/loader/entries/")
        assert getxattr(hostpath) == os.fsencode(os.path.basename(hostpath))

    # "file": looked at, not read; "*" never crosses "/"
    for hostpath in ("/boot/initramfs-6.1.img", "/links/image", "/proc/1/environ"):
        assert hostfs.exists(hostpath)
        assert not hostfs.isdir(hostpath)
        _denied(hostfs.read_bytes, hostpath)
        _root_only(hostfs.read_text, hostpath)
        assert getxattr(hostpath) == os.fsencode(os.path.basename(hostpath))
        assert may_open(hostpath) is False
    assert stat.S_ISREG(hostfs.lstat("/boot/initramfs-6.1.img").st_mode)
    assert hostfs.resolve("/links/image") == "/boot/initramfs-6.1.img"
    assert hostfs.read_bytes("/boot/vmlinuz-6.1") == b"kernel"
    assert hostfs.read_bytes("/boot/vmlinuz-6.1", 3) == b"ker"
    assert hostfs.read_bytes("/boot/vmlinuz-6.1", 300) == b"kernel"
    assert hostfs.read_bytes("/boot/sub/initramfs-6.1.img") == b"nested"
    assert hostfs.read_bytes("/proc/42/environ") == b"A=1\0"
    for hostpath in ("/boot/vmlinuz-6.1", "/boot/sub/initramfs-6.1.img", "/proc/42/environ"):
        assert may_open(hostpath) is True

    # "link": looked at, not read or followed
    exe = "/proc/42/exe"
    assert stat.S_ISLNK(hostfs.lstat(exe).st_mode)
    assert getxattr(exe) == b"exe"
    assert may_open(exe) is False
    for hostpath in (exe, "/links/exe"):
        for method in follow:
            _denied(method, hostpath)
        for method in lenient:
            _root_only(method, hostpath)
    _denied(hostfs.readlink, exe)
    _root_only(hostfs.readlink_basename, exe)
    assert hostfs.readlink("/links/exe") == "../proc/42/exe"
    assert hostfs.readlink_basename("/links/exe") == "exe"
    assert hostfs.read_bytes("/links/bash") == b"ELF"

    # Without a deny set, as in production, everything is read
    plain = HostFS(str(root))
    assert plain.listdir_strict(entries) == ["a.conf", "sub"]
    assert plain.read_bytes("/links/image") == b"image"
    assert plain.readlink_basename(exe) == "bash"
    assert plain.read_text(entries + "/sub/b.conf") == "title B"
    for hostpath in (entries, entries + "/a.conf", "/boot/initramfs-6.1.img"):
        assert plain.may_open(hostpath, os.R_OK) is True
    assert not fakes.violations()


def test_bluevm_hostfs_check_access(tmp_path, monkeypatch):
    # For code that reads host files without the HostFS (HostWriter,
    # TxStore, the labeler): the same deny set, on the normalized text
    root = _deny_tree(tmp_path)
    hostfs = HostFS(str(root), deny=hostrun.ROOT_ONLY_PATHS)
    plain = HostFS(str(root))
    entries = "/boot/loader/entries"
    table = {
        # hostpath: the accesses that are denied
        entries: ("list", "read"),
        entries + "/a.conf": ("stat", "list", "read"),
        entries + "/sub/b.conf": ("stat", "list", "read"),
        entries + "/../entries/a.conf": ("stat", "list", "read"),
        "/boot/initramfs-6.1.img": ("read",),
        "/proc/42/exe": ("list", "read"),
        "/proc/42/fd": ("list", "read"),
        "/proc/1/environ": ("read",),
        "/run/bluevm/hugepages/pages": ("stat", "list", "read"),
        "/run/bluevm/x.lock": ("read",),
        # Not matched: parents, neighbours, "*" across "/", and symlinks,
        # which those callers refuse on the way
        "/": (),
        "/boot/loader": (),
        entries + "/..": (),
        "/boot/vmlinuz-6.1": (),
        "/boot/sub/initramfs-6.1.img": (),
        "/proc/42/environ": (),
        "/run/bluevm/sub/x.lock": (),
        "/links/conf": (),
    }
    for hostpath, denied in table.items():
        for access in ("stat", "list", "read"):
            plain.check_access(hostpath, access)
            if access in denied:
                _denied(lambda path, access=access: hostfs.check_access(path, access), hostpath)
            else:
                hostfs.check_access(hostpath, access)
    for checker in (hostfs, plain):
        with pytest.raises(ValueError, match="Unknown access"):
            checker.check_access(entries, "write")

    # Bad deny sets
    for deny, message in [
        ([("/x", "socket")], "Unknown kind"),
        ([("x", hostfsmod.DENY_DIR)], "not an absolute host path"),
    ]:
        with pytest.raises(ValueError, match=message):
            HostFS(str(root), deny=deny)
    # A deny set needs a fake root. Shown without looking anything up: the
    # walk is replaced by one that leads to "/", outside the test suite.
    monkeypatch.setattr(hostfsmod, "tripwire_armed", lambda: False)
    monkeypatch.setattr(HostFS, "_resolve", lambda *_args: os.sep)
    with pytest.raises(ValueError, match="needs a fake root"):
        HostFS(str(root), deny=[("/x", hostfsmod.DENY_DIR)])


def test_bluevm_hostfs_resolve(tmp_path, monkeypatch):
    # resolve() gives the host path a path leads to, every symlink followed,
    # with the read errors of the walk and ValueError for an escape
    # pylint: disable=protected-access
    root, outside = _root_and_outside(tmp_path)
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "usr" / "bin" / "bash").write_text("")
    rootlink = tmp_path / "rootlink"
    rootlink.symlink_to(root)
    links = {
        "rel": "usr/bin",
        "abs": root / "usr" / "bin",
        "given": rootlink / "usr",
        "chain": "rel/../bin/bash",
        "up": "usr/..",
        "climb": "../../..",
        "esc": "../outside",
        "absesc": outside / "drivers",
        "top": "/",
        "loop": "loop",
        "dangling": "missing",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)
    expected = {
        "/": "/",
        "": "/",
        "/usr/bin/bash": "/usr/bin/bash",
        "/usr/bin/../bin": "/usr/bin",
        "/rel": "/usr/bin",
        "/rel/bash": "/usr/bin/bash",
        "/abs/bash": "/usr/bin/bash",
        "/chain": "/usr/bin/bash",
        "/up": "/",
    }
    realroot = os.path.realpath(root)
    for hostfs in (HostFS(str(root)), HostFS(str(rootlink))):
        with monkeypatch.context() as patch:
            calls = _record_fs_calls(patch)
            for hostpath, result in expected.items():
                assert hostfs.resolve(hostpath) == result, hostpath
            # An absolute target through the root as given
            given = {"/given/bin": "/usr/bin"} if hostfs.root == str(rootlink) else {}
            for hostpath, result in given.items():
                assert hostfs.resolve(hostpath) == result, hostpath
            refused = [
                ("/esc", "'..' climbs above it"),
                ("/climb", "'..' climbs above it"),
                ("/absesc", "points outside"),
                ("/top", "points outside"),
            ]
            if not given:
                refused.append(("/given/bin", "points outside"))
            for hostpath, why in refused:
                with pytest.raises(ValueError, match="leaves the HostFS root.*" + why):
                    hostfs.resolve(hostpath)
            for hostpath, error in [
                ("/loop", errno.ELOOP),
                ("/dangling", errno.ENOENT),
                ("/usr/missing/x", errno.ENOENT),
                ("/usr/bin/bash/x", errno.ENOTDIR),
            ]:
                with pytest.raises(OSError) as raised:
                    hostfs.resolve(hostpath)
                assert raised.value.errno == error
        assert _outside_calls(calls, realroot) == []

    # At the real root "/.." is "/": a fake tree stands in for it
    real = HostFS(str(root))
    real._is_host_root = True
    assert real.resolve("/climb") == "/"
    assert real.resolve("/climb/usr/bin") == "/usr/bin"
    assert real.walk("/climb/usr/bin") == ("/usr/bin", ["/"] * 5 + ["/usr"])


def test_bluevm_hostfs_walk(tmp_path):
    # walk() adds every directory in which the walk looked a name up, in
    # its order: the directories of the links on the way are among them
    root = tmp_path / "root"
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "usr" / "bin" / "setfiles").write_text("")
    (root / "srv" / "open").mkdir(parents=True)
    links = {
        "usr/sbin": "bin",
        "usr/bin/restorecon": "setfiles",
        "srv/open/bin": root / "usr" / "sbin",
        "far": "srv/open/bin/restorecon",
        "up": "srv/open/../../usr",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)
    hostfs = HostFS(str(root))
    expected = {
        "/": ("/", []),
        "/usr": ("/usr", ["/"]),
        "/usr/bin/setfiles": ("/usr/bin/setfiles", ["/", "/usr", "/usr/bin"]),
        "/usr/bin/restorecon": ("/usr/bin/setfiles", ["/", "/usr", "/usr/bin", "/usr/bin"]),
        "/usr/sbin/restorecon": (
            "/usr/bin/setfiles",
            ["/", "/usr", "/usr", "/usr/bin", "/usr/bin"],
        ),
        "/far": (
            "/usr/bin/setfiles",
            ["/", "/", "/srv", "/srv/open", "/", "/usr", "/usr", "/usr/bin", "/usr/bin"],
        ),
        "/up": ("/usr", ["/", "/", "/srv", "/srv/open", "/srv", "/"]),
    }
    for hostpath, result in expected.items():
        assert hostfs.walk(hostpath) == result, hostpath
        assert hostfs.resolve(hostpath) == result[0], hostpath
    for hostpath in ("/missing", "/usr/bin/setfiles/x"):
        with pytest.raises(OSError):
            hostfs.walk(hostpath)


def test_bluevm_hostfs_getxattr_no_follow(tmp_path, monkeypatch):
    # The attribute belongs to the last name itself, never to the target of
    # a link; the directories above it are followed, inside the root only
    root, outside = _root_and_outside(tmp_path)
    (root / "shm").mkdir()
    (root / "shm" / "file").write_text("inside\n")
    links = {
        "shm/link": "file",
        "shm/dangling": "missing",
        "shm/out": outside / "secret",
        "dir": "shm",
        "esc": "../outside",
        "loop": "loop",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)

    # The real one. The kernel gives "user" attributes only to files and
    # directories, so the links have none, whatever their targets have.
    hostfs = HostFS(str(root))
    without = ["/shm/link", "/shm/dangling", "/shm/out"]
    try:
        os.setxattr(root / "shm" / "file", "user.bluevm", b"value\0")
    except OSError:
        # This filesystem has no such attributes at all
        without += ["/shm/file", "/dir/file"]
    else:
        assert hostfs.getxattr("/shm/file", "user.bluevm") == b"value\0"
        assert hostfs.getxattr("/dir/file", "user.bluevm") == b"value\0"
    codes = [(hostpath, (errno.ENODATA, errno.ENOTSUP)) for hostpath in without]
    codes += [("/shm/missing", (errno.ENOENT,)), ("/shm/file/x", (errno.ENOTDIR,))]
    for hostpath, expected in codes:
        with pytest.raises(OSError) as error:
            hostfs.getxattr(hostpath, "user.bluevm")
        assert error.value.errno in expected, hostpath

    asked = []

    def recorder(source):
        def getxattr(path, name, follow_symlinks=True):
            asked.append((source, path, name, follow_symlinks))
            if name == "user.none":
                raise OSError(errno.ENODATA, os.strerror(errno.ENODATA), path)
            return b"label\0"

        return getxattr

    # A stand-in for tests, else os.getxattr() as it is at the time of the call
    replaced = HostFS(str(root), getxattr=recorder("given"))
    monkeypatch.setattr(os, "getxattr", recorder("os"))
    shm = os.path.join(os.path.realpath(root), "shm")
    for source, view in (("os", hostfs), ("given", replaced)):
        for hostpath in ("/shm/file", "/shm/link", "/shm/dangling", "/shm/out", "/dir/link"):
            assert view.getxattr(hostpath, "security.selinux") == b"label\0"
            path = os.path.join(shm, os.path.basename(hostpath))
            assert asked.pop() == (source, path, "security.selinux", False)
        with pytest.raises(OSError) as error:
            view.getxattr("/shm/file", "user.none")
        assert error.value.errno == errno.ENODATA
        asked.clear()
        # The read errors of the walk, and the way out of the root
        for hostpath, code in [("/missing/x", errno.ENOENT), ("/loop/x", errno.ELOOP)]:
            with pytest.raises(OSError) as error:
                view.getxattr(hostpath, "security.selinux")
            assert error.value.errno == code
        with pytest.raises(ValueError, match="leaves the HostFS root"):
            view.getxattr("/esc/secret", "security.selinux")
        assert not asked


def test_bluevm_hostfs_may_open(tmp_path, monkeypatch):
    # The answer that open() would give this user, who may be root, without
    # opening anything
    root, outside = _root_and_outside(tmp_path)
    path = root / "file"
    path.write_text("inside\n")
    os.mkfifo(root / "fifo")
    links = {
        "link": "file",
        "dangling": "missing",
        "out": outside / "secret",
        "dir": ".",
        "esc": "../outside",
        "loop": "loop",
    }
    for name, target in links.items():
        (root / name).symlink_to(target)
    both = os.R_OK | os.W_OK
    flags = {os.R_OK: os.O_RDONLY, os.W_OK: os.O_WRONLY, both: os.O_RDWR}
    answers = []
    for mode in (0o600, 0o400, 0o200, 0o000):
        path.chmod(mode)
        for rights, flag in flags.items():
            try:
                os.close(os.open(path, flag))
                answers.append((mode, rights, True))
            except PermissionError:
                answers.append((mode, rights, False))
    assert (0o600, both, True) in answers

    def opened(name, *_args, **_kwargs):
        raise AssertionError("%s was opened" % (name,))

    hostfs = HostFS(str(root))
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", opened)
        patch.setattr(hostfsmod, "open", opened, raising=False)
        for mode, rights, allowed in answers:
            path.chmod(mode)
            assert hostfs.may_open("/file", rights) is allowed, (oct(mode), rights)
        path.chmod(0o600)
        assert hostfs.may_open("/dir/file", both) is True
        # Opening a FIFO could block
        assert hostfs.may_open("/fifo", both) is True
        # A link is not followed, and its own rights mean nothing
        for hostpath in ("/link", "/dangling", "/out", "/loop", "/dir/link"):
            assert hostfs.may_open(hostpath, os.R_OK) is False, hostpath
        for hostpath in ("/missing", "/missing/x", "/file/x", "/loop/x"):
            assert hostfs.may_open(hostpath, os.R_OK) is False, hostpath
        with pytest.raises(ValueError, match="leaves the HostFS root"):
            hostfs.may_open("/esc/secret", os.R_OK)
        # os.O_RDONLY is os.F_OK, which every file has
        for mode in (os.O_RDONLY, os.X_OK, os.R_OK | os.X_OK, both | os.X_OK, 8, None):
            with pytest.raises(ValueError, match="Unknown mode"):
                hostfs.may_open("/file", mode)

    # os.access() itself does not follow a link either: when the file becomes
    # one in between, nothing outside the root is asked about
    asked = []
    for answer in (True, False):

        def access(name, mode, answer=answer, **kwargs):
            asked.append((name, mode, kwargs))
            return answer

        with monkeypatch.context() as patch:
            patch.setattr(os, "access", access)
            assert hostfs.may_open("/dir/file", both) is answer
    local = os.path.join(os.path.realpath(root), "file")
    assert asked == [(local, both, {"follow_symlinks": False})] * 2


#####################
# Local-host policy #
#####################


class _PolicyConn:
    """Stand-in VirtinstConnection with the flags the policy reads"""

    def __init__(self, remote=False, test=False, really_test=False):
        self._remote = remote
        self._test = test
        self._really_test = really_test

    def is_remote(self):
        return self._remote

    def is_test(self):
        return self._test

    def is_really_test(self):
        return self._really_test


class _VMMConn:
    """Like virt-manager's vmmConnection: get_backend(), no is_really_test()"""

    def __init__(self, backend):
        self._backend = backend

    def get_backend(self):
        return self._backend

    def is_remote(self):
        return self._backend.is_remote()

    def is_test(self):
        return self._backend.is_test()


def test_bluevm_local_hostfs_policy(tmp_path, monkeypatch):
    fake = HostFS(str(tmp_path))
    built = []

    def recording_hostfs(*args, **kwargs):
        built.append((args, kwargs))
        return fake

    # Installed before the first call: nothing here can reach the real host
    monkeypatch.setattr(hostfsmod, "HostFS", recording_hostfs)

    # A local connection to a real driver reads the real root: HostFS()
    local = _PolicyConn()
    assert hostfsmod.local_hostfs(local) is fake
    assert hostfsmod.local_hostfs(_VMMConn(local)) is fake
    assert built == [((), {}), ((), {})]

    # Remote and test-driver connections never read host files. test=True
    # alone is a test driver opened through libvirt's default URI.
    others = [
        _PolicyConn(remote=True),
        _PolicyConn(really_test=True),
        _PolicyConn(test=True),
        _PolicyConn(remote=True, really_test=True),
    ]
    for conn in others:
        assert hostfsmod.local_hostfs(conn) is None
        assert hostfsmod.local_hostfs(_VMMConn(conn)) is None

    # A HostFS passed by the caller always wins
    injected = HostFS(str(tmp_path / "injected"))
    for conn in [local] + others:
        assert hostfsmod.local_hostfs(conn, injected) is injected
        assert hostfsmod.local_hostfs(_VMMConn(conn), hostfs=injected) is injected
    assert len(built) == 2


def test_bluevm_connection_helpers():
    local = _PolicyConn()
    assert hostfsmod.connection_backend(local) is local
    assert hostfsmod.connection_backend(_VMMConn(local)) is local
    assert not hostfsmod.is_test_connection(local)
    assert hostfsmod.is_test_connection(_VMMConn(_PolicyConn(test=True)))

    # Real test-driver connections: a plain test URI, and a magic URI that
    # advertises qemu:///system (is_test() is False there)
    plain = utils.URIs.open_testdefault_cached()
    magic = utils.URIs.openconn(utils.URIs.kvm_x86)
    assert (plain.is_test(), plain.is_really_test()) == (True, True)
    assert (magic.is_test(), magic.is_really_test()) == (False, True)
    for conn in (plain, magic):
        # A VirtinstConnection has no get_backend(): it is its own backend
        assert hostfsmod.connection_backend(conn) is conn
        assert hostfsmod.is_test_connection(conn)
        assert hostfsmod.local_hostfs(conn) is None
