# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The host environment of bluevm-host and the one place that runs commands.

HostEnv holds every input that bluevm-host takes from the host: the root
directory, the HostFS, the clocks, the streams, the Runner and the other
seams. Production code uses the defaults; tests build a HostEnv only
through tests/bluevm_fakes.make_env(), because HostEnv() refuses to fall
back to a default that reaches the real host while the tripwire is armed.

Runner.run() is a template method: the tripwire, the tool allowlist and
the step rule apply to every command, and subclasses override only
_execute(). RealRunner starts real processes; the tests' FakeRunner runs
simulators over a fake root.

docs/rancangan/FASE4-BLUEVM-HOST.md, sections 2.1 and 5.1, has the design.
"""

import collections
import contextlib
import datetime
import errno
import functools
import importlib
import logging
import os
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time

from ..logger import log
from . import hostfs
from .hostfs import HostFS

# Raised by every production default that would reach the real host while
# the tripwire is armed; a RuntimeError (defined in hostfs, the lowest layer)
HostAccessForbidden = hostfs.HostAccessForbidden
tripwire_armed = hostfs.tripwire_armed

LIBVIRT_DEADLINE_SECONDS = 60
SYSTEM_URI = "qemu:///system"

TOOL_DIRS = ("/usr/bin", "/usr/sbin")
TOOLS = frozenset(
    [
        "grubby",
        "dracut",
        "lsinitrd",
        "modprobe",
        "systemctl",
        "restorecon",
        "rpm",
        "virtqemud",
        "libvirtd",
        "systemd-tmpfiles",
    ]
)
HOOK_PATH = "/etc/libvirt/hooks/qemu.d/bluevm"
# The only file that systemd-tmpfiles gets. With another one, or with other
# options, it could make, relabel or delete any path.
TMPFILES_CONF = "/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf"
# Seconds per command kind (the basename of argv[0], "hook" for the hook)
TIMEOUTS = {"dracut": 900, "lsinitrd": 120, "systemctl": 150, "grubby": 60, "hook": 30}
DEFAULT_TIMEOUT = 60
# Seconds between SIGTERM and SIGKILL for a command that timed out
KILL_GRACE_SECONDS = 10
# Bytes of stdout and of stderr that a CommandResult keeps
OUTPUT_CAP = 4 << 20
FIXED_ENV = {"PATH": "/usr/sbin:/usr/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
# The store directories that "restorecon <dir>" may label outside a step
STORE_LABEL_DIRS = ("/var/lib/bluevm", "/var/lib/bluevm/transactions", "/run/bluevm")

# The host paths that only root may read on Fedora, with the permission
# that takes them away from other users (section 3.9). Tests give this set
# to the denying HostFS of an unprivileged HostEnv.
ROOT_ONLY_PATHS = (
    ("/boot/loader/entries", hostfs.DENY_DIR),
    ("/boot/efi", hostfs.DENY_DIR),
    ("/boot/initramfs-*.img", hostfs.DENY_FILE),
    ("/etc/libvirt", hostfs.DENY_DIR),
    ("/var/lib/bluevm/transactions", hostfs.DENY_DIR),
    ("/run/bluevm/hugepages", hostfs.DENY_DIR),
    ("/run/bluevm/*.lock", hostfs.DENY_FILE),
    ("/proc/*/fd", hostfs.DENY_DIR),
    ("/proc/*/exe", hostfs.DENY_LINK),
    ("/proc/1/environ", hostfs.DENY_FILE),
)

# The HostEnv fields whose production default reaches the real host. While
# the tripwire is armed, HostEnv() refuses to leave any of them out.
HOST_TOUCHING_FIELDS = (
    "root",
    "hostfs",
    "runner",
    "nss",
    "selinux_access",
    "selinux_create",
    "rpm_lock",
    "inhibit",
    "signal_guard",
    "process_setup",
    "connect",
    "disk_free",
    "filesystems",
    "log_path",
    "environ",
    "code_dir",
    "packaged_hook_path",
)

# Every HostEnv field, in the order of section 2.1
FIELDS = (
    "root",
    "hostfs",
    "euid",
    "trusted_uid",
    "trusted_gid",
    "environ",
    "clock",
    "boottime",
    "monotonic",
    "sleep",
    "rand_hex",
    "stdin",
    "stdout",
    "stderr",
    "isatty",
    "disk_free",
    "filesystems",
    "runner",
    "writer",
    "labeler",
    "pool_io",
    "ledger",
    "nss",
    "selinux_access",
    "selinux_create",
    "call_with_deadline",
    "rpm_lock",
    "inhibit",
    "signal_guard",
    "process_setup",
    "connect",
    "code_dir",
    "packaged_hook_path",
    "log_path",
    "faults",
)

LOG_PATH = "/var/log/bluevm-host.log"
LOG_ROTATE_BYTES = 4 << 20
LOG_FORMAT = "[%(asctime)s %(process)d] %(levelname)s (%(module)s:%(lineno)d) %(message)s"
LOG_DATE_FORMAT = "%a, %d %b %Y %H:%M:%S"

# The D-Bus timeout of the logind inhibitor call
INHIBIT_TIMEOUT_MS = 10000

# Where the rpm transaction lock may live
_RPM_LOCK_DIRS = ("/var/lib/rpm", "/usr/lib/sysimage/rpm")

# SIGINT, SIGTERM, SIGHUP and SIGQUIT cancel at the next safe point; job
# control signals are ignored while a SignalGuard is active
CANCEL_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
IGNORED_SIGNALS = (signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU)


##############
# Exceptions #
##############


class CommandResult:
    """What a command did: its argv, exit status, output and run time"""

    __slots__ = ("argv", "returncode", "stdout", "stderr", "duration")

    def __init__(self, argv, returncode, stdout, stderr, duration):
        self.argv = list(argv)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.duration = duration

    def __repr__(self):
        return "<CommandResult %s: %s>" % (printable(" ".join(self.argv)), self.returncode)


class CommandError(Exception):
    """A command exited with a status other than 0; ``result`` says how"""

    def __init__(self, result):
        super().__init__(
            _("%(command)s exited with status %(status)s: %(stderr)s")
            % {
                "command": printable(" ".join(result.argv)),
                "status": result.returncode,
                "stderr": one_line(result.stderr or ""),
            }
        )
        self.result = result


class CommandTimeout(CommandError):
    """A command ran out of time; its process group was killed"""

    def __str__(self):
        # The exit status is that of the signal, which explains nothing
        text = _("%(command)s did not finish in time") % {
            "command": printable(" ".join(self.result.argv))
        }
        stderr = one_line(self.result.stderr or "")
        return "%s: %s" % (text, stderr) if stderr else text


class ToolMissing(Exception):
    """A command line that is not allowed, or a tool that is missing or not trusted"""


class HostChangeOutsideStep(Exception):
    """A change to the host while no step of a transaction is active"""


class Cancelled(Exception):
    """A signal asked to stop; raised only at safe points (check_cancel())"""

    def __init__(self, signum):
        super().__init__(signal_name(signum))
        self.signum = signum


class LibvirtTimeout(Exception):
    """A libvirt call did not return before its deadline"""


class PackageManagerBusy(Exception):
    """
    A package manager holds the rpm transaction lock, or a program that
    works on boot files was started during a change
    """


def signal_name(signum):
    """ "SIGTERM" for 15; the number as text for one that is not a signal"""
    try:
        return signal.Signals(signum).name
    except ValueError:
        return str(signum)


###########
# Helpers #
###########


def printable(text):
    """
    ``text`` with every character that is not printable, control
    characters, bidirectional overrides and line breaks included, replaced
    by an escape such as \\x1b, so names, paths and tool output cannot
    change the terminal or what a line seems to say.
    """
    out = []
    for char in str(text):
        if char.isprintable():
            out.append(char)
        elif ord(char) < 0x100:
            out.append("\\x%02x" % ord(char))
        elif ord(char) < 0x10000:
            out.append("\\u%04x" % ord(char))
        else:
            out.append("\\U%08x" % ord(char))
    return "".join(out)


def one_line(text):
    """The lines that a tool printed, joined to one for a message, each as printable() text"""
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    return printable("; ".join([line.removesuffix(".") for line in lines[:-1]] + lines[-1:]))


def _kind(argv):
    """The TIMEOUTS key of a command line"""
    name = os.path.basename(argv[0])
    return "hook" if name == os.path.basename(HOOK_PATH) else name


def _trusted_stat(env, st, kinds):
    """True for a file of one of ``kinds`` owned by env.trusted_uid without group or other write"""
    if not any(check(st.st_mode) for check in kinds):
        return False
    return st.st_uid == env.trusted_uid and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def code_trusted(env, hostpath):
    """
    True when the host path ``hostpath`` and every directory above it up to
    "/" is a real directory or file, not a symlink, owned by
    env.trusted_uid, with neither the group nor the other write bit. The
    walk uses env.hostfs.lstat(), so in tests it stops at the fake root.
    """
    path = os.path.normpath("/" + hostpath.lstrip("/"))
    while True:
        try:
            st = env.hostfs.lstat(path)
        except (OSError, ValueError):
            return False
        if not _trusted_stat(env, st, (stat.S_ISDIR, stat.S_ISREG)):
            return False
        if path == "/":
            return True
        path = os.path.dirname(path)


def _trusted_target(env, hostpath):
    """
    Where ``hostpath`` leads with every symlink resolved. OSError or
    ValueError when it leads nowhere, PermissionError when somebody else
    can change where: every directory that the links pass through counts.
    """
    target, passed = env.hostfs.walk(hostpath)
    for directory in sorted(set(passed)):
        if not code_trusted(env, directory):
            raise PermissionError(errno.EPERM, "Not trusted", directory)
    return target


def resolve_tool(env, name):
    """
    The host path of the trusted tool ``name``, or ToolMissing. ``name``
    must be in TOOLS. The answer is a directory of TOOL_DIRS, its symlinks
    resolved inside env.root (Fedora's /usr/sbin -> bin), plus the tool's
    own name. A tool that is a link itself must run under that name:
    restorecon and modprobe lead to setfiles and kmod, which decide by
    argv[0] what they do. The target must be a regular executable file
    owned by env.trusted_uid, not group- or world-writable, and every
    directory on the way to it must have the same property.
    """
    if name not in TOOLS:
        raise ToolMissing(_("%(tool)s is not a tool that bluevm-host runs.") % {"tool": name})
    for directory in TOOL_DIRS:
        try:
            path = os.path.join(_trusted_target(env, directory), name)
            st = env.hostfs.lstat(_trusted_target(env, path))
        except (OSError, ValueError):
            continue
        executable = st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        if executable and _trusted_stat(env, st, (stat.S_ISREG,)):
            return path
    raise ToolMissing(
        _(
            "%(tool)s is missing, or it is not a file in /usr/bin or /usr/sbin that only "
            "root can change."
        )
        % {"tool": name}
    )


def resolve_hook(env):
    """
    HOOK_PATH when it is a regular file owned by env.trusted_uid with mode
    exactly 0755 in trusted directories, else None. Used only for the
    install-hooks self-test.
    """
    try:
        st = env.hostfs.lstat(HOOK_PATH)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != env.trusted_uid:
        return None
    if stat.S_IMODE(st.st_mode) != 0o755:
        return None
    if not code_trusted(env, os.path.dirname(HOOK_PATH)):
        return None
    return HOOK_PATH


def _lazy_module(name):
    """The blueVM module ``name``, imported when a lazy HostEnv field is first used"""
    return importlib.import_module("." + name, __package__)


##########
# Runner #
##########


class Runner:
    """
    Runs the commands of bluevm-host. run() applies every rule; subclasses
    override only _execute() (RealRunner also touches_real_host()).
    """

    def __init__(self, env):
        self.env = env

    def touches_real_host(self):
        return HostFS.leads_to_host_root(self.env.root)

    def run(self, argv, mutating=False, input_bytes=None, timeout=None, check=True):
        """
        Run ``argv`` and return its CommandResult. ``mutating`` marks a
        command that changes the host. With ``check``, an exit status other
        than 0 raises CommandError.
        """
        argv = list(argv)
        # First, before any host access
        if tripwire_armed() and self.touches_real_host():
            raise HostAccessForbidden("Runner: a command would run on the real host")
        self.authorize(argv, mutating)
        if mutating:
            self.env.before_mutating_call(argv)
            self.env.fault_point("runner:before", " ".join(argv))
        result = self._execute(
            argv, input_bytes, timeout or TIMEOUTS.get(_kind(argv), DEFAULT_TIMEOUT)
        )
        if mutating:
            self.env.fault_point("runner:after", " ".join(argv))
        self.env.log_command(result)
        if check and result.returncode != 0:
            raise CommandError(result)
        return result

    def authorize(self, argv, mutating=False):
        """
        Raise what run() raises for an ``argv`` that may not run, without
        running it: for a change that needs the command afterwards
        """
        if not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv):
            raise ToolMissing(_("Refusing to run an invalid command line: %r") % (argv,))
        name = os.path.basename(argv[0])
        if name in TOOLS and argv[0] == resolve_tool(self.env, name):
            exact = mutating and argv[1:] == ["--create", TMPFILES_CONF]
            if name == "systemd-tmpfiles" and not exact:
                raise ToolMissing(
                    _("Refusing to run %(command)s: its arguments are not allowed.")
                    % {"command": printable(" ".join(argv))}
                )
        elif not mutating and argv[1:] == ["--self-test"] and argv[0] == resolve_hook(self.env):
            pass
        else:
            raise ToolMissing(
                _("Refusing to run %(command)s: it is not an allowed tool.")
                % {"command": printable(argv[0])}
            )
        if mutating and self.env.active_step is None and not self._store_label(argv):
            raise HostChangeOutsideStep(
                "%s would change the host outside a transaction step" % printable(" ".join(argv))
            )

    @staticmethod
    def _store_label(argv):
        """True for "restorecon <dir>" of a store directory: bookkeeping"""
        return (
            len(argv) == 2
            and os.path.basename(argv[0]) == "restorecon"
            and argv[1] in STORE_LABEL_DIRS
        )

    def _execute(self, argv, input_bytes, timeout):
        raise NotImplementedError


class RealRunner(Runner):
    """
    Runs real processes. ``popen`` None means the production spawn,
    subprocess.Popen looked up at call time; tests pass a recording one.
    """

    def __init__(self, env, popen=None):
        # Nothing runs before this check: no tool lookup, no stat
        if tripwire_armed() and (popen is None or HostFS.leads_to_host_root(env.root)):
            raise HostAccessForbidden("RealRunner: commands would run on the real host")
        super().__init__(env)
        self._popen = popen

    def touches_real_host(self):
        return self._popen is None or super().touches_real_host()

    def _execute(self, argv, input_bytes, timeout):
        popen = self._popen or subprocess.Popen
        start = self.env.monotonic()
        proc = popen(
            argv,
            shell=False,
            close_fds=True,
            pass_fds=tuple(self.env.inherit_fds),
            cwd="/",
            stdin=subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(FIXED_ENV),
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(input_bytes, timeout=timeout)
        except subprocess.TimeoutExpired:
            out, err = self._kill(proc)
            result = CommandResult(
                argv, proc.returncode, _decode(out), _decode(err), self.env.monotonic() - start
            )
            raise CommandTimeout(result) from None
        return CommandResult(
            argv, proc.returncode, _decode(out), _decode(err), self.env.monotonic() - start
        )

    @staticmethod
    def _kill(proc):
        """SIGTERM to the process group, 10 s, SIGKILL, reap; return the output"""
        for signum, grace in ((signal.SIGTERM, KILL_GRACE_SECONDS), (signal.SIGKILL, None)):
            try:
                os.killpg(proc.pid, signum)
            except ProcessLookupError:
                pass
            if grace is not None:
                try:
                    proc.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    pass
        try:
            return proc.communicate(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return b"", b""


def _decode(data):
    """Command output as text: at most OUTPUT_CAP bytes, invalid UTF-8 replaced"""
    return (data or b"")[:OUTPUT_CAP].decode("utf-8", errors="replace")


###########
# Signals #
###########


class SignalGuard:
    """
    While active, SIGINT, SIGTERM, SIGHUP and SIGQUIT set env.cancel and
    job control signals are ignored; the previous handlers come back on
    exit. The production env.signal_guard().
    """

    def __init__(self, env):
        self.env = env
        self._saved = []

    def _handler(self, signum, _frame):
        self.env.cancel = signum
        log.warning("Received %s; stopping at the next safe point", signal_name(signum))
        if self.env.cancel_note is not None:
            self.env.progress(self.env.cancel_note, once=True)

    def __enter__(self):
        for signum in CANCEL_SIGNALS + IGNORED_SIGNALS:
            self._saved.append((signum, signal.getsignal(signum)))
        for signum in CANCEL_SIGNALS:
            signal.signal(signum, self._handler)
        for signum in IGNORED_SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
        return self

    def __exit__(self, *exc_info):
        while self._saved:
            signum, handler = self._saved.pop()
            signal.signal(signum, handler)
        return False


def process_setup(env):
    """The production env.process_setup(): a privileged run works from "/" """
    if env.privileged:
        os.chdir("/")


#######################
# Production defaults #
#######################


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


# What env.disk_free() says about a file system, in bytes: what is free for
# everybody, its size, and what only root can use besides, as ext4 has it
DiskFree = collections.namedtuple("DiskFree", ("free", "total", "reserved"), defaults=(0,))

# ext4 also holds back this number of blocks, or fewer, for itself: a write
# of root does not get them either
_EXT4_OWN_BLOCKS = 4096


def statvfs_free(root, hostpath):
    """The DiskFree of the filesystem of ``hostpath`` below ``root``"""
    if tripwire_armed():
        raise HostAccessForbidden("disk_free: statvfs of the real host")
    st = os.statvfs(os.path.join(root, hostpath.lstrip("/")))
    reserved = st.f_bfree - st.f_bavail - _EXT4_OWN_BLOCKS
    if not st.f_files:
        # btrfs, which counts no files, holds back room for its metadata
        reserved = 0
    return DiskFree(
        st.f_bavail * st.f_frsize,
        st.f_blocks * st.f_frsize,
        max(0, reserved) * st.f_frsize,
    )


# linux/fs.h
_FIFREEZE = 0xC0045877
_FITHAW = 0xC0045878


def _filesystems_tripwire():
    if tripwire_armed():
        raise HostAccessForbidden("SystemFilesystems: a file system of the real host")


def _libc(name, *args):
    """Call a function of the C library that Python does not have; an error is an OSError"""
    import ctypes

    if getattr(ctypes.CDLL(None, use_errno=True), name)(*args) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


class SystemFilesystems:
    """
    The calls for the whole file system of an open directory: the production
    env.filesystems. They are static methods, so each one checks the
    tripwire too.
    """

    def __init__(self):
        _filesystems_tripwire()

    @staticmethod
    def identify(directory):
        """(its device number, the magic number of its type as in statfs(2))"""
        _filesystems_tripwire()
        import ctypes

        # f_type is the first field of the struct, which is shorter than this
        buf = ctypes.create_string_buffer(256)
        _libc("fstatfs", directory, buf)
        return os.fstat(directory).st_dev, ctypes.c_long.from_buffer(buf).value

    @staticmethod
    def freeze(directory):
        """Write everything to its final place and hold every change until thaw()"""
        _filesystems_tripwire()
        import fcntl

        fcntl.ioctl(directory, _FIFREEZE, 0)

    @staticmethod
    def thaw(directory):
        """End freeze()"""
        _filesystems_tripwire()
        import fcntl

        fcntl.ioctl(directory, _FITHAW, 0)

    @staticmethod
    def sync(directory):
        """Write everything to the disk, where a journal may hold a part of it"""
        _filesystems_tripwire()
        _libc("syncfs", directory)


def connect_system():
    """The production env.connect(): a libvirt connection to qemu:///system"""
    if tripwire_armed():
        raise HostAccessForbidden("connect: a libvirt connection to the real host")
    from .. import cli

    return cli.getConnection(SYSTEM_URI)


def call_with_deadline(fn, seconds=LIBVIRT_DEADLINE_SECONDS):
    """
    Return fn() or raise its exception, but stop waiting after ``seconds``
    and raise LibvirtTimeout. fn runs in a daemon thread, so a call that
    never returns cannot keep the process alive.
    """
    box = {}
    done = threading.Event()

    def worker():
        try:
            box["value"] = fn()
        except BaseException as e:
            box["error"] = e
        finally:
            done.set()

    threading.Thread(target=worker, name="bluevm-host-libvirt", daemon=True).start()
    if not done.wait(seconds):
        raise LibvirtTimeout(
            _("libvirt did not answer within %(seconds)s s.") % {"seconds": seconds}
        )
    if "error" in box:
        raise box["error"]
    return box["value"]


def _nss_tripwire():
    if tripwire_armed():
        raise HostAccessForbidden("SystemNSS: the user database of the real host")


class SystemNSS:
    """
    User and group lookups through pwd and grp: the production env.nss.
    The lookups are static methods, so each one checks the tripwire too.
    """

    def __init__(self):
        _nss_tripwire()

    @staticmethod
    def user_by_uid(uid):
        """(name, primary gid) of the user ``uid``, or None"""
        _nss_tripwire()
        import pwd

        try:
            entry = pwd.getpwuid(uid)
        except KeyError:
            return None
        return entry.pw_name, entry.pw_gid

    @staticmethod
    def user_by_name(name):
        """(uid, primary gid) of the user ``name``, or None"""
        _nss_tripwire()
        import pwd

        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            return None
        return entry.pw_uid, entry.pw_gid

    @staticmethod
    def group(name):
        """(gid, sorted member names) of the group ``name``, or None"""
        _nss_tripwire()
        import grp

        try:
            entry = grp.getgrnam(name)
        except KeyError:
            return None
        return entry.gr_gid, sorted(entry.gr_mem)


class AccessDecision:
    """An SELinux access decision for the permissions that were asked"""

    __slots__ = ("allowed", "denied", "permissive")

    def __init__(self, denied, permissive):
        self.denied = tuple(denied)
        self.allowed = not self.denied
        self.permissive = permissive

    def __repr__(self):
        return "<AccessDecision denied=%s permissive=%s>" % (self.denied, self.permissive)


def _selinuxfs_transact(path, request):
    """Write ``request`` to the selinuxfs transaction file ``path``, return the answer"""
    fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    try:
        os.write(fd, request)
        return os.read(fd, 4096)
    finally:
        os.close(fd)


class SelinuxfsAccess:
    """
    SELinux policy queries through selinuxfs, without the libselinux
    binding (section 4.1): access() is the production env.selinux_access,
    create() the production env.selinux_create. Every error gives None.
    Tests inject ``hostfs`` and ``transact``.
    """

    SELINUXFS = "/sys/fs/selinux"

    def __init__(self, hostfs_view=None, transact=None):
        if tripwire_armed() and (
            hostfs_view is None or transact is None or HostFS.leads_to_host_root(hostfs_view.root)
        ):
            raise HostAccessForbidden("SelinuxfsAccess: selinuxfs of the real host")
        self._hostfs = hostfs_view if hostfs_view is not None else HostFS()
        self._transact = transact or (
            lambda hostpath, request: _selinuxfs_transact(hostpath, request)
        )

    def _number(self, hostpath):
        return int(self._hostfs.read_bytes(hostpath).decode("ascii").strip())

    def _ask(self, name, scon, tcon, tclass):
        index = self._number("%s/class/%s/index" % (self.SELINUXFS, tclass))
        request = ("%s %s %d" % (scon, tcon, index)).encode("ascii")
        return self._transact("%s/%s" % (self.SELINUXFS, name), request)

    def access(self, scon, tcon, tclass, perms):
        """AccessDecision for ``perms`` of ``tclass``, or None"""
        try:
            fields = self._ask("access", scon, tcon, tclass).decode("ascii").split()
            allowed = int(fields[0], 16)
            flags = int(fields[5], 16)
            denied = []
            for perm in perms:
                bit = self._number("%s/class/%s/perms/%s" % (self.SELINUXFS, tclass, perm))
                if not allowed & (1 << (bit - 1)):
                    denied.append(perm)
            return AccessDecision(denied, permissive=bool(flags & 1))
        except (OSError, ValueError, IndexError, UnicodeError) as e:
            log.debug("SELinux access query failed: %s", e)
            return None

    def create(self, scon, tcon, tclass):
        """The context of a new ``tclass`` object, or None"""
        try:
            answer = self._ask("create", scon, tcon, tclass)
            return answer.split(b"\0", 1)[0].decode("ascii").strip() or None
        except (OSError, ValueError, UnicodeError) as e:
            log.debug("SELinux create query failed: %s", e)
            return None


class RpmLock:
    """
    The rpm transaction lock: the production env.rpm_lock(). Entering takes
    fcntl.lockf(LOCK_EX | LOCK_NB) on the path that "rpm --eval
    %{_rpmlock_path}" prints, or raises PackageManagerBusy. A path that is not a
    root-owned regular file below /var/lib/rpm or /usr/lib/sysimage/rpm
    gives no lock and a logged warning.
    """

    def __init__(self, env):
        if tripwire_armed():
            raise HostAccessForbidden("RpmLock: the rpm lock of the real host")
        self.env = env
        self._fd = None

    def _lock_path(self):
        result = self.env.runner.run(
            [resolve_tool(self.env, "rpm"), "--eval", "%{_rpmlock_path}"], check=False
        )
        path = result.stdout.strip()
        if result.returncode != 0 or os.path.normpath(path) != path:
            return None
        if not any(path.startswith(top + "/") for top in _RPM_LOCK_DIRS):
            return None
        return path

    def __enter__(self):
        import fcntl

        path = self._lock_path()
        if path is None:
            log.warning("No usable rpm lock path; continuing without the rpm lock")
            return self
        local = os.path.join(self.env.root, path.lstrip("/"))
        try:
            fd = os.open(local, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as e:
            log.warning("Could not open the rpm lock %s: %s", path, e)
            return self
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != self.env.trusted_uid:
            os.close(fd)
            log.warning("The rpm lock %s is not a root-owned file; continuing without it", path)
            return self
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.EACCES, errno.EAGAIN):
                raise PackageManagerBusy(path) from None
            raise
        self._fd = fd
        return self

    def __exit__(self, *exc_info):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        return False


class LogindInhibitor:
    """
    A logind block inhibitor, best effort: the production env.inhibit().
    Gio is imported only when it is entered; a failure or a timeout of the
    D-Bus call is logged and the run goes on without it.
    """

    def __init__(self, what, why):
        if tripwire_armed():
            raise HostAccessForbidden("LogindInhibitor: logind of the real host")
        self.what = what
        self.why = why
        self._fd = None

    def __enter__(self):
        try:
            from gi.repository import Gio, GLib

            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            reply, fds = bus.call_with_unix_fd_list_sync(
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "Inhibit",
                GLib.Variant("(ssss)", (self.what, "bluevm-host", self.why, "block")),
                GLib.VariantType("(h)"),
                0,
                INHIBIT_TIMEOUT_MS,
                None,
                None,
            )
            self._fd = fds.get(reply.unpack()[0])
            os.set_inheritable(self._fd, False)
        except Exception as e:
            log.warning("Could not take the logind inhibitor: %s", e)
        return self

    def __exit__(self, *exc_info):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        return False


###########
# Logging #
###########


def open_log(path, trusted_uid=0):
    """
    The privileged log file at ``path``, opened for appending without
    following a symlink, mode 0600, owner checked with fstat(). A file
    larger than 4 MiB is first renamed to <path>.1.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None and stat.S_ISREG(st.st_mode) and st.st_size > LOG_ROTATE_BYTES:
        os.replace(path, path + ".1")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != trusted_uid:
            raise OSError(errno.EPERM, "Refusing to log to %s: not a file owned by root" % path)
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "a", encoding="utf-8")


class _LogFileHandler(logging.StreamHandler):
    """The handler of the privileged log file: closing it closes the file"""

    def close(self):
        try:
            self.flush()
            self.stream.close()
        finally:
            super().close()


def setup_logging(env, debug=False, quiet=False):
    """
    Logging for one run: the privileged log file at env.log_path, else
    virt-install's per-user setup. --debug adds a stderr handler; ``quiet``
    (--json) keeps warnings off stderr.
    """
    if env.log_path is None and not env.privileged:
        from .. import cli

        cli.earlyLogging()
        cli.setupLogging("bluevm-host", debug, quiet)
        return
    from ..logger import reset_logging

    reset_logging()
    log.setLevel(logging.DEBUG)
    formatter = logging.Formatter(LOG_FORMAT, LOG_DATE_FORMAT)
    if env.log_path is not None:
        handler = _LogFileHandler(open_log(env.log_path, env.trusted_uid))
        handler.setFormatter(formatter)
        log.addHandler(handler)
    stream = logging.StreamHandler(env.stderr)
    stream.setLevel(logging.DEBUG if debug else (logging.ERROR if quiet else logging.WARNING))
    stream.setFormatter(formatter if debug else logging.Formatter("%(levelname)-8s %(message)s"))
    log.addHandler(stream)


###########
# HostEnv #
###########


class HostEnv:
    """
    Every input that bluevm-host takes from the host (section 2.1). Fields
    are given by keyword; one left out gets its production default. While
    the tripwire is armed, every field of HOST_TOUCHING_FIELDS must be
    given, and the root must be absolute and must not lead to the real "/".
    """

    def __init__(self, **fields):
        unknown = sorted(set(fields) - set(FIELDS))
        if unknown:
            raise TypeError("Unknown HostEnv fields: %s" % ", ".join(unknown))
        if tripwire_armed():
            missing = [name for name in HOST_TOUCHING_FIELDS if name not in fields]
            if missing:
                raise HostAccessForbidden(
                    "HostEnv: %s would use the real host" % ", ".join(missing)
                )
            if HostFS.leads_to_host_root(fields["root"]):
                raise HostAccessForbidden("HostEnv: the root %r is the real host" % fields["root"])
            # "" and relative roots follow the cwd in every os.path.join()
            if not os.path.isabs(os.fspath(fields["root"])):
                raise HostAccessForbidden(
                    "HostEnv: the root %r is not absolute, so it follows the cwd" % fields["root"]
                )

        def field(name, default):
            return fields[name] if name in fields else default()

        self.root = os.fspath(field("root", lambda: "/"))
        self.euid = field("euid", os.geteuid)
        self.trusted_uid = field("trusted_uid", lambda: 0)
        self.trusted_gid = field("trusted_gid", lambda: 0)
        self.environ = field("environ", lambda: os.environ)
        self.hostfs = field("hostfs", lambda: HostFS(self.root))
        self.clock = field("clock", lambda: _utc_now)
        self.boottime = field("boottime", lambda: _boottime)
        self.monotonic = field("monotonic", lambda: time.monotonic)
        self.sleep = field("sleep", lambda: time.sleep)
        self.rand_hex = field("rand_hex", lambda: secrets.token_hex)
        self.stdin = field("stdin", lambda: sys.stdin)
        self.stdout = field("stdout", lambda: sys.stdout)
        self.stderr = field("stderr", lambda: sys.stderr)
        self.isatty = field("isatty", lambda: self._stdin_isatty)
        self.disk_free = field("disk_free", lambda: functools.partial(statvfs_free, self.root))
        self.filesystems = field("filesystems", SystemFilesystems)
        self.nss = field("nss", SystemNSS)
        self.call_with_deadline = field("call_with_deadline", lambda: call_with_deadline)
        self.rpm_lock = field("rpm_lock", lambda: functools.partial(RpmLock, self))
        self.inhibit = field("inhibit", lambda: LogindInhibitor)
        self.signal_guard = field("signal_guard", lambda: functools.partial(SignalGuard, self))
        self.process_setup = field("process_setup", lambda: functools.partial(process_setup, self))
        self.connect = field("connect", lambda: connect_system)
        self.code_dir = field("code_dir", _code_dir)
        self.packaged_hook_path = field(
            "packaged_hook_path", lambda: self.code_dir + "/virtinst/bluevm/qemuhook.py"
        )
        self.log_path = field("log_path", lambda: LOG_PATH if self.euid == 0 else None)
        self.faults = fields.get("faults")
        if "selinux_access" in fields and "selinux_create" in fields:
            self.selinux_access = fields["selinux_access"]
            self.selinux_create = fields["selinux_create"]
        else:
            query = SelinuxfsAccess()
            self.selinux_access = fields.get("selinux_access", query.access)
            self.selinux_create = fields.get("selinux_create", query.create)
        # Created on first use: their modules come with later slices
        self._writer = fields.get("writer")
        self._labeler = fields.get("labeler")
        self._pool_io = fields.get("pool_io")
        self._ledger = fields.get("ledger")
        # Internal state (section 2.1)
        self.active_step = None
        self.phase = None
        self.cancel = None
        self.inherit_fds = ()
        # The HostWriteError about a file system that HostWriter froze and
        # could not thaw: a program that writes there would wait for ever
        self.frozen = None
        # Set by the engine for operations that change kernel arguments or
        # the initramfs: returns the other programs that work on boot files
        self.package_scan = _nothing_busy
        # Set by hostcli.main(): Output.progress()
        self.progress = _no_progress
        # What the user reads after a signal while a command works that runs
        # to its end all the same
        self.cancel_note = None
        self.runner = field("runner", lambda: RealRunner(self))

    def _stdin_isatty(self):
        try:
            return bool(self.stdin is not None and self.stdin.isatty())
        except (AttributeError, ValueError, OSError):
            return False

    @property
    def privileged(self):
        return self.euid == 0

    def requested_by_uid(self):
        """
        The uid that asked for this run: PKEXEC_UID or SUDO_UID when it is
        plain digits, else euid. Recorded, never trusted.
        """
        for name in ("PKEXEC_UID", "SUDO_UID"):
            value = self.environ.get(name) or ""
            if value.isascii() and value.isdigit() and len(value) <= 10:
                return int(value)
        return self.euid

    def check_cancel(self):
        """Raise Cancelled when a signal asked to stop: only at safe points"""
        if self.cancel:
            raise Cancelled(self.cancel)

    def before_mutating_call(self, argv):
        """
        Before every grubby and dracut call of a run whose engine set
        package_scan: another program that works on boot files and that was
        started since the first scan fails the step in the apply phase and
        is logged otherwise. No command starts while a file system stays
        frozen.
        """
        if self.frozen is not None:
            raise self.frozen
        if os.path.basename(argv[0]) not in ("grubby", "dracut"):
            return
        busy = self.package_scan()
        if not busy:
            return
        if self.phase == "apply":
            raise PackageManagerBusy(", ".join(str(item) for item in busy))
        log.warning("Programs that work on boot files run during %s: %s", self.phase, busy)

    def fault_point(self, point, path):
        """Tests' FaultPlan hook; nothing in production"""
        if self.faults is not None:
            self.faults.hit(point, path, self)

    def log_command(self, result):
        """Log a finished command, best effort"""
        log.debug(
            "Ran %s: status %s in %.1f s",
            printable(" ".join(result.argv)),
            result.returncode,
            result.duration or 0.0,
        )

    def _seam(self, attr, create):
        if getattr(self, attr) is None:
            setattr(self, attr, create())
        return getattr(self, attr)

    @property
    def writer(self):
        return self._seam(
            "_writer", lambda: _lazy_module("hostwrite").HostWriter(self, faults=self.faults)
        )

    @writer.setter
    def writer(self, value):
        self._writer = value

    @property
    def labeler(self):
        return self._seam("_labeler", lambda: _lazy_module("hostwrite").SELinuxLabeler(self))

    @labeler.setter
    def labeler(self, value):
        self._labeler = value

    @property
    def pool_io(self):
        return self._seam("_pool_io", lambda: _lazy_module("qemuhook").PoolIO(self.root))

    @pool_io.setter
    def pool_io(self, value):
        self._pool_io = value

    @property
    def ledger(self):
        return self._seam("_ledger", lambda: _lazy_module("qemuhook").Ledger(self.root))

    @ledger.setter
    def ledger(self, value):
        self._ledger = value


def _nothing_busy():
    """The package_scan of a run that changes no boot files"""
    return []


def _no_progress(_text, once=False, first=False):  # pylint: disable=unused-argument
    """The progress of code that no command line runs, such as a check in the GUI"""


def _code_dir():
    """The directory that contains the imported virtinst package"""
    import virtinst

    return os.path.dirname(os.path.dirname(os.path.abspath(virtinst.__file__)))


@contextlib.contextmanager
def restored_logging():
    """
    Restore the virtinst logger, the root logger, sys.excepthook and the
    global state of virtinst.cli, which cli.setupLogging() replaces, on exit
    """
    root = logging.getLogger()
    saved = (log.handlers[:], log.level, root.handlers[:], root.level, sys.excepthook)
    # A module that is not imported yet has its initial state, None
    name = __package__.rsplit(".", 1)[0] + ".cli"
    cli = sys.modules.get(name)
    state = cli.get_global_state() if cli is not None else None
    try:
        yield
    finally:
        added = [handler for handler in log.handlers if handler not in saved[0]]
        log.handlers[:] = saved[0]
        log.setLevel(saved[1])
        root.handlers[:] = saved[2]
        root.setLevel(saved[3])
        sys.excepthook = saved[4]
        cli = sys.modules.get(name)
        if cli is not None:
            setattr(cli, "_globalstate", state)
        for handler in added:
            handler.close()
