# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Safe writes to the host files that bluevm-host may change.

HostWriter is the one place that creates, replaces or removes a host file
or directory. It applies the path allowlist, the step rule and the
tripwire, opens every directory on the way without following a symlink,
and replaces files atomically, so a crash leaves either the old file or
the new one. SELinuxLabeler gives a file the label of the policy through
restorecon.

docs/rancangan/FASE4-BLUEVM-HOST.md, section 5.2, has the design.
"""

import contextlib
import errno
import fnmatch
import hashlib
import os
import re
import shlex
import signal
import stat

from ..logger import log
from . import hostrun
from .hostfs import HostFS, tripwire_armed

# The shared memory file of Looking Glass, lgshm.SHM_PATH. HostWriter has two
# methods for this one path.
SHARED_MEMORY = "/dev/shm/looking-glass"

# (pattern, operations): the host paths that HostWriter may change. A
# pattern is matched one path component at a time with fnmatchcase(), so
# "*" never crosses "/"; "**" is only allowed as the last component and
# matches one or more.
WRITE_ALLOWLIST = (
    ("/etc/modprobe.d/bluevm-vfio.conf", {"write", "remove"}),
    ("/etc/dracut.conf.d/bluevm-vfio.conf", {"write", "remove"}),
    ("/etc/libvirt/hooks", {"mkdir", "rmdir"}),
    ("/etc/libvirt/hooks/qemu.d", {"mkdir", "rmdir"}),
    ("/etc/libvirt/hooks/qemu.d/bluevm", {"write", "remove"}),
    # Strays only
    ("/etc/libvirt/hooks/qemu.d/.bluevm-*", {"remove"}),
    # The temp files of a write that a crash cut short
    ("/etc/libvirt/hooks/.bluevm-*", {"remove"}),
    ("/etc/modprobe.d/.bluevm-bluevm-vfio.conf.*.tmp", {"remove"}),
    ("/etc/dracut.conf.d/.bluevm-bluevm-vfio.conf.*.tmp", {"remove"}),
    ("/boot/.bluevm-initramfs-*.img.*.tmp", {"remove"}),
    # A file that grubby seeded (section 6.1)
    ("/etc/kernel/cmdline", {"remove"}),
    # Restore from a backup only; dracut builds images itself
    ("/boot/initramfs-*.img", {"write", "remove"}),
    # Leftovers of dracut
    ("/boot/initramfs-*.img.tmp", {"remove"}),
    # The lines with which systemd makes SHARED_MEMORY
    ("/usr/local/lib/tmpfiles.d", {"mkdir", "rmdir"}),
    ("/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf", {"write", "remove"}),
    ("/usr/local/lib/tmpfiles.d/.bluevm-bluevm-looking-glass.conf.*.tmp", {"remove"}),
    # In a directory where everybody may make files: no step for a file or a
    # directory gets there
    (SHARED_MEMORY, {"make-shared-memory", "remove-shared-memory"}),
    ("/var/lib/bluevm", {"mkdir"}),
    ("/var/lib/bluevm/**", {"write", "remove", "mkdir", "rmdir"}),
    ("/run/bluevm", {"mkdir"}),
    ("/run/bluevm/**", {"write", "remove", "mkdir"}),
)
# blueVM's own bookkeeping: allowed without an active step, never labelled
STORE_ROOTS = ("/var/lib/bluevm", "/run/bluevm")

# libvirt runs only the files in qemu.d, so temp files for that directory
# are made one level higher
_HOOKS_DIR = "/etc/libvirt/hooks"
_QEMU_D = _HOOKS_DIR + "/qemu.d"

TEMP_PREFIX = ".bluevm-"
TEMP_SUFFIX = ".tmp"
_TEMP_NAME_RE = re.compile(re.escape(TEMP_PREFIX) + r"(.+)\.[0-9a-f]{8}" + re.escape(TEMP_SUFFIX))

# GRUB reads this directory without the journal of its file system
_BOOT = "/boot"
# The computer stops when one of them is on a frozen file system
_NEVER_FROZEN = ("/", "/etc", "/var")
# The file systems to freeze, by their magic numbers: ext2 to ext4, and xfs
_FREEZABLE = frozenset([0xEF53, 0x58465342])
_THAW_TRIES = 10
_THAW_PAUSE_SECONDS = 0.1

READ_LIMIT = 16 << 20
_CHUNK = 1 << 20

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# O_NONBLOCK: opening a FIFO must not wait for a writer
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class HostWriteError(Exception):
    """
    A host file that could not be read or changed safely. ``reason`` is one
    of "not-allowed", "unsafe-path", "other-filesystem", "missing",
    "changed", "too-large", "label", "verify", "frozen" and "io";
    ``errno`` is set when a system call failed.
    """

    def __init__(self, hostpath, reason, message, number=None):
        super().__init__(message)
        self.hostpath = hostpath
        self.reason = reason
        self.errno = number


###############
# Host paths  #
###############


def _names(hostpath):
    return [name for name in hostpath.split("/") if name]


def normalize(hostpath):
    """
    The absolute host path ``hostpath`` with ".", ".." and extra "/"
    removed as text, or HostWriteError "not-allowed"
    """
    if not isinstance(hostpath, str) or not hostpath.startswith("/") or "\0" in hostpath:
        raise HostWriteError(
            hostpath,
            "not-allowed",
            _("%(path)s is not an absolute path.") % {"path": hostrun.printable(hostpath)},
        )
    return "/" + "/".join(_names(os.path.normpath(hostpath)))


def _matches(names, pattern):
    if pattern[-1] == "**":
        pattern = pattern[:-1]
        if len(names) <= len(pattern):
            return False
        names = names[: len(pattern)]
    if len(names) != len(pattern):
        return False
    return all(fnmatch.fnmatchcase(name, part) for name, part in zip(names, pattern))


def allowed_operations(hostpath):
    """The operations that WRITE_ALLOWLIST allows for the host path ``hostpath``"""
    names = _names(normalize(hostpath))
    allowed = set()
    for pattern, operations in WRITE_ALLOWLIST:
        if _matches(names, _names(pattern)):
            allowed |= operations
    return allowed


def is_store_path(hostpath):
    """True for blueVM's own bookkeeping, a STORE_ROOTS directory or a path below one"""
    path = normalize(hostpath)
    return any(path == top or path.startswith(top + "/") for top in STORE_ROOTS)


