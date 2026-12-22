# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/diskusers.py (Phase 3, slice W1b): the comparison
of storage paths, and that the wizard and Start Over share one search. What
disk_users() finds is tested where it matters, in test_bluevm_wizard.py and
test_bluevm_provisioning.py. Only libvirt test-driver connections and files
under tmp_path are used.
"""

import ast
import contextlib
import glob
import os
import stat
import subprocess
import sys

import libvirt
import pytest

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_propcheck import KNOWN_UNMAINTAINED
from tests.bluevm_testutil import (
    EXISTING_DISK,
    IMAGES,
    VARIANT_MAIN,
    VARIANT_REMOTE,
    counting,
    forbid_real_access,
    libvirt_error,
    wizard_conn,
)

from virtinst.bluevm import diskusers, provisioning, wizard
from virtinst.bluevm.diskusers import (
    disk_users,
    is_host_device,
    is_within,
    same_file,
    storage_path,
    volume_at,
)

both_connections = pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])


@pytest.fixture(autouse=True)
def _forbid_real_access_fixture(monkeypatch):
    """T-09: no test reaches upstream's real path access check or fix"""
    forbid_real_access(monkeypatch)


@contextlib.contextmanager
def _no_lookups():
    """Fail the test when it looks up a path on this computer in here"""

    def fail(*args, **_kwargs):
        pytest.fail("a path was looked up on this computer: %r" % (args,))

    with pytest.MonkeyPatch.context() as patch:
        for name in ("stat", "lstat", "readlink"):
            patch.setattr(os, name, fail)
        for name in ("realpath", "samefile"):
            patch.setattr(os.path, name, fail)
        yield


#########
# Paths #
#########


@both_connections
def test_bluevm_diskusers_same_file_text(variant):
    """Extra slashes and dots do not make another file, on any connection"""
    conn = wizard_conn(variant)
    for first, second, same in (
        ("/no-such/a", "/no-such/a", True),
        ("/no-such/a", "//no-such/a", True),
        ("/no-such/a", "///no-such/a", True),
        ("/no-such/a", "/no-such//a", True),
        ("/no-such/a", "/no-such/./a", True),
        ("/no-such/a", "/no-such/b/../a", True),
        ("/no-such/a", "/no-such/a/", True),
        ("/no-such/a", "/no-such/b", False),
        ("/no-such/a", "/no-such/a.bak", False),
        ("/no-such/a", "/x/no-such/a", False),
        ("/no-such/a", "/no-such", False),
        ("/no-such/a", "/no-such/A", False),
    ):
        for pair in ((first, second), (second, first)):
            assert same_file(conn, *pair) is same, pair


def test_bluevm_diskusers_same_file_links(tmp_path):
    """A link is followed on this computer, also to a file that is missing"""
    images = tmp_path / "images"
    images.mkdir()
    (images / "disk.qcow2").write_bytes(b"data")
    (images / "other.qcow2").write_bytes(b"data")
    (tmp_path / "folder").symlink_to(images)
    (tmp_path / "file.qcow2").symlink_to(images / "disk.qcow2")
    (tmp_path / "chain.qcow2").symlink_to(tmp_path / "file.qcow2")
    (tmp_path / "dangling.qcow2").symlink_to(images / "gone.qcow2")
    os.link(images / "disk.qcow2", tmp_path / "hard.qcow2")
    disk = str(images / "disk.qcow2")
    same = [
        (disk, str(tmp_path / name))
        for name in ("folder/disk.qcow2", "file.qcow2", "chain.qcow2", "hard.qcow2")
    ]
    gone = str(images / "gone.qcow2")
    same += [(gone, str(tmp_path / name)) for name in ("dangling.qcow2", "folder/gone.qcow2")]
    different = [
        (disk, str(tmp_path / name))
        for name in ("folder/other.qcow2", "folder/gone.qcow2", "dangling.qcow2", "images")
    ]
    conn = wizard_conn()
    for pairs, expected in ((same, True), (different, False)):
        for first, second in pairs:
            for pair in ((first, second), (second, first)):
                assert same_file(conn, *pair) is expected, pair

    remote = wizard_conn(VARIANT_REMOTE)
    with _no_lookups():
        for first, second in same + different:
            assert not same_file(remote, first, second), (first, second)


def test_bluevm_diskusers_is_within():
    for path, folder, within in (
        ("/dev", "/dev", True),
        ("/dev/shm", "/dev", True),
        ("//dev/shm", "/dev", True),
        ("/dev//shm/x", "//dev/", True),
        ("/x", "/", True),
        ("/devel", "/dev", False),
        ("/dev/../x", "/dev", False),
        ("/x/dev/y", "/dev", False),
        ("/", "/dev", False),
    ):
        with _no_lookups():
            assert is_within(path, folder) is within, (path, folder)


