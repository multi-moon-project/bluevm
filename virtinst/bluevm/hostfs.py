# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Read-only access to host files such as sysfs, procfs and /dev.

blueVM code never opens host paths directly. It goes through a HostFS
object, so unit tests can point it at a fake tree in a temporary
directory instead of the machine that runs the tests.

local_hostfs() holds blueVM's local-host policy: it decides whether a
connection may read the files of the machine blueVM runs on.

Tests model an unprivileged user with HostFS(root, deny=...): the deny set
takes away the paths that only root may read on Fedora
(hostrun.ROOT_ONLY_PATHS). Production code never passes one.
"""

import errno
import fnmatch
import os
import stat

from .. import xmlutil

# The most symlinks that one path lookup follows, as in the Linux kernel
_MAXSYMLINKS = 40
# The kernel refuses a path text of PATH_MAX bytes or more (the terminating
# NUL byte counts)
_PATH_MAX = 4096

# Kinds of the entries of a deny set, see HostFS
DENY_DIR = "dir"
DENY_FILE = "file"
DENY_LINK = "link"
_DENY_KINDS = (DENY_DIR, DENY_FILE, DENY_LINK)
# What each access of check_access() may not touch at the path itself; a
# path below a "dir" entry is refused for every access
_ACCESS_KINDS = {
    "stat": (),
    "list": (DENY_DIR, DENY_LINK),
    "read": (DENY_DIR, DENY_FILE, DENY_LINK),
}


class _NulByteError(ValueError):
    """A host path with a NUL byte, refused like open() does"""


class HostAccessForbidden(RuntimeError):
    """
    Code was about to reach the real host while tripwire_armed() is true.
    A RuntimeError, so callers that expect a RuntimeError still catch it.
    """


class RootOnlyRead(AssertionError):
    """
    A lenient read method (exists(), isdir(), read_text(), listdir(),
    readlink_basename()) was used on a path that the deny set of the HostFS
    takes away. Those methods would turn "permission denied" into
    "missing", so code must read root-only paths with the strict methods,
    which raise PermissionError like the real host. Only tests pass a deny
    set; the test suite records every instance.
    """


class _Denied(PermissionError):
    """EACCES caused by a deny set. The strict methods pass it on."""


def tripwire_armed():
    """
    True inside the test suite. pytest sets PYTEST_CURRENT_TEST while a test
    runs, which keeps the tripwire armed when a test module has removed
    VIRTINST_TEST_SUITE (some upstream test modules do). While it is armed,
    nothing in blueVM may reach the real host.
    """
    return xmlutil.in_testsuite() or "PYTEST_CURRENT_TEST" in os.environ


# The name before tripwire_armed() became public
_tripwire_armed = tripwire_armed


def _is_within(path, top):
    """True when the normalized absolute ``path`` is ``top`` or below it."""
    return path == top or path.startswith(os.path.join(top, ""))


def _names(path):
    """The names in the normalized ``path``, without empty ones"""
    return [name for name in path.split("/") if name]


def _check_usable(path):
    """
    Raise like open() and os.stat() when the text ``path`` cannot name a
    file: UnicodeEncodeError for a name that cannot be encoded (a lone
    surrogate), checked first as they do, then ValueError for a NUL byte.
    Names with bytes that are not UTF-8, as os.listdir() gives them
    (surrogateescape), encode back to those bytes and are fine.
    """
    os.fsencode(path)
    if "\0" in path:
        raise _NulByteError("embedded null byte")


def _parse_deny(deny):
    """The deny set ``deny`` as a tuple of (names, kind); () for None"""
    entries = []
    for pattern, kind in deny or ():
        if kind not in _DENY_KINDS:
            raise ValueError("Unknown kind %r of the deny entry %r" % (kind, pattern))
        if not pattern.startswith("/"):
            raise ValueError("The deny entry %r is not an absolute host path" % pattern)
        entries.append((tuple(_names(os.path.normpath(pattern))), kind))
    return tuple(entries)


def _matches(names, pattern):
    """True when the names of a host path match those of a deny pattern"""
    if len(names) != len(pattern):
        return False
    return all(fnmatch.fnmatchcase(name, part) for name, part in zip(names, pattern))


class HostFS:
    """
    Read-only view of the host filesystem below ``root``.

    Methods take absolute host paths such as "/sys/kernel/iommu_groups".
    The lenient read methods, exists(), isdir(), read_text(), listdir()
    and readlink_basename(), never raise for a read error: each returns
    its documented fallback value instead. The strict read methods,
    read_bytes(), lstat(), readlink(), getxattr(), listdir_strict() and
    resolve(), raise that OSError. For may_open() every such error is an
    answer, "denied" too: False. A host path with a NUL byte or a name that
    cannot be encoded names no file, also where normalizing would drop that
    name: exists() and isdir() give False, and the other read methods raise
    ValueError like open().

    A host path that leads outside the root raises ValueError. path()
    checks the normalized text, so ".." cannot climb out. Below a fake
    root, the read methods also follow symlinks themselves, one name at a
    time from the resolved root, and check each step before they take it.
    They raise ValueError at the first step that would leave the root: a
    ".." above the root, even if the path would come back later, or an
    absolute link target that starts neither with the root as given nor
    with the root as resolved. Absolute targets are host paths, so in a
    fake tree they must point to the tree's own location; a target through
    some other symlink outside the root raises. Like the kernel, one lookup
    follows at most 40 symlinks, and a loop, a missing name or a name that
    is not a directory is a read error. exists(), isdir(), read_text(),
    read_bytes(), listdir(), listdir_strict() and resolve() follow every
    symlink on the way; readlink_basename(), readlink(), lstat(),
    getxattr() and may_open() look at the last name itself and only follow
    the directories above it.

    Creating a HostFS resolves the root path once, the way the kernel looks
    it up, so the result does not depend on the Python version. A root the
    kernel cannot look up raises like os.stat(): UnicodeEncodeError or
    ValueError for a name that cannot be encoded or a NUL byte, wherever it
    is in the path, FileNotFoundError for an empty root text, OSError
    ENAMETOOLONG for a root text of 4096 bytes or more, else that OSError.
    Only a missing name is accepted: a root that does not exist yet stands
    for the path where it will be, unless a ".." follows the missing name.
    A ".." in the root path goes up from where the name before it leads, as
    in the kernel; when the normalized path, which path() and absolute
    symlink targets use, leads elsewhere, that raises ValueError. Before
    each lookup, the read methods check the resolved root itself: it must
    be a directory, not a symlink, and the same one (st_dev and st_ino) as
    when it was first seen, when the HostFS was created or, for a root made
    later, at the first read that finds it as a directory. Else they raise
    ValueError, so a root symlink that is re-pointed later, or a root that
    is replaced by a symlink or by another directory, does not move the
    view.

    So, as long as the tree does not change while a method runs, the read
    methods open, list, stat(), lstat(), readlink(), getxattr() and
    access() only the resolved root and paths below it. Only creating a
    HostFS looks outside, to resolve the root path. No path can leave the
    real root "/", so there paths are used as they are, without resolving
    symlinks or checking the root; only resolve() walks them, and there
    "/.." is "/".

    The directories above the root are checked only through the root. Only
    creating a HostFS resolves them and checks where they lead, the
    tripwire included. Later, the read methods only check that each path
    they use is the resolved root or below it as text, while the kernel
    goes through those directories again on every lookup. Once the root is
    pinned, the root check refuses a change above it that makes the
    resolved root path name another directory. Out of scope is a root that
    is not pinned yet: a root made later, or one that is not a directory
    yet, is pinned only at the first read that finds it as a directory.
    Until then, a directory above it that is made or replaced as a symlink,
    also one that was still missing, moves the view to where the symlink
    leads, even onto the real host, and nothing raises.

    For tests: while a HostFS is in use, never make a directory above its
    root a symlink, also not one that is still missing. A root that is
    removed and made again after it was first seen is another directory,
    so the read methods refuse it, unless the filesystem gives the new
    directory the inode number of the old one: then they accept it. Create
    a new HostFS after making a root again.

    ``deny`` (tests only) models an unprivileged user on Fedora. It is a
    list of (pattern, kind): absolute host paths whose names are matched
    one at a time with fnmatchcase(), so "*" never crosses "/". The kinds
    are the permissions that Fedora gives root only:

    - "dir", a 0700 directory: the directory itself can be looked at
      (lstat(), getxattr(), exists(), isdir()), but listing it and every
      access below it are denied, ".." included.
    - "file", a 0600 file in a readable directory: lstat(), getxattr(),
      exists() and isdir() work, opening and reading it is denied.
    - "link", like /proc/<pid>/exe of another user's process: lstat() and
      getxattr() work, reading or following the link is denied (readlink(),
      readlink_basename(), exists() and every method that follows it).

    The walk applies them at each step, also to symlinks that lead into a
    denied directory. A denied strict method raises PermissionError
    (EACCES) like the real host; a denied lenient method raises
    RootOnlyRead, because code must never read a root-only path leniently.
    may_open() gives False below a "dir" entry and for any entry itself.
    check_access() applies the same set for code that reads host files
    without this HostFS. A deny set needs a fake root.

    ``getxattr`` (tests only) stands in for os.getxattr(), so that files
    have SELinux labels without SELinux; None looks os.getxattr() up at
    call time.
    """

    def __init__(self, root="/", deny=None, getxattr=None):
        self._deny = _parse_deny(deny)
        self._getxattr = getxattr
        given = os.fspath(root)
        # A NUL byte or a name that cannot be encoded raises like os.stat(),
        # wherever it is: also after a missing name, never looked up here
        _check_usable(given)
        # The kernel limits the text it is given, before any lookup
        if not given:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), given)
        if len(os.fsencode(given)) >= _PATH_MAX:
            raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), given)
        # Absolute as with os.path.abspath(), but resolved before the text
        # is normalized: like the kernel, a ".." after a symlink goes up
        # from the link's target
        if not os.path.isabs(given):
            given = os.path.join(os.getcwd(), given)
        names = given.split("/")
        root = os.path.normpath(given)
        self.root = root
        # Like the kernel: "//" and symlinks to "/" are the real root too
        realroot = self._resolve(os.sep, names)
        is_host_root = realroot == os.sep
        if is_host_root and tripwire_armed():
            # Tripwire: tests must use a fake tree, never the real host
            raise HostAccessForbidden("HostFS must not read the real host inside the test suite")
        if ".." in names and not self._text_leads_to(realroot):
            raise ValueError(
                "HostFS root %(given)r leads to %(realroot)s, but the normalized "
                "path %(root)s does not" % {"given": given, "realroot": realroot, "root": root}
            )
        # Resolved once: the read methods walk from here, so they stay in
        # the directory the tripwire checked even if a root symlink is
        # re-pointed later
        self._realroot = realroot
        # The names an absolute symlink target must start with to be inside
        self._tops = (_names(realroot), _names(root))
        self._is_host_root = is_host_root
        if self._deny and is_host_root:
            raise ValueError("A deny set is for tests: it needs a fake root, not the real host")
        # st_dev and st_ino of the root directory, pinned when it is first
        # seen: now, or at the first read for a root made later
        self._rootid = None
        if not is_host_root and os.path.isdir(realroot):
            self._check_root("/")

    def __repr__(self):
        return "<HostFS root=%s>" % self.root

    @staticmethod
    def leads_to_host_root(root):
        """
        True when the path ``root`` leads to the real root "/" the way
        HostFS(root) resolves it, like the kernel: "//", "/.." and symlinks
        to "/" too. Only the names of ``root`` are looked up, nothing at or
        below "/" itself, and nothing is read. A root that the kernel cannot
        look up gives False: HostFS() raises for it.
        """
        given = os.fspath(root)
        try:
            _check_usable(given)
            if not given or len(os.fsencode(given)) >= _PATH_MAX:
                return False
            if not os.path.isabs(given):
                given = os.path.join(os.getcwd(), given)
            # Without a host path, _resolve() uses no state of the HostFS
            return HostFS._resolve(HostFS.__new__(HostFS), os.sep, given.split("/")) == os.sep
        except (OSError, ValueError):
            return False

    def _text_leads_to(self, realroot):
        """
        True when the root as normalized text leads to ``realroot`` too.
        path() and absolute symlink targets use that text. Normalizing
        drops a ".." together with the name before it, so after a symlink
        the text can name another place than the kernel finds.
        """
        try:
            return self._resolve(os.sep, _names(self.root)) == realroot
        except OSError:
            return False

    def _leaves(self, hostpath, why=None):
        """Return the ValueError for a ``hostpath`` that leaves the root"""
        message = "Host path %(hostpath)r leaves the HostFS root %(root)s" % {
            "hostpath": hostpath,
            "root": self.root,
        }
        if why:
            message += ": " + why
        return ValueError(message)

    def path(self, hostpath):
        """
        Return the local path of the absolute host path ``hostpath``,
        normalized as text: ".." is collapsed and symlinks are not
        resolved. Raise ValueError when it leaves the root, and like open()
        when it has a name that cannot be encoded or a NUL byte: checked
        first, as normalizing could drop that name.
        """
        _check_usable(hostpath)
        local = os.path.normpath(os.path.join(self.root, hostpath.lstrip("/")))
        if not _is_within(local, self.root):
            raise self._leaves(hostpath)
        return local

    def _follow(self, hostpath, last=True):
        """
        Return the local path that a read method uses for ``hostpath``:
        below a fake root, the path below the resolved root that _resolve()
        finds. With ``last`` False the last name stays as it is, so a link
        can be read itself. Raise ValueError when the path leaves the root.
        The read methods call this inside their try blocks: an OSError
        while resolving is a read error like any other.
        """
        local = self.path(hostpath)
        if self._is_host_root:
            # Every path is inside "/": use it unresolved, so that magic
            # links such as /proc/<pid>/fd/<n> work as usual
            return local
        self._check_root(hostpath)
        names = _names(local[len(self.root) :])
        if last or not names:
            # The root is the top directory of the view, never a link in it
            return self._resolve(self._realroot, names, hostpath)
        return os.path.join(self._resolve(self._realroot, names[:-1], hostpath), names[-1])

    def _check_root(self, hostpath):
        """
        Raise ValueError for ``hostpath`` unless the resolved root is a
        directory, not a symlink, and the same one as when it was first
        seen: its st_dev and st_ino are pinned then. Only the root itself
        is looked at. A missing root raises OSError, a read error.
        """
        st = os.lstat(self._realroot)
        if not stat.S_ISDIR(st.st_mode):
            raise self._leaves(hostpath, "%s is a symlink or not a directory now" % self._realroot)
        if self._rootid is None:
            self._rootid = (st.st_dev, st.st_ino)
        elif (st.st_dev, st.st_ino) != self._rootid:
            raise self._leaves(hostpath, "%s is another directory now" % self._realroot)

    def _resolve(self, top, names, hostpath=None, passed=None):
        """
        Return where the names ``names`` lead from the directory ``top``,
        with every symlink resolved. Like the kernel, take one name at a
        time: ".." goes to the parent of the directory reached so far, a
        relative link target goes on from the link's directory and an
        absolute one from the top. Raise OSError like the kernel when a
        name is missing or not a directory, or after 40 symlinks.

        With ``hostpath``, ``top`` is the resolved root and each step is
        checked before it is taken, so nothing outside the root is looked
        at: raise ValueError at the first one that would leave the root,
        except for the real root, where "/.." is "/". The deny set is
        applied at each step too. Without, ``top`` is "/" and this resolves
        the root path itself: there is nothing to leave, "/.." is "/", and
        a missing name gives the path where the root will be, unless a ".."
        follows it.

        ``passed``, a list, gets each directory in which a name was looked
        up, in the order of the walk.
        """
        # Not os.path.realpath(): before Python 3.13 it stops at a symlink
        # loop and collapses a ".." after it as text, which can lead out
        resolved = top
        todo = names[::-1]
        links = 0
        link = None
        while todo:
            name = todo.pop()
            if name in ("", "."):
                continue
            # Each step, ".." too, looks a name up in the directory reached
            # so far
            if passed is not None:
                passed.append(resolved)
            if hostpath is not None and self._deny:
                self._refuse(hostpath, resolved, (DENY_DIR,))
            if name == "..":
                if hostpath is not None and resolved == top:
                    if self._is_host_root:
                        continue
                    raise self._leaves(hostpath, "'..' climbs above it after %s" % link)
                resolved = os.path.dirname(resolved)
                continue
            path = os.path.join(resolved, name)
            try:
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                if hostpath is not None or ".." in todo:
                    raise
                # A root that does not exist yet: the names left are plain
                return os.path.join(path, *[n for n in reversed(todo) if n not in ("", ".")])
            if not stat.S_ISLNK(mode):
                if todo and not stat.S_ISDIR(mode):
                    raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
                resolved = path
                continue
            links += 1
            if links > _MAXSYMLINKS:
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), path)
            if hostpath is not None and self._deny:
                # Following a link reads it
                self._refuse(hostpath, path, (DENY_LINK,))
            target = os.readlink(path)
            link = "the symlink %(path)s -> %(target)s" % {"path": path, "target": target}
            rest = target.split("/")
            if target.startswith("/"):
                if hostpath is not None:
                    # A host path: inside only below the root
                    rest = self._below_root(target)
                    if rest is None:
                        raise self._leaves(hostpath, link + " points outside")
                resolved = top
            todo.extend(reversed(rest))
        return resolved

    def _below_root(self, target):
        """
        Return the names of the absolute symlink target ``target`` after
        the root as resolved or as given, or None when it starts with
        neither. Empty and "." names on the way to the root are skipped.
        """
        for top in self._tops:
            rest = target.split("/")
            done = 0
            while rest and done < len(top):
                name = rest.pop(0)
                if name in ("", "."):
                    continue
                if name != top[done]:
                    break
                done += 1
            if done == len(top):
                return rest
        return None

    def _hostpath_of(self, local):
        """The host path of ``local``, the resolved root or a path below it"""
        if self._realroot == os.sep:
            return local
        return local[len(self._realroot) :] or os.sep

    def _refuse(self, hostpath, local, kinds):
        """
        Raise _Denied for ``hostpath`` when the host path of ``local``
        matches a deny entry of one of the ``kinds``
        """
        names = _names(self._hostpath_of(local))
        for pattern, kind in self._deny:
            if kind in kinds and _matches(names, pattern):
                raise _Denied(errno.EACCES, os.strerror(errno.EACCES), hostpath)

    def _check_use(self, hostpath, use):
        """
        With a deny set, raise _Denied when it takes away what ``use``
        needs at the end of the walk to ``hostpath``: "stat", "readlink" or
        "access" look the last name up in its directory, "readlink" also
        reads that link and "access" also asks for the rights on that file,
        "list" lists the directory the path leads to and "read" opens the
        file it leads to. The steps on the way are checked by the walk
        itself. Without a deny set this does nothing.
        """
        if not self._deny:
            return
        if use in ("stat", "readlink", "access"):
            local = self._follow(hostpath, last=False)
            if local != self._realroot:
                self._refuse(hostpath, os.path.dirname(local), (DENY_DIR,))
            if use == "readlink":
                self._refuse(hostpath, local, (DENY_LINK,))
            elif use == "access":
                self._refuse(hostpath, local, _DENY_KINDS)
            return
        # The walk refused a "link" entry on the way, the last name included
        kinds = (DENY_DIR, DENY_FILE) if use == "read" else (DENY_DIR,)
        self._refuse(hostpath, self._follow(hostpath), kinds)

    def check_access(self, hostpath, access):
        """
        For code that reads host files without this HostFS, such as the
        safe writer, the transaction store and the SELinux labeler: raise
        PermissionError (EACCES) when the deny set takes away ``access`` to
        the absolute host path ``hostpath``. ``access`` is "stat" (lstat()),
        "list" or "read". A path below a "dir" entry is denied for every
        access; "list" is also denied for a "dir" or "link" entry itself,
        "read" for any entry itself. The normalized text decides, because
        those callers refuse symlinks on the way. Without a deny set, which
        is how production always runs, this does nothing.
        """
        if access not in _ACCESS_KINDS:
            raise ValueError("Unknown access %r" % access)
        if not self._deny:
            return
        names = _names(self.path(hostpath)[len(self.root) :])
        for pattern, kind in self._deny:
            below = kind == DENY_DIR and len(pattern) < len(names)
            if below and _matches(names[: len(pattern)], pattern):
                raise _Denied(errno.EACCES, os.strerror(errno.EACCES), hostpath)
            if kind in _ACCESS_KINDS[access] and _matches(names, pattern):
                raise _Denied(errno.EACCES, os.strerror(errno.EACCES), hostpath)

    def _root_only(self, hostpath, error):
        """The RootOnlyRead for a lenient read that the deny set refused"""
        return RootOnlyRead(
            "Host path %(hostpath)r is readable by root only; read it with a "
            "strict method (%(error)s)" % {"hostpath": hostpath, "error": error}
        )

    def _test(self, check, hostpath):
        """Return ``check`` (os.path.exists or isdir) of ``hostpath``"""
        try:
            return check(self._follow(hostpath))
        except _Denied as e:
            raise self._root_only(hostpath, e) from e
        except (OSError, UnicodeEncodeError, _NulByteError):
            # A path with a name that cannot be encoded or a NUL byte names
            # no file: os.path.exists() and isdir() give False too
            return False

    def exists(self, hostpath):
        return self._test(os.path.exists, hostpath)

    def isdir(self, hostpath):
        return self._test(os.path.isdir, hostpath)

    def read_text(self, hostpath, default=None):
        """
        Return the content of a text file with surrounding whitespace
        stripped, or ``default`` if the file cannot be read.
        """
        try:
            self._check_use(hostpath, "read")
            with open(self._follow(hostpath), encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except _Denied as e:
            raise self._root_only(hostpath, e) from e
        except OSError:
            return default

    def listdir(self, hostpath):
        """Return the sorted entries of a directory, or [] if it cannot be read."""
        try:
            self._check_use(hostpath, "list")
            return sorted(os.listdir(self._follow(hostpath)))
        except _Denied as e:
            raise self._root_only(hostpath, e) from e
        except OSError:
            return []

    def readlink_basename(self, hostpath):
        """
        Return the last component of a symlink target, for example the
        driver name behind /sys/bus/pci/devices/<addr>/driver, or None if
        ``hostpath`` is not a readable symlink. The link is not followed,
        so its target may point anywhere; the directories above it must
        resolve inside the root.
        """
        try:
            self._check_use(hostpath, "readlink")
            target = os.readlink(self._follow(hostpath, last=False))
        except _Denied as e:
            raise self._root_only(hostpath, e) from e
        except OSError:
            return None
        return os.path.basename(target.rstrip("/")) or None

    def may_open(self, hostpath, mode):
        """
        True when this user has the rights to open ``hostpath`` for
        ``mode``: os.R_OK, os.W_OK or both. This is os.access(), so ACLs
        count and nothing is opened. False when the file is missing or
        denied, and for a symlink, which is not followed.
        """
        if mode not in (os.R_OK, os.W_OK, os.R_OK | os.W_OK):
            # os.O_RDONLY too: for os.access() it only means "exists"
            raise ValueError("Unknown mode %r" % (mode,))
        try:
            self._check_use(hostpath, "access")
            local = self._follow(hostpath, last=False)
            # Asked about a symlink itself, os.access() always says yes
            if stat.S_ISLNK(os.lstat(local).st_mode):
                return False
            return os.access(local, mode, follow_symlinks=False)
        except OSError:
            return False

    #########################
    # Strict read methods   #
    #########################

    def read_bytes(self, hostpath, limit=None):
        """
        Return the content of a file as bytes, with ``limit`` only that many
        from its start. Raise OSError when it cannot be read, PermissionError
        among them, unlike read_text().
        """
        self._check_use(hostpath, "read")
        with open(self._follow(hostpath), "rb") as f:
            return f.read(limit)

    def lstat(self, hostpath):
        """
        os.lstat() of ``hostpath``: the last name is not followed, the
        directories above it are. Raise OSError when it cannot be looked at.
        """
        self._check_use(hostpath, "stat")
        return os.lstat(self._follow(hostpath, last=False))

    def getxattr(self, hostpath, name):
        """
        os.getxattr() of ``hostpath``: the bytes of the extended attribute
        ``name``. The last name is not followed: a symlink gives its own
        attributes, not those of its target. Raise OSError when it cannot
        be read: ENODATA when the file has no such attribute, ENOTSUP when
        its kind of file or its filesystem cannot have one. An attribute of
        the "user" class also needs the right to read the file, which a deny
        set does not model.
        """
        self._check_use(hostpath, "stat")
        getxattr = self._getxattr or os.getxattr
        return getxattr(self._follow(hostpath, last=False), name, follow_symlinks=False)

    def readlink(self, hostpath):
        """
        os.readlink() of ``hostpath``: the text of the symlink itself,
        which may point anywhere. Raise OSError when it is not a readable
        symlink.
        """
        self._check_use(hostpath, "readlink")
        return os.readlink(self._follow(hostpath, last=False))

    def listdir_strict(self, hostpath):
        """
        Return the sorted entries of a directory. Raise OSError when it
        cannot be listed, unlike listdir().
        """
        self._check_use(hostpath, "list")
        return sorted(os.listdir(self._follow(hostpath)))

    def resolve(self, hostpath):
        """
        Return the absolute host path that ``hostpath`` leads to with every
        symlink resolved, "/" for the root itself. Raise OSError when a
        name on the way is missing or not a directory, or after 40
        symlinks, and ValueError when the path leaves the root. Unlike the
        other methods, this walks the real root "/" too.
        """
        return self.walk(hostpath)[0]

    def walk(self, hostpath):
        """
        (what resolve() returns, the host paths of the directories in which
        its walk looked a name up). Links lead through these directories,
        so whoever can write to one of them decides where ``hostpath``
        leads. Raise like resolve().
        """
        local = self.path(hostpath)
        if not self._is_host_root:
            self._check_root(hostpath)
        names = _names(local[len(self.root) :])
        passed = []
        target = self._resolve(self._realroot, names, hostpath, passed)
        return self._hostpath_of(target), [self._hostpath_of(path) for path in passed]


#####################
# Local-host policy #
#####################


def connection_backend(conn):
    """
    Return the VirtinstConnection behind ``conn``: virt-manager's
    vmmConnection wraps one (get_backend()). Anything else is returned as
    it is.
    """
    # A VirtinstConnection passes unknown attributes on to libvirt, which
    # has no get_backend, so hasattr() is False for it
    return conn.get_backend() if hasattr(conn, "get_backend") else conn


def is_test_connection(conn):
    """
    True when ``conn`` (a VirtinstConnection or a vmmConnection) uses
    libvirt's test driver: is_really_test() covers magic test URIs that
    advertise another driver, is_test() covers libvirt's default URI when
    it resolves to the test driver.
    """
    backend = connection_backend(conn)
    return bool(backend.is_test() or backend.is_really_test())


def local_hostfs(conn, hostfs=None):
    """
    blueVM's local-host policy. Return the HostFS to read host files from,
    or None when no host files may be read.

    A ``hostfs`` passed by the caller always wins. Otherwise only a local
    connection to a real libvirt driver reads the machine blueVM runs on,
    through HostFS() with the real root. Remote connections and libvirt
    test-driver connections give None. ``conn`` is a VirtinstConnection or
    virt-manager's vmmConnection.
    """
    if hostfs is not None:
        return hostfs
    backend = connection_backend(conn)
    if backend.is_remote() or is_test_connection(backend):
        return None
    return HostFS()