def staging_dir(hostpath):
    """
    The directory of the temp file for the target ``hostpath``: its own
    directory, except that a file for qemu.d is made in the directory above,
    so libvirt never sees an executable temp file
    """
    parent = os.path.dirname(hostpath)
    return _HOOKS_DIR if parent == _QEMU_D else parent


def is_temp_name(name, hostpath):
    """
    True when HostWriter gives the ``name`` to a temp file for the target
    ``hostpath``
    """
    match = _TEMP_NAME_RE.fullmatch(name)
    return match is not None and match.group(1) == os.path.basename(hostpath)


@contextlib.contextmanager
def _os_errors(hostpath):
    """An OSError inside the block becomes HostWriteError "io" for ``hostpath``"""
    try:
        yield
    except OSError as e:
        raise HostWriteError(
            hostpath,
            "io",
            _("%(path)s: %(error)s")
            % {"path": hostrun.printable(hostpath), "error": e.strerror or str(e)},
            e.errno,
        ) from e


def _unsafe(hostpath, why):
    return HostWriteError(
        hostpath,
        "unsafe-path",
        _("%(path)s is not safe to use: %(why)s")
        % {"path": hostrun.printable(hostpath), "why": why},
    )


def _missing(hostpath):
    return HostWriteError(
        hostpath,
        "missing",
        _("%(path)s does not exist.") % {"path": hostrun.printable(hostpath)},
        errno.ENOENT,
    )


def _check_trusted(env, st, hostpath):
    """Raise unless only env.trusted_uid can change what ``st`` describes"""
    if st.st_uid != env.trusted_uid:
        raise _unsafe(hostpath, _("it belongs to user %(uid)d.") % {"uid": st.st_uid})
    if st.st_mode & stat.S_IWGRP:
        raise _unsafe(hostpath, _("its group can write to it."))
    if st.st_mode & stat.S_IWOTH:
        raise _unsafe(hostpath, _("everybody can write to it."))


