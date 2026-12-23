# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Facts about the shared memory file of Looking Glass, and what they mean for
a VM and for this user.

The file holds pictures of the Windows desktop, so nothing here opens it:
the facts come from its inode and its extended attributes, which every user
may read. It lies in a directory where every user may create files, so a
link, a file of another account and an ACL are expected: the first two have
a state of their own, and a file with an ACL never counts as prepared.

The root process of bluevm-host imports this module: it uses the standard
library, hostfs and hostinspect only. It has no text for the user.

read_shm_facts(), local_ids() and owner_name() read from the host, so a UI
calls them from a worker thread, as attributes of this module.

docs/rancangan/FASE5-LOOKING-GLASS.md, sections 4.1 and 4.3, has the design.
"""

import dataclasses
import errno
import grp
import os
import pwd
import stat
import typing

from . import hostinspect
from .hostfs import HostAccessForbidden, tripwire_armed

# Where libvirt puts a shmem device of the name profile.LOOKING_GLASS_SHMEM_NAME
SHM_PATH = "/dev/shm/looking-glass"
# The file that SETUP_COMMAND prepares
SHM_MODE = 0o660
SHM_USER, SHM_GROUP = "qemu", "wheel"
SHM_LABEL = "system_u:object_r:svirt_image_t:s0"
# The types that a file in /dev/shm gets from upstream's line for tmpfiles.d
# and from a shell. The policy does not let svirt_t, QEMU's domain, open them.
LABELS_QEMU_CANNOT_OPEN = ("tmpfs_t", "user_tmp_t")
SETUP_COMMAND = "sudo bluevm-host setup-looking-glass"
# The release of Looking Glass that the guide builds and the texts recommend
KNOWN_VERSION = "B7"

# The answers of shm_state(), in the order in which it looks for them
STATE_MISSING = "missing"
STATE_UNKNOWN = "unknown"
STATE_NOT_A_FILE = "not-a-file"
STATE_BAD_LABEL = "bad-label"
STATE_TOO_SMALL = "too-small"
STATE_NO_QEMU = "no-qemu"
STATE_PREPARED = "prepared"
STATE_NO_USER = "no-user"
STATE_FOREIGN = "foreign"
STATE_UNPREPARED = "unprepared"
STATES = (
    STATE_MISSING,
    STATE_UNKNOWN,
    STATE_NOT_A_FILE,
    STATE_BAD_LABEL,
    STATE_TOO_SMALL,
    STATE_NO_QEMU,
    STATE_PREPARED,
    STATE_NO_USER,
    STATE_FOREIGN,
    STATE_UNPREPARED,
)


@dataclasses.dataclass(frozen=True)
class ShmFacts:
    """
    What can be known about SHM_PATH without opening it. The defaults are
    those of a missing file.

    exists: None when reading failed. Then ``error`` is the reason, and of
        the other fields only ``enforcing`` counts.
    is_regular: False for a symlink too, which is not followed
    nlink: how many names the file has
    mode: the permission bits, setuid, setgid and sticky included
    label: the SELinux context, None without one
    has_acl: the file has a POSIX ACL. The group bits of ``mode`` are then
        its mask, not the rights of the group.
    user_rw: this user has the rights to open it for reading and writing,
        as root always has. False when it is no regular file.
    enforcing: SELinux is enforcing, or its state cannot be read
    """

    exists: typing.Optional[bool] = False
    is_regular: bool = False
    nlink: int = 0
    uid: typing.Optional[int] = None
    gid: typing.Optional[int] = None
    mode: typing.Optional[int] = None
    size: typing.Optional[int] = None
    label: typing.Optional[str] = None
    has_acl: bool = False
    user_rw: bool = False
    enforcing: bool = False
    error: typing.Optional[str] = None


@dataclasses.dataclass(frozen=True)
class ShmIds:
    """
    The accounts that matter for the file. ``file_uid`` and ``file_gid`` are
    the user SHM_USER and the group SHM_GROUP, None when there is none.
    ``qemu_uid`` is the account that libvirt runs QEMU with and
    ``qemu_gids`` are all its groups, both None when it is unknown.
    ``user_uid`` is this user.
    """

    file_uid: typing.Optional[int]
    file_gid: typing.Optional[int]
    qemu_uid: typing.Optional[int]
    qemu_gids: typing.Optional[typing.Tuple[int, ...]]
    user_uid: int


#########
# Facts #
#########


def _attribute(hostfs, name):
    """The extended attribute ``name`` of the file, None when it has none"""
    try:
        return hostfs.getxattr(SHM_PATH, name)
    except OSError as e:
        if e.errno in (errno.ENODATA, errno.ENOTSUP):
            return None
        raise


def read_shm_facts(hostfs):
    """
    The ShmFacts of the file below ``hostfs``. This never opens the file and
    needs no rights on it.
    """
    enforcing = hostinspect.selinux_state(hostfs) == "enforcing"
    try:
        st = hostfs.lstat(SHM_PATH)
        label = _attribute(hostfs, "security.selinux")
        acl = _attribute(hostfs, "system.posix_acl_access")
    except FileNotFoundError:
        return ShmFacts(enforcing=enforcing)
    except OSError as e:
        return ShmFacts(exists=None, enforcing=enforcing, error=e.strerror or str(e))
    if label is not None:
        label = label.rstrip(b"\0").decode("ascii", errors="replace") or None
    is_regular = stat.S_ISREG(st.st_mode)
    return ShmFacts(
        exists=True,
        is_regular=is_regular,
        nlink=st.st_nlink,
        uid=st.st_uid,
        gid=st.st_gid,
        mode=stat.S_IMODE(st.st_mode),
        size=st.st_size,
        label=label,
        has_acl=acl is not None,
        user_rw=is_regular and hostfs.may_open(SHM_PATH, os.R_OK | os.W_OK),
        enforcing=enforcing,
    )


def _account(lookup, key):
    """The entry that ``lookup`` of pwd or grp has for ``key``, or None"""
    if tripwire_armed():
        # Tripwire: the accounts of the computer that runs the tests
        raise HostAccessForbidden("lgshm: the accounts of the real host")
    try:
        return lookup(key)
    except KeyError:
        return None


def local_ids(qemu_label):
    """
    The ShmIds of this computer. ``qemu_label`` is the (user name, uid) of
    conn.caps.host.get_qemu_baselabel(), where None means that libvirt does
    not say which account runs QEMU.
    """
    file_user = _account(pwd.getpwnam, SHM_USER)
    file_group = _account(grp.getgrnam, SHM_GROUP)
    qemu_uid = qemu_label[1]
    qemu_user = None if qemu_uid is None else _account(pwd.getpwuid, qemu_uid)
    qemu_gids = None
    if qemu_user is not None:
        # libvirt gives QEMU all groups of its account, not the main one only
        qemu_gids = tuple(os.getgrouplist(qemu_user.pw_name, qemu_user.pw_gid))
    return ShmIds(
        file_uid=file_user.pw_uid if file_user is not None else None,
        file_gid=file_group.gr_gid if file_group is not None else None,
        qemu_uid=qemu_user.pw_uid if qemu_user is not None else None,
        qemu_gids=qemu_gids,
        user_uid=os.getuid(),
    )


def owner_name(uid):
    """The name of the account ``uid``, else the number itself as text"""
    user = _account(pwd.getpwuid, uid)
    return user.pw_name if user is not None else str(uid)


#########
# State #
#########


def _label_type(label):
    """The type in the SELinux context ``label``, or None"""
    fields = (label or "").split(":")
    return fields[2] if len(fields) > 2 else None


def _locks_qemu_out(facts, ids):
    """
    True when the permission bits do not let QEMU read and write the file.
    False when they do not decide it, because of an ACL, and when QEMU's
    account is unknown.
    """
    if facts.has_acl or ids.qemu_uid is None:
        return False
    # Like the kernel, only the first class that fits counts: an owner
    # without rights gets none from the group
    if facts.uid == ids.qemu_uid:
        rights = facts.mode >> 6
    elif facts.gid in ids.qemu_gids:
        rights = facts.mode >> 3
    else:
        rights = facts.mode
    return rights & 0o6 != 0o6


def is_prepared(facts, file_uid, file_gid):
    """
    True when the file is exactly what SETUP_COMMAND makes, whatever its
    size. ``file_uid`` is the user SHM_USER and ``file_gid`` the group
    SHM_GROUP.
    """
    return (
        facts.is_regular
        and facts.nlink == 1
        and facts.uid == file_uid
        and facts.gid == file_gid
        and facts.mode == SHM_MODE
        and not facts.has_acl
        and facts.label == SHM_LABEL
    )


def shm_state(facts, needed_bytes, ids):
    """
    The state of the file, one of STATES: the first one that applies, so
    that a warning never hides what is known to keep the VM from starting.
    ``needed_bytes`` is the size of the VM's own shmem device.
    """
    if facts.exists is False:
        return STATE_MISSING
    if facts.error is not None:
        return STATE_UNKNOWN
    if not facts.is_regular or facts.nlink > 1:
        return STATE_NOT_A_FILE
    if facts.enforcing and _label_type(facts.label) in LABELS_QEMU_CANNOT_OPEN:
        return STATE_BAD_LABEL
    # QEMU extends an empty file, but no other one
    if 0 < facts.size < needed_bytes:
        return STATE_TOO_SMALL
    if _locks_qemu_out(facts, ids):
        return STATE_NO_QEMU
    if is_prepared(facts, ids.file_uid, ids.file_gid):
        return STATE_PREPARED if facts.user_rw else STATE_NO_USER
    if facts.uid not in (0, ids.file_uid, ids.qemu_uid, ids.user_uid):
        return STATE_FOREIGN
    return STATE_UNPREPARED


def others_can_see(facts):
    """
    True when every user of this computer can see the picture: others may
    read the file, and this user may write it. Without the second, the
    client cannot open the file, and then no picture comes into it.
    """
    return facts.user_rw and bool(facts.mode & stat.S_IROTH)