def test_bluevm_diskusers_is_host_device(tmp_path, monkeypatch):
    """SAF-01: a device under any of its names, and nothing else"""
    link = tmp_path / "link.img"
    link.symlink_to("/dev/bluevm-no-such-disk")
    folder = tmp_path / "devices"
    folder.symlink_to("/dev")
    image = tmp_path / "image.img"
    image.write_bytes(b"data")
    devices = ["/dev", "/dev/sdz9", "//dev/sdz9", "/dev//sdz9", "/dev/./sdz9", "/x/../dev/sdz9"]
    links = [str(link), str(folder / "sdz9")]
    others = ["/devel/x", "/dev/../x", "/x/dev/sdz9", str(image), str(tmp_path / "gone")]
    for path in devices + links:
        assert is_host_device(path, False), path
    for path in others:
        assert not is_host_device(path, False), path
    # A device node elsewhere; making a real one needs root
    for kind in ("S_ISBLK", "S_ISCHR"):
        with monkeypatch.context() as patch:
            patch.setattr(stat, kind, stat.S_ISREG)
            assert is_host_device(str(image), False)
            assert not is_host_device(str(tmp_path / "gone"), False)

    with _no_lookups():
        for path in devices:
            assert is_host_device(path, True), path
        for path in links + others:
            assert not is_host_device(path, True), path


def test_bluevm_diskusers_volume_at():
    conn = wizard_conn()
    assert volume_at(conn, EXISTING_DISK).key() == EXISTING_DISK
    # No volume, a volume of a stopped pool, and a path that is not UTF-8
    for path in (IMAGES + "gone.qcow2", "/bluevm-offline/x.qcow2", IMAGES + "\udcff"):
        assert volume_at(conn, path) is None, path