def _open_component(name, directory, hostpath):
    """
    Open the directory ``name`` in the open ``directory`` without following
    a symlink; PermissionError stays as it is, for unprivileged readers
    """
    try:
        return os.open(name, _DIR_FLAGS | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        raise _missing(hostpath) from None
    except PermissionError:
        raise
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            why = _("it is a symlink or not a directory.")
            raise _unsafe(hostpath, why) from None
        with _os_errors(hostpath):
            raise


def open_trusted_dir(env, hostpath):
    """
    A file descriptor of the directory ``hostpath``. The walk starts at
    env.root and opens one component at a time relative to the last one,
    never through a symlink; every directory on the way must belong to
    env.trusted_uid, without the group and the other write bit.
    """
    directory = os.open(env.root, _DIR_FLAGS)
    try:
        path = "/"
        _check_trusted(env, os.fstat(directory), path)
        for name in _names(hostpath):
            path = os.path.join(path, name)
            child = _open_component(name, directory, path)
            os.close(directory)
            directory = child
            _check_trusted(env, os.fstat(directory), path)
    except BaseException:
        os.close(directory)
        raise
    return directory


def open_sticky_dir(env, hostpath):
    """
    open_trusted_dir() for a directory where every user may make files, such
    as /dev/shm. It has to be sticky: then only root and the owner of a file
    can take its name away.
    """
    above = open_trusted_dir(env, os.path.dirname(hostpath))
    try:
        directory = _open_component(os.path.basename(hostpath), above, hostpath)
    finally:
        os.close(above)
    try:
        st = os.fstat(directory)
        if st.st_uid != env.trusted_uid:
            raise _unsafe(hostpath, _("it belongs to user %(uid)d.") % {"uid": st.st_uid})
        if not st.st_mode & stat.S_ISVTX:
            raise _unsafe(hostpath, _("every user can remove the files of others there."))
    except BaseException:
        os.close(directory)
        raise
    return directory


#############
# FileState #
#############


class FileState:
    """
    What is at a host path. ``ftype`` is "file", "dir", "symlink" or
    "other"; ``sha256`` and ``size`` are set for files only. ``context``,
    the SELinux label, is informational: no comparison looks at it.
    """

    __slots__ = ("exists", "ftype", "sha256", "size", "mode", "uid", "gid", "context")

    def __init__(
        self,
        exists,
        ftype=None,
        sha256=None,
        size=None,
        mode=None,
        uid=None,
        gid=None,
        context=None,
    ):
        self.exists = exists
        self.ftype = ftype
        self.sha256 = sha256
        self.size = size
        self.mode = mode
        self.uid = uid
        self.gid = gid
        self.context = context

    def __repr__(self):
        return "<FileState %s>" % self.to_json()

    def key(self):
        """The values that decide whether two states are the same"""
        return (self.exists, self.ftype, self.sha256, self.mode, self.uid, self.gid)

    def same_as(self, other):
        """True when both states have the same type, content, mode and owner"""
        return other is not None and self.key() == other.key()

    def to_json(self):
        if not self.exists:
            return {"exists": False}
        return {name: getattr(self, name) for name in self.__slots__}

    @classmethod
    def from_json(cls, data):
        """The state that to_json() gave, or ValueError"""
        if not isinstance(data, dict) or not isinstance(data.get("exists"), bool):
            raise ValueError("not a file state")
        if not data["exists"]:
            return cls(False)
        if data.get("ftype") not in ("file", "dir", "symlink", "other"):
            raise ValueError("unknown file type")
        for name in ("mode", "uid", "gid"):
            if not isinstance(data.get(name), int) or isinstance(data.get(name), bool):
                raise ValueError("%s is not a number" % name)
        if data["ftype"] == "file" and not isinstance(data.get("sha256"), str):
            raise ValueError("a file without a sha256")
        return cls(True, **{name: data.get(name) for name in cls.__slots__ if name != "exists"})


##################
# SELinuxLabeler #
##################


class SELinuxLabeler:
    """
    SELinux labels through restorecon: the production env.labeler. A label
    is right when it is the policy default, whatever the file had before.
    ``getxattr`` None means os.getxattr, looked up at call time.
    """

    ENFORCE = "/sys/fs/selinux/enforce"

    def __init__(self, env, getxattr=None):
        self.env = env
        self._getxattr = getxattr
        self._tripwire()

    def _tripwire(self):
        if tripwire_armed() and HostFS.leads_to_host_root(self.env.root):
            raise hostrun.HostAccessForbidden("SELinuxLabeler: the labels of the real host")

    def enabled(self):
        """False when no SELinux policy is loaded"""
        return self.env.hostfs.exists(self.ENFORCE)

    def tool(self):
        """The host path of restorecon, or ToolMissing"""
        return hostrun.resolve_tool(self.env, "restorecon")

    def restore(self, hostpath):
        """Give ``hostpath`` the label of the policy"""
        self.env.runner.run([self.tool(), hostpath], mutating=True)

    def check(self, hostpath):
        """
        True when ``hostpath`` has the label of the policy: "restorecon -n -v"
        exits 0 and prints nothing. A failure raises CommandError, so its
        empty output never counts as a good label.
        """
        result = self.env.runner.run([self.tool(), "-n", "-v", hostpath])
        output = (result.stdout + result.stderr).strip()
        if output:
            log.info("restorecon -n -v %s: %s", hostpath, hostrun.printable(output))
        return not output

    def context(self, hostpath):
        """The security.selinux attribute of ``hostpath`` itself, or None"""
        self._tripwire()
        self.env.hostfs.check_access(hostpath, "stat")
        getxattr = self._getxattr or os.getxattr
        local = os.path.join(self.env.root, normalize(hostpath)[1:])
        try:
            value = getxattr(local, "security.selinux", follow_symlinks=False)
        except (OSError, ValueError):
            return None
        return value.rstrip(b"\0").decode("ascii", errors="replace") or None


##############
# HostWriter #
##############


class HostWriter:
    """
    Changes host files: the production env.writer. Every method takes
    absolute host paths and raises HostWriteError when a path is not
    allowed or not safe. A change outside STORE_ROOTS needs an active step.

    ``faults`` is the tests' FaultPlan, None means the one of ``env``. Each
    fault point fires right before its action with the target host path:
    open-parent, st-dev, create-temp, write, fsync, chown, chmod, rename,
    fsync-dir, freeze, thaw, label and verify, and for SHARED_MEMORY unlink
    and create. thawed fires after a thaw.
    """

    def __init__(self, env, faults=None):
        self.env = env
        self._faults = faults
        # Replaced in tests, to show a directory on another filesystem
        self._fstat = os.fstat
        self._tripwire()

    def _tripwire(self):
        if tripwire_armed() and HostFS.leads_to_host_root(self.env.root):
            raise hostrun.HostAccessForbidden("HostWriter: the files of the real host")

    def _point(self, point, hostpath):
        if self._faults is not None:
            self._faults.hit(point, hostpath, self.env)
        else:
            self.env.fault_point(point, hostpath)

    def _authorize(self, hostpath, operation):
        """The normalized ``hostpath`` when ``operation`` is allowed there now"""
        self._tripwire()
        path = normalize(hostpath)
        if operation not in allowed_operations(path):
            raise HostWriteError(
                path,
                "not-allowed",
                _("bluevm-host may not change %(path)s (%(operation)s).")
                % {"path": hostrun.printable(path), "operation": operation},
            )
        frozen = self.env.frozen
        if frozen is not None and path.startswith(frozen.hostpath + "/"):
            raise frozen
        if self.env.active_step is None and not is_store_path(path):
            raise hostrun.HostChangeOutsideStep(
                "%s of %s would change the host outside a transaction step"
                % (operation, hostrun.printable(path))
            )
        return path

    @contextlib.contextmanager
    def _directory(self, hostpath, fire=None):
        """
        An open descriptor of the directory ``hostpath``; ``fire`` is the
        target path whose open-parent fault point comes first
        """
        if fire is not None:
            self._point("open-parent", fire)
        directory = open_trusted_dir(self.env, hostpath)
        try:
            yield directory
        finally:
            os.close(directory)

    # Reading

    def state(self, hostpath):
        """
        The FileState of ``hostpath`` itself; a missing directory above it
        means that it does not exist. PermissionError without root.
        """
        self._tripwire()
        path = normalize(hostpath)
        self.env.hostfs.check_access(path, "stat")
        parent, name = os.path.split(path)
        try:
            with self._directory(parent) as directory:
                return self._state_in(directory, name, path)
        except HostWriteError as e:
            if e.reason == "missing":
                return FileState(False)
            raise

    def _state_in(self, directory, name, path):
        """The FileState of ``name`` in the open ``directory``"""
        try:
            st = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return FileState(False)
        values = {"sha256": None, "size": None}
        if stat.S_ISREG(st.st_mode):
            ftype = "file"
            self.env.hostfs.check_access(path, "read")
            with self._reading(directory, name, path, trusted=False) as fd:
                values = _digest(fd, path)
                st = os.fstat(fd)
        elif stat.S_ISDIR(st.st_mode):
            ftype = "dir"
        elif stat.S_ISLNK(st.st_mode):
            ftype = "symlink"
        else:
            ftype = "other"
        return FileState(
            True,
            ftype,
            mode=stat.S_IMODE(st.st_mode),
            uid=st.st_uid,
            gid=st.st_gid,
            context=self.env.labeler.context(path),
            **values,
        )

    @contextlib.contextmanager
    def _reading(self, directory, name, path, trusted=True):
        """
        An open descriptor of the regular file ``name``, not through a
        symlink. ``trusted``, for content that the caller uses: a file of
        the store must be one that only root can change.
        """
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=directory)
        except FileNotFoundError:
            raise _missing(path) from None
        except PermissionError:
            raise
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise _unsafe(path, _("it is a symlink.")) from None
            with _os_errors(path):
                raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise _unsafe(path, _("it is not a regular file."))
            if trusted and is_store_path(path):
                _check_trusted(self.env, st, path)
            yield fd
        finally:
            os.close(fd)

    def read(self, hostpath, limit=READ_LIMIT):
        """The bytes of the regular file ``hostpath``, at most ``limit``"""
        self._tripwire()
        path = normalize(hostpath)
        self.env.hostfs.check_access(path, "read")
        parent, name = os.path.split(path)
        with self._directory(parent) as directory, self._reading(directory, name, path) as fd:
            chunks = []
            size = 0
            for chunk in _chunks(fd, path):
                size += len(chunk)
                if size > limit:
                    raise HostWriteError(
                        path,
                        "too-large",
                        _("%(path)s is larger than %(limit)d bytes.")
                        % {"path": hostrun.printable(path), "limit": limit},
                    )
                chunks.append(chunk)
        return b"".join(chunks)

    def list_dir(self, hostpath):
        """The sorted names in the directory ``hostpath``"""
        self._tripwire()
        path = normalize(hostpath)
        self.env.hostfs.check_access(path, "list")
        with self._directory(path) as directory, _os_errors(path):
            return sorted(os.listdir(directory))

    # Files

    def atomic_write(self, hostpath, data, mode, label=True, owner=None):
        """
        Make ``hostpath`` a file with the bytes ``data``, ``mode`` and
        ``owner`` (uid, gid), by default the trusted one, and return its
        FileState. ``label`` also gives it the label of the policy.
        """
        path = self._authorize(hostpath, "write")
        return self._replace(path, [data], mode, label, owner)

    def atomic_copy_in(self, src_hostpath, hostpath, mode, label=True, owner=None):
        """atomic_write() with the content of the file ``src_hostpath``, streamed"""
        return self._copy(src_hostpath, hostpath, mode, label, owner, trusted=True)

    def _copy(self, src_hostpath, hostpath, mode, label, owner, trusted):
        path = self._authorize(hostpath, "write")
        source = normalize(src_hostpath)
        self.env.hostfs.check_access(source, "read")
        parent, name = os.path.split(source)
        with self._directory(parent) as directory:
            with self._reading(directory, name, source, trusted) as fd:
                return self._replace(path, _chunks(fd, source), mode, label, owner)

    def copy_out(self, hostpath, dest_hostpath):
        """
        Copy the file ``hostpath`` to ``dest_hostpath`` in the store,
        streamed, mode 0600, and return the FileState of the copy. This also
        saves a damaged file of the store, whose mode may be wrong.
        """
        if not is_store_path(dest_hostpath):
            raise HostWriteError(
                dest_hostpath,
                "not-allowed",
                _("Backups are kept only below %(path)s.") % {"path": STORE_ROOTS[0]},
            )
        return self._copy(hostpath, dest_hostpath, 0o600, False, None, trusted=False)

    def sync(self, hostpath):
        """
        Put the file ``hostpath``, which another program wrote, and its name
        on the disk. What the other methods write is there when they return.
        The content does not change, so this needs neither an active step
        nor an entry in WRITE_ALLOWLIST.
        """
        self._tripwire()
        path = normalize(hostpath)
        self.env.hostfs.check_access(path, "read")
        parent, name = os.path.split(path)
        with self._directory(parent, fire=path) as directory:
            with self._reading(directory, name, path, trusted=False) as fd:
                self._point("fsync", path)
                with _os_errors(path):
                    os.fsync(fd)
            self._point("fsync-dir", path)
            with _os_errors(path):
                os.fsync(directory)

    def settle(self, hostpath):
        """
        Bring what another program changed below the directory ``hostpath``
        to its final place on the disk, as the methods here do for a change
        below /boot. After an fsync() a journal can still hold the new names
        and blocks. The kernel replays it, but GRUB does not: after a power
        cut GRUB would look for a replaced file in blocks that a later file
        may have got. A freeze empties the journal; dracut does the same
        after every image. It needs no active step, and it only fails when
        the file system stays frozen.
        """
        self._tripwire()
        path = normalize(hostpath)
        try:
            directory = open_trusted_dir(self.env, path)
        except (HostWriteError, OSError) as e:
            log.info("Could not settle %s: %s", path, e)
            return
        try:
            self._settle(directory, path, path)
        finally:
            os.close(directory)

    def _settle(self, directory, hostpath, path):
        """settle() of the open ``directory``; ``path`` is what the fault points name"""
        try:
            mountpoint = self._own_mount(directory, hostpath)
        except (HostWriteError, OSError) as e:
            log.info("The file system of %s is not known: %s", hostpath, e)
            mountpoint = None
        if mountpoint is not None:
            error = self._freeze_and_thaw(directory, mountpoint, path)
            if error is None:
                return
            log.info("Could not freeze %s: %s", mountpoint, error)
        try:
            self.env.filesystems.sync(directory)
        except OSError as e:
            log.info("Could not sync the file system of %s: %s", hostpath, e)

    def _own_mount(self, directory, hostpath):
        """
        Where the file system of the open ``directory`` at ``hostpath`` is
        mounted, or None when it must not be frozen
        """
        identify = self.env.filesystems.identify
        device, magic = identify(directory)
        if magic not in _FREEZABLE:
            return None
        for path in _NEVER_FROZEN:
            with self._directory(path) as other:
                if identify(other)[0] == device:
                    return None
        while hostpath != "/":
            parent = os.path.dirname(hostpath)
            with self._directory(parent) as above:
                if identify(above)[0] != device:
                    return hostpath
            hostpath = parent
        return None

    def _freeze_and_thaw(self, directory, mountpoint, path):
        """
        Returns the OSError when the file system could not be frozen; whoever
        has frozen it before has to thaw it. Until the thaw every write there
        waits, so nothing else happens in between: no signal, no log line.
        """
        self._point("freeze", path)
        error = stuck = None
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
        try:
            try:
                self.env.filesystems.freeze(directory)
            except OSError as e:
                error = e
            if error is None:
                self._point("thaw", path)
        finally:
            try:
                if error is None:
                    stuck = self._thaw(directory)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if stuck is not None:
            names = {"path": mountpoint, "error": stuck.strerror or stuck}
            names["command"] = _thaw_command(mountpoint)
            text = _(
                "%(path)s stays frozen, so no program can write there: %(error)s. Run "
                "'%(command)s' before anything else."
            )
            self.env.frozen = HostWriteError(mountpoint, "frozen", text % names, stuck.errno)
            raise self.env.frozen
        if error is None:
            log.debug("Froze and thawed %s", mountpoint)
            self._point("thawed", path)
        return error

    def _thaw(self, directory):
        """None, or the OSError when the file system stays frozen"""
        for tries in range(_THAW_TRIES):
            if tries:
                self.env.sleep(_THAW_PAUSE_SECONDS)
            try:
                self.env.filesystems.thaw(directory)
                return None
            except OSError as e:
                if e.errno == errno.EINVAL:
                    # Somebody else has thawed it
                    return None
                error = e
        return error

    def _replace(self, path, chunks, mode, label, owner):
        """Write ``chunks`` to a temp file, then rename it to ``path`` (section 5.2)"""
        owner = owner or (self.env.trusted_uid, self.env.trusted_gid)
        label = label and self._gets_label(path)
        parent, name = os.path.split(path)
        with contextlib.ExitStack() as stack:
            target_dir = stack.enter_context(self._directory(parent, fire=path))
            temp_dir = target_dir
            if staging_dir(path) != parent:
                temp_dir = stack.enter_context(self._directory(staging_dir(path)))
            self._point("st-dev", path)
            if self._fstat(temp_dir).st_dev != self._fstat(target_dir).st_dev:
                raise HostWriteError(
                    path,
                    "other-filesystem",
                    _("%(path)s is on another filesystem than %(staging)s.")
                    % {"path": hostrun.printable(path), "staging": staging_dir(path)},
                )
            self._check_target(target_dir, name, path)
            temp = "%s%s.%s%s" % (TEMP_PREFIX, name, self.env.rand_hex(4), TEMP_SUFFIX)
            self._point("create-temp", path)
            with _os_errors(path):
                fd = os.open(temp, _TEMP_FLAGS, 0o600, dir_fd=temp_dir)
            try:
                try:
                    sha256 = self._fill(fd, chunks, path)
                    self._finish_temp(fd, path, mode, owner)
                finally:
                    os.close(fd)
                self._point("rename", path)
                with _os_errors(path):
                    os.replace(temp, name, src_dir_fd=temp_dir, dst_dir_fd=target_dir)
            except BaseException:
                _unlink_quietly(temp, temp_dir)
                raise
            self._point("fsync-dir", path)
            with _os_errors(path):
                os.fsync(target_dir)
                if temp_dir != target_dir:
                    os.fsync(temp_dir)
            if path.startswith(_BOOT + "/"):
                self._settle(target_dir, parent, path)
        log.debug("Wrote %s (%04o)", path, mode)
        if label:
            self._label(path)
        return self._read_back(path, sha256, mode, owner)

    @staticmethod
    def _check_target(directory, name, path):
        """Only a regular file or nothing may be replaced"""
        try:
            st = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(st.st_mode):
            raise _unsafe(path, _("it is not a regular file."))

    def _fill(self, fd, chunks, path):
        """Write ``chunks`` to ``fd`` and return their sha256"""
        digest = hashlib.sha256()
        self._point("write", path)
        for chunk in chunks:
            digest.update(chunk)
            view = memoryview(chunk)
            with _os_errors(path):
                while view:
                    view = view[os.write(fd, view) :]
        self._point("fsync", path)
        with _os_errors(path):
            os.fsync(fd)
        return digest.hexdigest()

    def _finish_temp(self, fd, path, mode, owner):
        """The final owner and mode, on disk before the rename"""
        self._point("chown", path)
        with _os_errors(path):
            os.fchown(fd, *owner)
        self._point("chmod", path)
        with _os_errors(path):
            os.fchmod(fd, mode)
            os.fsync(fd)

    def _gets_label(self, path):
        """
        True when ``path`` must be labelled: never in the store, and not
        without SELinux. A restorecon that the Runner would refuse in
        _label() stops the write here, before any change.
        """
        if is_store_path(path) or not self.env.labeler.enabled():
            return False
        self.env.runner.authorize([self.env.labeler.tool(), path], mutating=True)
        return True

    def _label(self, path):
        self._point("label", path)
        self.env.labeler.restore(path)
        if not self.env.labeler.check(path):
            raise HostWriteError(
                path,
                "label",
                _("%(path)s did not get the SELinux label of the policy.")
                % {"path": hostrun.printable(path)},
            )

    def _read_back(self, path, sha256, mode, owner):
        """
        The state of the written file, or HostWriteError "verify": never
        "unsafe-path" for ``path``, which says that it was not replaced
        """
        self._point("verify", path)
        wanted = FileState(True, "file", sha256, mode=mode, uid=owner[0], gid=owner[1])
        try:
            found = self.state(path)
        except HostWriteError as e:
            log.info("%s", e)
            found = FileState(False)
        if not found.same_as(wanted):
            raise HostWriteError(
                path,
                "verify",
                _("%(path)s does not have the content, mode and owner that were written.")
                % {"path": hostrun.printable(path)},
            )
        return found

    def remove(self, hostpath, expect=None):
        """
        Remove the file ``hostpath`` (a symlink itself, never its target).
        With the FileState ``expect``, only when it still is in that state.
        """
        path = self._authorize(hostpath, "remove")
        parent, name = os.path.split(path)
        with self._directory(parent, fire=path) as directory:
            try:
                st = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                raise _missing(path) from None
            if stat.S_ISDIR(st.st_mode):
                raise _unsafe(path, _("it is a directory."))
            if expect is not None and not self._state_in(directory, name, path).same_as(expect):
                raise HostWriteError(
                    path,
                    "changed",
                    _("%(path)s is not the file that was expected; it was not removed.")
                    % {"path": hostrun.printable(path)},
                )
            with _os_errors(path):
                os.unlink(name, dir_fd=directory)
            self._point("fsync-dir", path)
            with _os_errors(path):
                os.fsync(directory)
            if path.startswith(_BOOT + "/"):
                self._settle(directory, parent, path)
        log.debug("Removed %s", path)

    def temp_files(self, hostpath):
        """
        The host paths of the temp files that a crash left while
        ``hostpath`` was written, in its staging directory and in its own.
        Only the names that _replace() gives for this very target match.
        """
        target = normalize(hostpath)
        found = []
        for directory in sorted({staging_dir(target), os.path.dirname(target)}):
            try:
                names = self.list_dir(directory)
            except HostWriteError as e:
                if e.reason == "missing":
                    continue
                raise
            found += [directory + "/" + name for name in names if is_temp_name(name, target)]
        return found

    def remove_temp_files(self, hostpath):
        """Remove the temp_files() of ``hostpath`` and return their host paths"""
        found = self.temp_files(self._authorize(hostpath, "remove"))
        for path in found:
            self.remove(path)
        return found

    # Directories

    def make_dir(self, hostpath, mode, finish=False):
        """
        Create the directory ``hostpath`` with exactly ``mode``, the trusted
        owner and the label of the policy. True when it was created, False
        when a directory is already there. That one stays as it is, but in
        the store, or with ``finish``, it gets its mode again, which a call
        that stopped right after the mkdir has left at 0700.
        """
        path = self._authorize(hostpath, "mkdir")
        label = self._gets_label(path)
        parent, name = os.path.split(path)
        with self._directory(parent, fire=path) as directory:
            created = True
            try:
                with _os_errors(path):
                    os.mkdir(name, 0o700, dir_fd=directory)
            except HostWriteError as e:
                if e.errno != errno.EEXIST:
                    raise
                created = False
            child = _open_component(name, directory, path)
            try:
                finish = finish or is_store_path(path)
                unfinished = created or (finish and self._wrong_dir(child, mode, path))
                if unfinished:
                    self._finish_dir(child, path, mode)
                    self._point("fsync-dir", path)
                    with _os_errors(path):
                        os.fsync(directory)
            finally:
                os.close(child)
        if unfinished:
            log.debug("Created %s (%04o)", path, mode)
            if label:
                self._point("label", path)
                self.env.labeler.restore(path)
        return created

    def _wrong_dir(self, fd, mode, path):
        """True when the directory ``fd`` needs its mode again"""
        st = os.fstat(fd)
        if st.st_uid != self.env.trusted_uid:
            _check_trusted(self.env, st, path)
        return stat.S_IMODE(st.st_mode) != mode

    def _finish_dir(self, fd, path, mode):
        self._point("chown", path)
        with _os_errors(path):
            os.fchown(fd, self.env.trusted_uid, self.env.trusted_gid)
        self._point("chmod", path)
        with _os_errors(path):
            os.fchmod(fd, mode)
            os.fsync(fd)

    def remove_dir_if_empty(self, hostpath):
        """
        Remove the directory ``hostpath``: True when it is gone, also when
        it was gone before, False when it is not empty and stays
        """
        path = self._authorize(hostpath, "rmdir")
        parent, name = os.path.split(path)
        try:
            with self._directory(parent, fire=path) as directory:
                found = self._state_in(directory, name, path)
                if not found.exists:
                    return True
                if found.ftype != "dir":
                    raise _unsafe(path, _("it is not a directory."))
                try:
                    with _os_errors(path):
                        os.rmdir(name, dir_fd=directory)
                except HostWriteError as e:
                    if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                        return False
                    raise
                self._point("fsync-dir", path)
                with _os_errors(path):
                    os.fsync(directory)
        except HostWriteError as e:
            if e.reason == "missing":
                return True
            raise
        log.debug("Removed the directory %s", path)
        return True

    # The shared memory file

    @contextlib.contextmanager
    def _shared_memory_dir(self, path):
        """An open descriptor of the directory of SHARED_MEMORY, the target ``path``"""
        self._point("open-parent", path)
        directory = open_sticky_dir(self.env, os.path.dirname(path))
        try:
            yield directory
        finally:
            os.close(directory)

    def _unlink_shared_memory(self, directory, path):
        """Take the name of the regular file ``path`` away, when there is one"""
        name = os.path.basename(path)
        self._check_target(directory, name, path)
        self._point("unlink", path)
        with _os_errors(path), contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)

    def make_shared_memory(self):
        """
        Put a new, empty file with the mode 0600 at SHARED_MEMORY and return
        its (device, inode). A regular file that is there goes, whoever made
        it, without a look at its content. A program that has it open keeps
        it and does not get the new one.
        """
        path = self._authorize(SHARED_MEMORY, "make-shared-memory")
        with self._shared_memory_dir(path) as directory:
            self._unlink_shared_memory(directory, path)
            self._point("create", path)
            with _os_errors(path):
                try:
                    fd = os.open(os.path.basename(path), _TEMP_FLAGS, 0o600, dir_fd=directory)
                except FileExistsError as e:
                    text = _("Another program made %(path)s at the same moment.")
                    raise HostWriteError(path, "io", text % {"path": path}, e.errno) from e
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
        log.debug("Made %s", path)
        return st.st_dev, st.st_ino

    def remove_shared_memory(self):
        """
        Remove the regular file SHARED_MEMORY, when there is one. A program
        that has it open keeps it.
        """
        path = self._authorize(SHARED_MEMORY, "remove-shared-memory")
        with self._shared_memory_dir(path) as directory:
            self._unlink_shared_memory(directory, path)
        log.debug("Removed %s", path)


