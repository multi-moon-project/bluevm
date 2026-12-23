# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/lgshm.py: the facts about the shared memory file
of Looking Glass and its states (section 4.3 of
docs/rancangan/FASE5-LOOKING-GLASS.md). The files lie below a fake root and
hold a text that nothing may read. A test cannot give a file to another
account, so the states are tested with ShmFacts that no file here has.
"""

import ast
import builtins
import dataclasses
import errno
import io
import itertools
import os
import stat
import struct
import types

import pytest

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostfs as hostfsmod
from virtinst.bluevm import hostrun, lgshm, profile
from virtinst.bluevm.hostfs import HostFS

NEEDED = 32 * 1024 * 1024
# The accounts of the reference computer, where qemu is also in the group kvm
QEMU, KVM, WHEEL = 107, 36, 10
USER, STRANGER = 1007, 1008
IDS = lgshm.ShmIds(
    file_uid=QEMU, file_gid=WHEEL, qemu_uid=QEMU, qemu_gids=(QEMU, KVM), user_uid=USER
)

# The labels of a file that QEMU, a user or upstream's line for tmpfiles.d makes
QEMU_LABEL = "system_u:object_r:svirt_tmpfs_t:s0"
USER_LABEL = "unconfined_u:object_r:user_tmp_t:s0"
TMPFS_LABEL = "system_u:object_r:tmpfs_t:s0"

# The file of setup-looking-glass after a VM has used it
PREPARED = lgshm.ShmFacts(
    exists=True,
    is_regular=True,
    nlink=1,
    uid=QEMU,
    gid=WHEEL,
    mode=0o660,
    size=NEEDED,
    label="system_u:object_r:svirt_image_t:s0",
    has_acl=False,
    user_rw=True,
    enforcing=True,
)
# The one that QEMU makes when there is none
QEMU_MADE = dataclasses.replace(PREPARED, gid=QEMU, mode=0o644, label=QEMU_LABEL, user_rw=False)
# One of another account that everybody may use
FOREIGN = dataclasses.replace(PREPARED, uid=STRANGER, gid=STRANGER, mode=0o666)

SECRET = "the desktop of the owner"


###########
# Helpers #
###########


def _state(facts, needed=NEEDED, ids=IDS, **changes):
    """shm_state() of ``facts`` with ``changes``"""
    return lgshm.shm_state(dataclasses.replace(facts, **changes), needed, ids)


def _fake_root(tmp_path, enforce="1"):
    """
    A fake root with an empty /dev/shm and ``enforce`` as SELinux state, None
    for a kernel without SELinux: (root, path of the shared memory file)
    """
    root = tmp_path / "root"
    (root / "dev" / "shm").mkdir(parents=True)
    selinuxfs = root / "sys" / "fs" / "selinux"
    selinuxfs.mkdir(parents=True)
    if enforce is not None:
        (selinuxfs / "enforce").write_text(enforce)
    return root, root / lgshm.SHM_PATH.lstrip("/")


class _Attributes:
    """
    An os.getxattr() that knows the label and the ACL of the file: bytes,
    None when it has none, or an OSError to raise. ``asked`` holds the
    paths it was asked about.
    """

    def __init__(self, label=None, acl=None):
        self.values = {"security.selinux": label, "system.posix_acl_access": acl}
        self.asked = set()

    def __call__(self, path, name, follow_symlinks=True):
        assert not follow_symlinks
        self.asked.add(path)
        value = self.values[name]
        if value is None:
            value = OSError(errno.ENODATA, os.strerror(errno.ENODATA), path)
        if isinstance(value, OSError):
            raise value
        return value


class _Host(HostFS):
    """A HostFS whose shared memory file belongs to anybody: ``st`` is its stat"""

    st = os.stat_result((stat.S_IFREG | 0o660, 1, 2, 1, QEMU, WHEEL, NEEDED, 0, 0, 0))

    def lstat(self, hostpath):
        assert hostpath == lgshm.SHM_PATH
        return self.st


########################
# Constants, structure #
########################


def test_bluevm_lgshm_constants_match_profile():
    # libvirt makes the path out of the name of the device in the profile
    assert lgshm.SHM_PATH == "/dev/shm/" + profile.LOOKING_GLASS_SHMEM_NAME
    # QEMU may open the prepared file, whatever categories a VM has
    _user, _role, label_type, level = lgshm.SHM_LABEL.split(":")
    assert label_type not in lgshm.LABELS_QEMU_CANNOT_OPEN
    assert level == "s0"
    # What the texts tell the user to type, and which release to build
    assert lgshm.SETUP_COMMAND == "sudo bluevm-host setup-looking-glass"
    assert lgshm.KNOWN_VERSION == "B7"
    # The start gate, the Setup tab and the VM screen know the states by name
    assert lgshm.STATES == (
        "missing",
        "unknown",
        "not-a-file",
        "bad-label",
        "too-small",
        "no-qemu",
        "prepared",
        "no-user",
        "foreign",
        "unprepared",
    )


def test_bluevm_lgshm_imports():
    # The root process of bluevm-host imports this module: the standard
    # library, hostfs and hostinspect only
    with open(os.path.join(utils.TOPDIR, "virtinst", "bluevm", "lgshm.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    absolute = set()
    relative = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            absolute.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 1
            relative.update([node.module] if node.module else [a.name for a in node.names])
    assert absolute == {"dataclasses", "errno", "grp", "os", "pwd", "stat", "typing"}
    assert relative == {"hostfs", "hostinspect"}


#########
# Facts #
#########


def test_bluevm_lgshm_read_facts(tmp_path):
    root, path = _fake_root(tmp_path)
    path.write_text(SECRET)
    attributes = _Attributes(b"system_u:object_r:svirt_image_t:s0\0")
    hostfs = _Host(str(root), getxattr=attributes)
    facts = lgshm.read_shm_facts(hostfs)
    assert facts == PREPARED
    assert lgshm.shm_state(facts, NEEDED, IDS) == "prepared"
    # Another size, special bits, an ACL
    hostfs.st = os.stat_result((stat.S_IFREG | 0o2640, 1, 2, 3, 4, 5, 6, 0, 0, 0))
    attributes.values["system.posix_acl_access"] = b""
    other = dataclasses.replace(PREPARED, mode=0o2640, nlink=3, uid=4, gid=5, size=6, has_acl=True)
    assert lgshm.read_shm_facts(hostfs) == other
    # A filesystem or a kind of file that has no ACLs, or no labels
    unsupported = OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
    attributes.values["system.posix_acl_access"] = unsupported
    other = dataclasses.replace(other, has_acl=False)
    for value, label in [
        (unsupported, None),
        (None, None),
        (b"\0", None),
        (b"a:b:c", "a:b:c"),
        (b"\xff:b\0", "\ufffd:b"),
    ]:
        attributes.values["security.selinux"] = value
        assert lgshm.read_shm_facts(hostfs) == dataclasses.replace(other, label=label)


def test_bluevm_lgshm_read_missing(tmp_path):
    root, path = _fake_root(tmp_path)
    missing = lgshm.ShmFacts(enforcing=True)
    assert missing.exists is False
    assert lgshm.read_shm_facts(HostFS(str(root))) == missing
    path.parent.rmdir()
    assert lgshm.read_shm_facts(HostFS(str(root))) == missing
    # Removed between two of the lookups, as when bluevm-host replaces it
    path.parent.mkdir()
    path.write_text(SECRET)
    gone = OSError(errno.ENOENT, os.strerror(errno.ENOENT))
    for attributes in (_Attributes(label=gone), _Attributes(acl=gone)):
        assert lgshm.read_shm_facts(HostFS(str(root), getxattr=attributes)) == missing


def test_bluevm_lgshm_read_errors(tmp_path):
    root, path = _fake_root(tmp_path)
    path.write_text(SECRET)

    def check(hostfs, reason):
        facts = lgshm.read_shm_facts(hostfs)
        assert facts == lgshm.ShmFacts(exists=None, enforcing=True, error=reason)
        assert lgshm.shm_state(facts, NEEDED, IDS) == "unknown"
        assert not lgshm.is_prepared(facts, QEMU, WHEEL)
        assert not lgshm.others_can_see(facts)

    for code in (errno.EIO, errno.EACCES, errno.ENOMEM):
        reason = os.strerror(code)
        for attributes in (
            _Attributes(label=OSError(code, reason)),
            _Attributes(acl=OSError(code, reason)),
        ):
            check(HostFS(str(root), getxattr=attributes), reason)
    check(HostFS(str(root), getxattr=_Attributes(acl=OSError("odd"))), "odd")
    # A directory that this user may not search is not a missing file
    deny = [("/dev/shm", hostfsmod.DENY_DIR)]
    check(HostFS(str(root), deny=deny), os.strerror(errno.EACCES))
    path.unlink()
    path.parent.rmdir()
    path.parent.write_text("")
    check(HostFS(str(root)), os.strerror(errno.ENOTDIR))
    path.parent.unlink()
    path.parent.symlink_to("shm")
    check(HostFS(str(root)), os.strerror(errno.ELOOP))


def test_bluevm_lgshm_read_not_a_file(tmp_path):
    # Every user can put any of these there. The facts are those of the
    # name itself, also when a link leads to a file that looks prepared.
    root, path = _fake_root(tmp_path)
    good = path.with_name("good")
    good.write_text(SECRET)
    good.chmod(0o660)
    (tmp_path / "outside").write_text(SECRET)
    makers = {
        "link": lambda: path.symlink_to("good"),
        "dangling link": lambda: path.symlink_to("missing"),
        "link out of the root": lambda: path.symlink_to(tmp_path / "outside"),
        "folder": path.mkdir,
        "fifo": lambda: os.mkfifo(path),
    }
    for name, make in makers.items():
        make()
        attributes = _Attributes(lgshm.SHM_LABEL.encode("ascii"))
        facts = lgshm.read_shm_facts(HostFS(str(root), getxattr=attributes))
        assert facts.exists is True, name
        assert (facts.is_regular, facts.user_rw) == (False, False), name
        assert facts.size == os.lstat(path).st_size, name
        assert attributes.asked == {os.path.realpath(path.parent) + "/looking-glass"}, name
        assert lgshm.shm_state(facts, NEEDED, IDS) == "not-a-file", name
        if name == "folder":
            path.rmdir()
        else:
            path.unlink()
    # A second name for a file, perhaps one that belongs to somebody else
    os.link(good, path)
    facts = lgshm.read_shm_facts(HostFS(str(root), getxattr=_Attributes()))
    assert (facts.is_regular, facts.nlink) == (True, 2)
    assert lgshm.shm_state(facts, NEEDED, IDS) == "not-a-file"


def test_bluevm_lgshm_read_user_rights(tmp_path, monkeypatch):
    # Without the right to open the file every other fact is the same, and
    # bluevm-host needs no root for any of them
    root, path = _fake_root(tmp_path)
    path.write_text(SECRET)
    mine = lgshm.read_shm_facts(HostFS(str(root), getxattr=_Attributes(b"a:b:c")))
    assert (mine.user_rw, mine.uid, mine.size) == (True, os.geteuid(), len(SECRET))
    deny = hostrun.ROOT_ONLY_PATHS
    unprivileged = HostFS(str(root), deny=deny, getxattr=_Attributes(b"a:b:c"))
    assert lgshm.read_shm_facts(unprivileged) == mine
    deny = [(lgshm.SHM_PATH, hostfsmod.DENY_FILE)]
    denied = HostFS(str(root), deny=deny, getxattr=_Attributes(b"a:b:c"))
    assert lgshm.read_shm_facts(denied) == dataclasses.replace(mine, user_rw=False)
    # The client needs both rights
    asked = []
    monkeypatch.setattr(HostFS, "may_open", lambda _self, *args: asked.append(args) or True)
    assert lgshm.read_shm_facts(denied).user_rw is True
    assert asked == [(lgshm.SHM_PATH, os.R_OK | os.W_OK)]


def test_bluevm_lgshm_read_real_attributes(tmp_path):
    # What the kernel says, for a file that its owner may not even open
    root, path = _fake_root(tmp_path)
    path.write_text(SECRET)
    path.chmod(0o000)
    hostfs = HostFS(str(root))
    try:
        label = os.getxattr(path, "security.selinux").rstrip(b"\0").decode("ascii")
    except OSError:
        # A computer without SELinux
        label = None
    plain = lgshm.read_shm_facts(hostfs)
    assert (plain.exists, plain.is_regular, plain.mode) == (True, True, 0o000)
    assert (plain.label, plain.has_acl, plain.error) == (label, False, None)
    assert plain.user_rw is os.access(path, os.R_OK | os.W_OK)
    # user::---, user:<this one>:rw-, group::---, mask::rw-, other::---
    entries = [(0x01, 0, 0xFFFFFFFF), (0x02, 6, os.getuid()), (0x04, 0, 0xFFFFFFFF)]
    entries += [(0x10, 6, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)]
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(path, "system.posix_acl_access", acl)
        expected = dataclasses.replace(plain, mode=0o060, has_acl=True)
    except OSError:
        # A filesystem without ACLs
        expected = plain
    assert lgshm.read_shm_facts(hostfs) == expected


def test_bluevm_lgshm_read_never_opens(tmp_path, monkeypatch):
    # The content is the picture of the owner's Windows
    class NoContent(HostFS):
        def read_bytes(self, hostpath):
            assert hostpath != lgshm.SHM_PATH
            return super().read_bytes(hostpath)

        def read_text(self, hostpath, default=None):
            assert hostpath != lgshm.SHM_PATH
            return super().read_text(hostpath, default)

    def guard(real):
        def guarded(name, *args, **kwargs):
            assert isinstance(name, int) or not os.fsdecode(name).endswith("looking-glass")
            return real(name, *args, **kwargs)

        return guarded

    root, path = _fake_root(tmp_path)
    path.write_text(SECRET)
    for module in (builtins, io, os):
        monkeypatch.setattr(module, "open", guard(module.open))
    # The guard sees what NoContent does not
    with pytest.raises(AssertionError):
        NoContent(str(root)).read_text("/dev/shm/../shm/looking-glass")
    facts = lgshm.read_shm_facts(NoContent(str(root)))
    assert (facts.exists, facts.size, facts.enforcing) == (True, len(SECRET), True)
    assert SECRET not in repr(facts)
    lgshm.shm_state(facts, NEEDED, IDS)
    lgshm.is_prepared(facts, QEMU, WHEEL)
    lgshm.others_can_see(facts)


def test_bluevm_lgshm_selinux_unreadable_is_enforcing(tmp_path):
    # A state that nobody could read never makes a label harmless
    root, path = _fake_root(tmp_path, enforce=None)
    path.write_text(SECRET)
    enforce = root / "sys" / "fs" / "selinux" / "enforce"

    def check(expected, deny=None):
        hostfs = HostFS(str(root), deny=deny, getxattr=_Attributes(USER_LABEL.encode("ascii")))
        facts = lgshm.read_shm_facts(hostfs)
        assert facts.enforcing is expected
        assert (_state(facts) == "bad-label") is expected
        # Also when there is nothing to read about the file
        hostfs = HostFS(str(root), deny=deny, getxattr=_Attributes(OSError(errno.EIO, "")))
        assert lgshm.read_shm_facts(hostfs).enforcing is expected

    # Only a missing file means that SELinux is off
    check(False)
    for text, expected in [("0", False), ("1", True), ("", True), ("2", True)]:
        enforce.write_text(text)
        check(expected)
    enforce.write_text("0")
    check(True, deny=[("/sys/fs/selinux/enforce", hostfsmod.DENY_FILE)])


############
# Accounts #
############


@pytest.fixture(name="accounts")
def fixture_accounts(monkeypatch):
    """
    The users, name -> (uid, main group, further groups), and the groups,
    name -> gid, that stand in for those of this computer
    """
    users = {
        "root": (0, 0, []),
        "qemu": (QEMU, QEMU, [KVM]),
        "owner": (USER, USER, [WHEEL]),
    }
    groups = {"root": 0, "qemu": QEMU, "kvm": KVM, "wheel": WHEEL}

    def user(name):
        uid, gid, _further = users[name]
        return types.SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid)

    def user_by_uid(uid):
        return user({entry[0]: name for name, entry in users.items()}[uid])

    monkeypatch.setattr(lgshm, "tripwire_armed", lambda: False)
    monkeypatch.setattr(lgshm.pwd, "getpwnam", user)
    monkeypatch.setattr(lgshm.pwd, "getpwuid", user_by_uid)
    monkeypatch.setattr(
        lgshm.grp, "getgrnam", lambda name: types.SimpleNamespace(gr_gid=groups[name])
    )
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid] + users[name][2])
    monkeypatch.setattr(os, "getuid", lambda: USER)
    return types.SimpleNamespace(users=users, groups=groups)


def test_bluevm_lgshm_local_ids(accounts):
    assert lgshm.local_ids(("qemu", QEMU)) == IDS
    # libvirt does not say which account it is, or no account has the number
    unknown = dataclasses.replace(IDS, qemu_uid=None, qemu_gids=None)
    assert lgshm.local_ids((None, None)) == unknown
    assert lgshm.local_ids(("gone", 4711)) == unknown
    # QEMU as root is known, although the number is 0
    assert lgshm.local_ids(("root", 0)) == dataclasses.replace(IDS, qemu_uid=0, qemu_gids=(0,))
    # The numbers of an account and of its main group can differ
    accounts.users["qemu"] = (QEMU, KVM, [QEMU])
    assert lgshm.local_ids(("qemu", QEMU)) == dataclasses.replace(IDS, qemu_gids=(KVM, QEMU))
    # A computer without the user, then also without the group
    del accounts.users["qemu"]
    assert lgshm.local_ids(("root", 0)) == lgshm.ShmIds(None, WHEEL, 0, (0,), USER)
    del accounts.groups["wheel"]
    ids = lgshm.local_ids((None, None))
    assert ids == lgshm.ShmIds(None, None, None, None, USER)
    # Nothing is prepared there, and nobody can tell what QEMU may do
    assert _state(PREPARED, ids=ids) == "foreign"
    assert _state(PREPARED, ids=ids, mode=0) == "foreign"


def test_bluevm_lgshm_owner_name(accounts):
    assert lgshm.owner_name(QEMU) == "qemu"
    assert lgshm.owner_name(0) == "root"
    del accounts.users["qemu"]
    assert lgshm.owner_name(QEMU) == "107"


#########
# State #
#########


def test_bluevm_lgshm_state_table():
    # Each row of section 4.3, with the values next to its limits
    table = [
        ("missing", lgshm.ShmFacts(), {}),
        ("missing", lgshm.ShmFacts(enforcing=True), {}),
        ("unknown", lgshm.ShmFacts(exists=None, error="Permission denied"), {}),
        ("unknown", lgshm.ShmFacts(exists=None, error=""), {}),
        ("not-a-file", PREPARED, {"is_regular": False}),
        ("not-a-file", PREPARED, {"nlink": 2}),
        # The type alone decides about the label, and only while SELinux
        # is enforcing
        ("bad-label", PREPARED, {"label": TMPFS_LABEL}),
        ("bad-label", PREPARED, {"label": USER_LABEL}),
        ("bad-label", PREPARED, {"label": "user_u:object_r:user_tmp_t:s0:c1,c2"}),
        ("unprepared", PREPARED, {"label": TMPFS_LABEL, "enforcing": False}),
        ("unprepared", PREPARED, {"label": USER_LABEL, "enforcing": False}),
        ("unprepared", PREPARED, {"label": QEMU_LABEL}),
        ("unprepared", PREPARED, {"label": "tmpfs_t:tmpfs_t:other_t:tmpfs_t"}),
        ("unprepared", PREPARED, {"label": "tmpfs_t"}),
        ("unprepared", PREPARED, {"label": None}),
        # QEMU gives an empty file the size it needs, and no other one
        ("too-small", PREPARED, {"size": 1}),
        ("too-small", PREPARED, {"size": NEEDED - 1}),
        ("prepared", PREPARED, {"size": 0}),
        ("prepared", PREPARED, {"size": NEEDED}),
        ("prepared", PREPARED, {"size": NEEDED + 1}),
        ("prepared", PREPARED, {"size": 2 * NEEDED}),
        ("no-qemu", PREPARED, {"mode": 0o460}),
        ("no-qemu", PREPARED, {"uid": 0}),
        ("prepared", PREPARED, {}),
        ("prepared", PREPARED, {"enforcing": False}),
        ("no-user", PREPARED, {"user_rw": False}),
        ("foreign", FOREIGN, {}),
        ("foreign", FOREIGN, {"user_rw": False}),
        ("unprepared", PREPARED, {"mode": 0o664}),
        ("unprepared", PREPARED, {"mode": 0o644}),
        ("unprepared", PREPARED, {"mode": 0o600}),
        ("unprepared", PREPARED, {"mode": 0o600, "user_rw": False}),
        ("unprepared", QEMU_MADE, {}),
        # Upstream's way: the file belongs to this user and the group kvm
        ("unprepared", PREPARED, {"uid": USER, "gid": KVM}),
    ]
    for expected, facts, changes in table:
        assert _state(facts, **changes) == expected, (expected, changes)
    # Every state has a row here
    assert {row[0] for row in table} == set(lgshm.STATES)


def test_bluevm_lgshm_state_order():
    # With several problems at once, the first one of the table counts, so
    # none that keeps the VM from starting hides behind a warning
    def check(base, problems, otherwise):
        for count in range(len(problems) + 1):
            for chosen in itertools.combinations(problems, count):
                changes = {}
                for _state_name, change in chosen:
                    changes.update(change)
                expected = chosen[0][0] if chosen else otherwise
                assert _state(base, **changes) == expected, chosen

    small = ("too-small", {"size": NEEDED - 1})
    check(
        FOREIGN,
        [
            ("missing", {"exists": False}),
            ("unknown", {"error": "Input/output error"}),
            ("not-a-file", {"is_regular": False, "nlink": 2}),
            ("bad-label", {"label": USER_LABEL}),
            small,
            ("no-qemu", {"mode": 0o660}),
        ],
        "foreign",
    )
    # A libvirt that runs QEMU as another account than qemu: that one may
    # not open the prepared file
    other = dataclasses.replace(IDS, qemu_uid=STRANGER, qemu_gids=(STRANGER,))
    check(
        PREPARED, [small, ("no-qemu", {"ids": other}), ("no-user", {"user_rw": False})], "prepared"
    )


def test_bluevm_lgshm_state_no_qemu():
    # As in the kernel, only the first class that QEMU belongs to counts:
    # the digit of the mode for the owner, the group or the others
    classes = [
        (QEMU, QEMU, 0),
        (QEMU, WHEEL, 0),
        # Its main group, then a further one
        (0, QEMU, 1),
        (0, KVM, 1),
        (0, WHEEL, 2),
        (USER, USER, 2),
    ]
    unknown = dataclasses.replace(IDS, qemu_uid=None, qemu_gids=None)
    for uid, gid, digit in classes:
        for mode in range(0o1000):
            facts = dataclasses.replace(PREPARED, uid=uid, gid=gid, mode=mode)
            refused = ("%03o" % mode)[digit] not in "67"
            assert (_state(facts) == "no-qemu") is refused, (uid, gid, oct(mode))
            # An ACL can give QEMU rights that the mode does not show, and
            # nothing is said about an account that nobody knows
            assert _state(facts, has_acl=True) == "unprepared"
            assert _state(facts, ids=unknown) != "no-qemu"
    # An unknown account changes no other state
    for expected, facts in [
        ("prepared", PREPARED),
        ("no-user", dataclasses.replace(PREPARED, user_rw=False)),
        ("foreign", FOREIGN),
        ("unprepared", QEMU_MADE),
    ]:
        assert _state(facts, ids=unknown) == expected
    # QEMU as root is a known account, although the number is 0
    root = dataclasses.replace(IDS, qemu_uid=0, qemu_gids=(0,))
    assert _state(PREPARED, ids=root) == "no-qemu"


def test_bluevm_lgshm_state_foreign():
    # Another account may have made the file so that QEMU can use it, with
    # an ACL or through the group kvm: a warning. Without either the VM would
    # not start.
    trap = dataclasses.replace(PREPARED, uid=STRANGER, has_acl=True)
    assert _state(trap) == "foreign"
    assert _state(trap, gid=STRANGER) == "foreign"
    assert _state(trap, gid=KVM, has_acl=False) == "foreign"
    assert _state(trap, gid=STRANGER, has_acl=False) == "no-qemu"
    # Those accounts can see the picture anyway
    for uid in (0, QEMU, USER):
        assert _state(FOREIGN, uid=uid) == "unprepared", uid
    # QEMU runs as another account than qemu
    ids = dataclasses.replace(IDS, qemu_uid=STRANGER, qemu_gids=(STRANGER,))
    assert _state(FOREIGN, ids=ids) == "unprepared"
    assert _state(FOREIGN, ids=ids, uid=QEMU) == "unprepared"
    assert _state(FOREIGN, ids=ids, uid=STRANGER + 1) == "foreign"


def test_bluevm_lgshm_is_prepared_strict():
    def prepared(**changes):
        facts = dataclasses.replace(PREPARED, **changes)
        answer = lgshm.is_prepared(facts, QEMU, WHEEL)
        # Nothing else is ever taken for it
        assert (_state(facts) in ("prepared", "no-user")) is answer
        return answer

    assert prepared() is True
    assert prepared(user_rw=False) is True
    assert prepared(enforcing=False) is True
    for size in (0, NEEDED + 1, 4 * NEEDED):
        assert prepared(size=size) is True
    label = "system_u:object_r:svirt_image_t:"
    for changes in [
        {"uid": 0},
        {"uid": USER},
        {"gid": QEMU},
        {"gid": 0},
        {"mode": 0o664},
        {"mode": 0o640},
        {"mode": 0o600},
        {"mode": 0o666},
        {"mode": 0o1660},
        {"has_acl": True},
        {"nlink": 2},
        {"nlink": 0},
        {"is_regular": False},
        {"label": QEMU_LABEL},
        {"label": label + "s0:c1,c2"},
        {"label": label + "s0-s0:c0.c1023"},
        {"label": "unconfined_u:object_r:svirt_image_t:s0"},
        {"label": None},
    ]:
        assert prepared(**changes) is False, changes
    # The ids of the caller count, bluevm-host has its own way to get them.
    # A computer without the user or the group has no prepared file.
    assert lgshm.is_prepared(PREPARED, USER, WHEEL) is False
    assert lgshm.is_prepared(PREPARED, QEMU, QEMU) is False
    for facts in (PREPARED, lgshm.ShmFacts()):
        assert lgshm.is_prepared(facts, None, None) is False
        assert lgshm.is_prepared(facts, None, WHEEL) is False
        assert lgshm.is_prepared(facts, QEMU, None) is False


def test_bluevm_lgshm_others_can_see():
    # Others may read it, and this user may write it, so that the client
    # brings pictures into it
    by_hand = dataclasses.replace(PREPARED, uid=USER, gid=USER, mode=0o666)
    for facts, expected in [
        (by_hand, True),
        (dataclasses.replace(by_hand, mode=0o604), True),
        (dataclasses.replace(by_hand, user_rw=False), False),
        (dataclasses.replace(by_hand, mode=0o660), False),
        (dataclasses.replace(by_hand, mode=0o662), False),
        (dataclasses.replace(by_hand, mode=0o640), False),
        (PREPARED, False),
        (QEMU_MADE, False),
        (lgshm.ShmFacts(), False),
        (lgshm.ShmFacts(exists=None, error="Permission denied"), False),
    ]:
        assert lgshm.others_can_see(facts) is expected, facts