def test_bluevm_diskusers_storage_path(tmp_path, monkeypatch):
    """The form that build_guest() looks up, and that the record and the checks compare"""
    conn = wizard_conn()
    remote = wizard_conn(VARIANT_REMOTE)
    url = "https://example.com/win11.iso"
    cases = (
        (None, None, None),
        ("", None, None),
        (EXISTING_DISK, EXISTING_DISK, EXISTING_DISK),
        ("file://" + EXISTING_DISK, EXISTING_DISK, EXISTING_DISK),
        (url, url, url),
        ("x.iso", str(tmp_path / "x.iso"), "x.iso"),
        ("/images/../x.iso", "/x.iso", "/images/../x.iso"),
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        for path, local, far in cases:
            assert storage_path(conn, path) == local, path
            assert storage_path(remote, path) == far, path

    # The path of a volume stays as it is, for example in a network pool
    volume = conn.storageVolLookupByPath(EXISTING_DISK)
    monkeypatch.setattr(conn, "storageVolLookupByPath", {"images/win11": volume}.__getitem__)
    assert storage_path(conn, "images/win11") == "images/win11"


def test_bluevm_diskusers_storage_path_asks_little(monkeypatch):
    """
    volume_at() hides a libvirt error. disk_users() must not, so libvirt is
    asked only about a path whose form depends on the answer
    """
    conn = wizard_conn()
    lookups = counting(conn, "storageVolLookupByPath", monkeypatch)
    assert storage_path(conn, EXISTING_DISK) == EXISTING_DISK
    assert storage_path(conn, IMAGES + "new.qcow2") == IMAGES + "new.qcow2"
    assert disk_users(conn, EXISTING_DISK) == diskusers.DiskUsers([], [], False)
    assert lookups.count == 0
    assert storage_path(conn, IMAGES + "/existing.qcow2") == EXISTING_DISK
    assert lookups.calls == [(IMAGES + "/existing.qcow2",)]


##############
# Disk users #
##############


_LISTS = ["fetch_all_domains", "fetch_all_pools", "fetch_all_vols"]


@both_connections
@pytest.mark.parametrize("call", _LISTS)
def test_bluevm_diskusers_error_is_no_answer(monkeypatch, variant, call):
    """No answer of libvirt does not mean that nobody uses the image"""
    conn = wizard_conn(variant)

    def fail():
        raise libvirt_error()

    monkeypatch.setattr(conn, call, fail)
    for fresh in (False, True):
        with pytest.raises(libvirt.libvirtError):
            disk_users(conn, EXISTING_DISK, fresh=fresh)


def test_bluevm_diskusers_fresh(monkeypatch):
    """
    Start Over and the last check of Create ask libvirt for its lists again.
    The wizard also searches at every page check, and there it uses the lists
    that the connection has
    """
    conn = wizard_conn()
    own = {name: getattr(conn, name)() for name in _LISTS}
    before = {name: list(objects) for name, objects in own.items()}
    for name, objects in own.items():
        monkeypatch.setattr(conn, name, lambda objects=objects: objects)
    conn.defineXML(
        "<domain type='test'><name>new-vm</name><memory>1048576</memory><os><type>hvm</type></os>"
        "<devices><disk type='file' device='disk'><source file='%s'/>"
        "<target dev='vda' bus='virtio'/></disk></devices></domain>" % EXISTING_DISK
    )
    asked = [
        counting(conn, name, monkeypatch) for name in ("listAllDomains", "listAllStoragePools")
    ]
    assert not disk_users(conn, EXISTING_DISK).names
    assert [calls.count for calls in asked] == [0, 0]
    assert disk_users(conn, EXISTING_DISK, fresh=True).names == ["new-vm"]
    assert [calls.count for calls in asked] == [1, 1]
    # The lists belong to the connection
    assert own == before


_SNAP = IMAGES + "snap.qcow2"
_TOP = IMAGES + "top.qcow2"


class _Volume:
    """A listed volume. It fails the test when a search does not end"""

    def __init__(self, path, backing_store):
        self.backing_store = backing_store
        self._path = path
        self._reads = 0

    @property
    def target_path(self):
        self._reads += 1
        if self._reads > 50:
            pytest.fail("the search does not end")
        return self._path


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize(
    "vols",
    [
        pytest.param([(EXISTING_DISK, EXISTING_DISK)], id="itself"),
        pytest.param([(_SNAP, EXISTING_DISK), (EXISTING_DISK, _SNAP)], id="each-other"),
        # The same file, written with one more slash
        pytest.param(
            [(_SNAP, "/" + EXISTING_DISK), ("/" + EXISTING_DISK, _SNAP)], id="other-spelling"
        ),
        # An old and a new list can have an image twice
        pytest.param([(_SNAP, EXISTING_DISK), (_TOP, _SNAP), (_SNAP, _TOP)], id="further-on"),
    ],
)
def test_bluevm_diskusers_backing_loop(monkeypatch, vols, fresh):
    """W1B-6: the images that are built on the disk lead back to one of them"""
    conn = wizard_conn()
    listed = [_Volume(*vol) for vol in vols]
    monkeypatch.setattr(conn, "fetch_all_vols", lambda: listed)
    assert disk_users(conn, EXISTING_DISK, fresh=fresh) == diskusers.DiskUsers([], [], True)


def test_bluevm_diskusers_backing_loop_of_lists(monkeypatch):
    """The other image was built on the disk before, and now it is the other way round"""
    conn = wizard_conn()
    monkeypatch.setattr(conn, "fetch_all_vols", lambda: [_Volume(_SNAP, EXISTING_DISK)])
    pool = conn.storagePoolLookupByName("default")
    pool.storageVolLookupByName("existing.qcow2").delete(0)
    pool.createXML(
        "<volume><name>existing.qcow2</name><capacity>1024</capacity>"
        "<backingStore><path>%s</path><format type='qcow2'/></backingStore></volume>" % _SNAP,
        0,
    )
    for path in (EXISTING_DISK, _SNAP):
        assert disk_users(conn, path, fresh=True) == diskusers.DiskUsers([], [], True)


def test_bluevm_diskusers_one_search():
    """
    The wizard and Start Over use this search. Upstream's own compares only
    the text of a path, so no other blueVM module may call it
    """
    assert wizard.disk_users is disk_users
    assert wizard.DiskUsers is diskusers.DiskUsers
    assert provisioning.disk_users is disk_users
    upstream = {"path_in_use_by", "paths_in_use_by", "is_conflict_disk", "get_volmap"}
    users = set()
    for folder in ("virtinst", "virtManager"):
        for path in glob.glob(os.path.join(utils.TOPDIR, folder, "bluevm", "*.py")):
            relpath = os.path.relpath(path, utils.TOPDIR)
            if relpath in KNOWN_UNMAINTAINED:
                continue
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=relpath)
            names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            if names & upstream:
                users.add(relpath)
    assert users == {"virtinst/bluevm/diskusers.py"}


def test_bluevm_diskusers_import_hygiene():
    """The pure module loads neither virtManager nor Gtk, and no other blueVM module"""
    code = (
        "import sys\n"
        "import virtinst.bluevm.diskusers\n"
        "bad = [name for name in sys.modules if name == 'virtManager'\n"
        "       or name.startswith('virtManager.') or name == 'gi.repository.Gtk'\n"
        "       or name.startswith('virtinst.bluevm.')]\n"
        "print(','.join(sorted(bad)))\n"
    )
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=utils.TOPDIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    # provisioning.py imports it, and wizard.py imports both
    assert proc.stdout.strip() == "virtinst.bluevm.diskusers"