def boot_read_only(hostfs):
    """
    The mount option that says why nothing can be written below /boot, or
    None: "ro", or "emergency_ro", which ext4 has after an error and which
    statvfs() does not tell
    """
    options = {}
    for line in (hostfs.read_text("/proc/mounts") or "").splitlines():
        fields = line.split(" ")
        if len(fields) > 3:
            # Of several mounts at one place the last one is in use
            options[fields[1]] = fields[3].split(",")
    found = options.get(_BOOT) or options.get("/") or []
    return next((option for option in ("emergency_ro", "ro") if option in found), None)


def read_only_advice(txid=None):
    """What to do about a read-only /boot, also when the rollback of ``txid`` found it so"""
    if txid is None:
        return _(
            "Restart the computer, then run the command again. If /boot is still read-only then, "
            "look at its line in /etc/fstab."
        )
    return _(
        "Restart the computer, then run 'sudo bluevm-host rollback %(txid)s' again. If /boot is "
        "still read-only then, look at its line in /etc/fstab."
    ) % {"txid": txid}


# As the tools print them, which run in the C locale
_ROOM_ERRORS = {errno.EROFS: "Read-only file system", errno.ENOSPC: "No space left on device"}


def room_error(error):
    """
    EROFS or ENOSPC when ``error``, an exception or what a tool wrote, says
    that a file system is read-only or full, else None
    """
    number = getattr(error, "errno", None)
    if number in _ROOM_ERRORS:
        return number
    text = str(error)
    return next((number for number, cause in _ROOM_ERRORS.items() if cause in text), None)


def _thaw_command(mountpoint):
    return "sudo fsfreeze -u " + shlex.quote(mountpoint)


def thaw_commands(env):
    """What has to run first when a file system stays frozen, as a list for manual_undo()"""
    return [] if env.frozen is None else [_thaw_command(env.frozen.hostpath)]


def _chunks(fd, path):
    """The content of ``fd`` in pieces of at most 1 MiB"""
    while True:
        with _os_errors(path):
            chunk = os.read(fd, _CHUNK)
        if not chunk:
            return
        yield chunk


def _digest(fd, path):
    """{"sha256", "size"} of what is left to read from ``fd``"""
    digest = hashlib.sha256()
    size = 0
    for chunk in _chunks(fd, path):
        digest.update(chunk)
        size += len(chunk)
    return {"sha256": digest.hexdigest(), "size": size}


def _unlink_quietly(name, directory):
    """Remove a temp file after a failure, whose own error goes on"""
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.info("Could not remove the temp file %s: %s", name, e)
