# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The Looking Glass client, which shows the Windows desktop of a running VM
in a window of its own (the "VM screen"), without GTK.

blueVM does not install the client. detect_client() finds the one of this
computer and asks it for its version and its options. open_screen() checks
what a VM screen needs and starts the client, stop_session() ends it. The
client is an ordinary program of the user. It is never started as root or
through a shell, and all that its command line holds of the VM is the
checked address and port of the SPICE display.

What depends on the version of the client is in CLIENTS, and no other code
asks for the version. message() makes every text about a VM screen that the
user sees. What the client printed is quoted there, because the VM can
write into it.

detect_client(), probe_client(), open_screen() and stop_session() block, so
a UI calls them from a worker thread, as attributes of this module.

docs/rancangan/FASE5-LOOKING-GLASS.md, section 4, has the design.
"""

import contextlib
import dataclasses
import ipaddress
import os
import re
import resource
import select
import signal
import subprocess
import time
import typing

import libvirt

import virtinst

from ..buildconfig import BuildConfig
from ..logger import log
from . import lgshm
from . import provisioning
from .hostfs import HostAccessForbidden, local_hostfs, tripwire_armed
from .hostrun import printable
from .profile import is_bluevm_guest, marker_version, parse_guest

CLIENT_NAME = "looking-glass-client"
GUIDE_NAME = "PANDUAN-LOOKING-GLASS.md"

# All times are seconds. The client gets this long to answer --help
PROBE_TIMEOUT = 5
# The VM's display server may say nothing for this long at the start
START_LIMIT = 15
# The status "no-picture" names the next step after this time ...
NO_PICTURE_LIMIT = 10
# ... and "starting", "waiting" and "reconnecting" after this one
WAITING_LIMIT = 120
# A client of an unknown version that ran longer was closed by the user
QUICK_END = 5
# stop_session() waits this long after each of its two signals
STOP_TIMEOUT = 5

LOG_NAME = "looking-glass.log"
# The bytes that the client may write into its log ...
LOG_LIMIT = 64 << 20
# ... and those that blueVM reads from the start and from the end of it
LOG_PART = 64 << 10
# The lines of the log that an error shows
LOG_LINES = 40
# The characters of one quoted line
QUOTE_LIMIT = 200

# How the user can see Windows without the VM screen, see picture_way()
WAY_CONSOLE = "console"
WAY_RESTORE = "restore"
WAY_SET_UP = "set-up"
WAY_RESET = "reset"
WAY_NEWER = "newer"
WAYS = (WAY_CONSOLE, WAY_RESTORE, WAY_SET_UP, WAY_RESET, WAY_NEWER)

# Where the package virt-manager-common has the guide
_PACKAGE_DOCS = "/usr/share/doc/virt-manager-common"
# The settings file that a message names when the client named none
_USER_CONFIG = "~/.config/looking-glass/client.ini"
# ClientInfo.detail when the client stops at a settings file without a word.
# The user reads the sentence that message() has for it.
_UNREADABLE = "the client cannot read its settings"
# virt-manager sets these for itself, see virtManager/virtmanager.py
_OWN_VARIABLES = ("GSETTINGS_SCHEMA_DIR", "SSH_ASKPASS_REQUIRE")
# Bytes of the answer to --help that are read. That of B7 has 16 KiB.
_HELP_LIMIT = 1 << 20
_NEEDED_OPTIONS = {"-f", "-c", "-p"}


#########
# Types #
#########


@dataclasses.dataclass(frozen=True)
class ClientRules:
    """
    What blueVM knows about one version of the client. ``extra_args`` are
    options that this version needs at the end of the command.
    """

    extra_args: typing.Tuple[str, ...] = ()


# The text in the brackets of the client's first line -> its rules
CLIENTS = {"B7": ClientRules()}


@dataclasses.dataclass(frozen=True)
class ClientInfo:
    """
    The client of this computer, None for what is not known.

    rules: the entry of CLIENTS, None for a version that is not in it
    error: the code of the message() that says why it cannot be used, None
        for a client that can be started, whatever its version
    detail: what that message quotes: a line of the client, the text of a
        system error or a reason of blueVM
    config_path: the settings file or folder that the client complains about
    """

    path: typing.Optional[str] = None
    version: typing.Optional[str] = None
    rules: typing.Optional[ClientRules] = None
    error: typing.Optional[str] = None
    detail: typing.Optional[str] = None
    config_path: typing.Optional[str] = None


@dataclasses.dataclass(frozen=True)
class Endpoint:
    """Where the SPICE display of a VM listens: an IPv4 address in numbers and a port"""

    address: str
    port: int


@dataclasses.dataclass(eq=False)
class Session:
    """
    A VM screen that this blueVM has opened.

    process: the subprocess.Popen of the client
    client: its ClientInfo
    vm_name: the name of the VM, after which libvirt names the log of QEMU
    started: the time.monotonic() of the start
    way: the picture_way() of the VM. It cannot change while the client
        runs, because blueVM changes the display of a VM only while it is off.
    stop_requested: blueVM has asked the client to end
    silent: ... because the VM's display server said nothing at the start
    """

    process: subprocess.Popen
    client: ClientInfo
    vm_name: str
    log_path: str
    started: float
    way: typing.Optional[str]
    stop_requested: bool = False
    silent: bool = False


@dataclasses.dataclass(frozen=True)
class ScreenStatus:
    """
    What the log says about a VM screen: the ``code`` of its status, and
    whether Windows has described a picture so far
    """

    code: str
    picture_seen: bool = False


@dataclasses.dataclass(frozen=True)
class ScreenExit:
    """
    How a VM screen ended: the exit status of the client, how many seconds
    it ran, the first and the last LOG_PART bytes of its log as text, the
    STATE_* of the VM after that, None when libvirt did not say, and whether
    the VM crashed.
    """

    returncode: int
    seconds: float
    log_start: str
    log_end: str
    vm_state: typing.Optional[str] = None
    vm_crashed: bool = False


class ScreenError(provisioning.ActionError):
    """
    Why a VM screen did not open, or why it closed. ``title`` and ``text``
    (what happened and what to do next) are blueVM's own words. ``log_lines``
    are those of the client, which a dialog must keep apart from them, and
    ``log_path`` is the log that they come from. ``code`` is the one that
    message() got.
    """

    def __init__(self, code, title, text, log_lines=(), log_path=None):
        provisioning.ActionError.__init__(self, title, text)
        self.code = code
        self.title = title
        self.text = text
        self.log_lines = tuple(log_lines)
        self.log_path = log_path


############
# Messages #
############


def quote(line):
    """``line`` as a text may show it: hostrun.printable(), at most QUOTE_LIMIT characters"""
    text = printable(line)
    if len(text) > QUOTE_LIMIT:
        text = text[: QUOTE_LIMIT - 1] + "\u2026"
    return text


def guide_path():
    """The path of the guide on this computer, in the source tree when blueVM runs from one"""
    if BuildConfig.running_from_srcdir:
        srcdir = os.path.dirname(os.path.dirname(os.path.abspath(virtinst.__file__)))
        return os.path.join(srcdir, "docs", GUIDE_NAME)
    return os.path.join(_PACKAGE_DOCS, GUIDE_NAME)


def picture_way(guest, record_state):
    """
    How the user can see Windows without the VM screen, one of WAYS. ``guest``
    is parsed from the live XML while the VM runs, ``record_state`` comes
    from provisioning.read_record_state(), None when libvirt refused that.

    libvirt refuses it for a VM that was undefined while it runs. The Setup
    tab does not show such a VM, and once it is off it is gone. So it has no
    way, None, unless it has an emulated display.
    """
    if provisioning.has_emulated_display(guest):
        return WAY_CONSOLE
    if record_state is None:
        return None
    # The Setup tab brings the emulated display back. It offers that only for
    # a marker that it supports and with a good record, which a missing or
    # damaged one can become, but not one of a newer blueVM.
    if marker_version(guest) not in provisioning.SUPPORTED_MARKER_VERSIONS:
        return WAY_NEWER
    return {
        provisioning.RECORD_OK: WAY_RESTORE,
        provisioning.RECORD_NONE: WAY_SET_UP,
        provisioning.RECORD_TOO_NEW: WAY_NEWER,
    }.get(record_state, WAY_RESET)


def _way_text(way):
    """The sentence for the user about ``way``, one of WAYS"""
    return {
        WAY_CONSOLE: _("If you cannot see Windows, use the console window."),
        WAY_RESTORE: _(
            'If you cannot see Windows: press "Shut Down..." in the Setup tab, or "Force '
            'Off..." if the VM still runs after two minutes. Then press "Restore Setup '
            'Display..." and "Start VM...". The console window then shows Windows.'
        ),
        WAY_SET_UP: _(
            'If you cannot see Windows: press "Shut Down..." in the Setup tab, or "Force '
            'Off..." if the VM still runs after two minutes. Then press "Set Up This VM...", '
            '"Restore Setup Display..." and "Start VM...". The console window then shows '
            "Windows."
        ),
        WAY_RESET: _(
            'If you cannot see Windows: press "Shut Down..." in the Setup tab, or "Force '
            'Off..." if the VM still runs after two minutes. Then press "Reset Setup '
            'Record...", "Restore Setup Display..." and "Start VM...". The console window '
            "then shows Windows."
        ),
        WAY_NEWER: _(
            "If you cannot see Windows: switch your monitor to the input of the NVIDIA card, "
            "or use the newer blueVM that set this VM up."
        ),
    }[way]


# The messages whose next step can need a look at Windows end with _way_text()
_WITH_WAY = ("no-client", "client-broken", "client-unknown", "cannot-start")


def _message_texts():
    """code -> (title, text), with the names of the values that message() fills in"""
    return {
        "no-client": (
            _("The Looking Glass client is not installed"),
            _(
                "blueVM shows Windows with the program Looking Glass. Fedora has no package for "
                "it, and blueVM does not install it. The guide %(guide)s shows how to build "
                "version %(known)s on this computer."
            ),
        ),
        "client-broken": (
            _("The Looking Glass client does not work"),
            _(
                "%(path)s cannot be used: %(error)s. This can happen after an upgrade of "
                "Fedora. Build the client again as the guide %(guide)s shows."
            ),
        ),
        "client-unknown": (
            _("blueVM cannot use this Looking Glass client"),
            _(
                "%(path)s has version %(version)s and lacks an option that blueVM needs. Build "
                "version %(known)s as the guide %(guide)s shows."
            ),
        ),
        "bad-config": (
            _("A setting of Looking Glass is wrong"),
            _("%(detail)s. Correct or rename %(config)s, then try again."),
        ),
        "cannot-start": (
            _("The VM screen could not be opened"),
            _("%(error)s. Check the file, then try again."),
        ),
        "root": (
            _("Start blueVM as your normal user"),
            _(
                "Looking Glass does not run as root. Close blueVM and start it from the "
                "applications menu, without sudo."
            ),
        ),
        "remote": (
            _("The VM runs on another computer"),
            _("The VM screen opens only on the computer that runs the VM. Open blueVM there."),
        ),
        "vm-off": (
            _("The VM is not running"),
            _('Start it in the Setup tab, then press "Open VM Screen" again.'),
        ),
        "not-looking-glass": (
            _("This VM does not use Looking Glass"),
            _(
                "The VM screen works only for a VM that blueVM made with the display choice "
                "Looking Glass. A VM made for a monitor on the NVIDIA card shows Windows there."
            ),
        ),
        "spice-settings": (
            _("The display settings of this VM do not fit Looking Glass"),
            _(
                '%(reason)s. Press "Shut Down..." in the Setup tab. When the VM is off, open its '
                'details and set the SPICE display to the listen type "Address", the address '
                '"Localhost only" and the port "Auto". If it is set like this already, remove '
                "the display there and add a new SPICE display with these settings. Then start "
                "the VM again."
            ),
        ),
        "shm-missing": (
            _("The shared memory file is missing"),
            _(
                'Press "Shut Down..." in the Setup tab, run %(command)s in a terminal, then '
                "start the VM again."
            ),
        ),
        "shm-denied": (
            _("Your user may not open the picture of this VM"),
            _(
                "The shared memory file was not prepared before the VM started. Press "
                '"Shut Down..." in the Setup tab, run %(command)s in a terminal, then start the '
                "VM again."
            ),
        ),
        "shm-no-admin": (
            _("Your account is not an administrator account"),
            _(
                "Only administrators of this computer (the group wheel) may open the picture of "
                "the VM. Log in with such an account."
            ),
        ),
        "shm-empty": (
            _("The VM does not use the prepared file yet"),
            _(
                'The file was prepared while the VM was running. Press "Shut Down..." in the '
                "Setup tab, wait until the VM is off, then start it again."
            ),
        ),
    }


def _client_says(detail):
    """The sentence about ``detail``, the ClientInfo.detail of a wrong setting"""
    if detail == _UNREADABLE:
        return _("The client cannot read its settings")
    return _("The client says: %(line)s") % {"line": quote(detail)}


def message(code, client=None, way=None, automatic=False, **parts):
    """
    The ScreenError for ``code``. Its text names the ClientInfo ``client``
    and, when the next step can need a look at Windows, the WAY_* ``way`` to
    it; None leaves that out. ``automatic`` means that blueVM opened the VM
    screen by itself.

    ``parts`` are the values that do not come from ``client``: ``error``,
    ``reason``, which is not quoted because it is a text of blueVM, and for
    the ScreenError ``log_lines``, each one quoted, and ``log_path``.
    """
    client = client or ClientInfo()
    title, text = _message_texts()[code]
    sentences = [
        text
        % {
            "guide": quote(guide_path()),
            "command": lgshm.SETUP_COMMAND,
            "version": quote(client.version or lgshm.KNOWN_VERSION),
            "known": lgshm.KNOWN_VERSION,
            "path": quote(client.path),
            "config": quote(client.config_path or _USER_CONFIG),
            "error": quote(parts.get("error", client.detail)),
            "reason": parts.get("reason"),
            "detail": _client_says(client.detail),
        }
    ]
    if code == "no-client" and automatic:
        sentences.append(
            _(
                'To stop this message, switch off "Open the VM screen automatically when this '
                'VM starts" in the Setup tab.'
            )
        )
    if code in _WITH_WAY and way is not None:
        sentences.append(_way_text(way))
    log_lines = [quote(line) for line in parts.get("log_lines", ())]
    return ScreenError(code, title, " ".join(sentences), log_lines, parts.get("log_path"))


##############
# The client #
##############


def _is_root():
    """True when blueVM, and so each program that it starts, has the rights of root"""
    return 0 in (os.getuid(), os.geteuid())


def _system_folders():
    """The folders with the programs of all users"""
    if tripwire_armed():
        # Tripwire: the programs of the computer that runs the tests
        raise HostAccessForbidden("lookingglass: the programs of the real host")
    return ["/usr/local/bin", "/usr/bin"]


def find_client(environ, access=os.access):
    """
    The path of the client, or None: the first executable file of its name
    in the user's own folder, in those of the system and in the absolute
    ones of $PATH.
    """
    folders = [os.path.join(environ.get("HOME", ""), ".local", "bin")]
    folders += _system_folders()
    folders += environ.get("PATH", "").split(os.pathsep)
    for folder in folders:
        path = os.path.join(folder, CLIENT_NAME)
        if os.path.isabs(path) and os.path.isfile(path) and access(path, os.X_OK):
            return path
    return None


def client_environ(environ):
    """``environ`` without what virt-manager has set there for itself"""
    return {name: value for name, value in environ.items() if name not in _OWN_VARIABLES}


def default_popen(argv, **kwargs):
    """subprocess.Popen(), except in the test suite, where each test passes its own popen"""
    if tripwire_armed():
        raise HostAccessForbidden("The default popen of lookingglass would start %s" % argv[0])
    return subprocess.Popen(argv, **kwargs)


def _read_answer(stream, deadline):
    """
    What comes out of the pipe ``stream`` until its other end is closed, at
    most _HELP_LIMIT bytes, or None when that is not so at the ``deadline``
    """
    poller = select.poll()
    poller.register(stream, select.POLLIN)
    answer = b""
    while len(answer) < _HELP_LIMIT:
        left = deadline - time.monotonic()
        if left <= 0 or not poller.poll(left * 1000):
            return None
        part = os.read(stream.fileno(), _HELP_LIMIT - len(answer))
        if not part:
            break
        answer += part
    return answer


def _kill(process):
    """End ``process``, which leads a process group, at once, with all that it has started"""
    # Nobody has waited for it yet, so its number still means this group
    with contextlib.suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(1)


def _help_output(path, popen, environ):
    """
    What the program ``path`` prints for --help, or None when it gives no
    answer within PROBE_TIMEOUT seconds. A program that runs longer is ended.
    """
    deadline = time.monotonic() + PROBE_TIMEOUT
    process = popen(
        [path, "--help"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=client_environ(environ),
        cwd="/",
        start_new_session=True,
        close_fds=True,
    )
    answer = None
    try:
        answer = _read_answer(process.stderr, deadline)
        process.stderr.close()
        if answer is not None:
            process.wait(max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        log.debug("%s has answered, but it does not end", path)
    finally:
        process.stderr.close()
        if process.returncode is None:
            _kill(process)
    return answer


# "... | main | Looking Glass (B7)", the client's first line. The table of its
# options holds "Looking Glass (client)", but in the middle of a line.
_VERSION_RE = re.compile(r"Looking Glass \(([^()]+)\)$")
# "| spice:host | -c | 127.0.0.1 | The SPICE server host |"
_OPTION_RE = re.compile(r"\|\s*[^\s|:]+:[^\s|:]+\s*\|\s*([^\s|]*)\s*\|")
_LOADING_RE = re.compile(r"Loading config from: (.+)$")
_NO_FOLDER_RE = re.compile(r"Expected to be a directory: (.+)$")


def _first_match(regex, lines):
    """The first of ``lines`` in which ``regex`` is found, and group 1 there; (None, None)"""
    for line in lines:
        match = regex.search(line)
        if match:
            return line, match.group(1)
    return None, None


def _parse_help(path, output):
    """The ClientInfo of the program ``path`` that prints ``output`` for --help"""
    lines = [line.strip() for line in output.split("\n") if line.strip()]
    _line, version = _first_match(_VERSION_RE, lines)
    if version is None:
        detail = lines[0] if lines else _("it printed nothing")
        return ClientInfo(path, error="client-broken", detail=detail)

    def info(error=None, detail=None, config_path=None):
        return ClientInfo(path, version, CLIENTS.get(version), error, detail, config_path)

    line, folder = _first_match(_NO_FOLDER_RE, lines)
    if line is not None:
        return info("bad-config", line, folder)
    # The client names each settings file before it reads it
    _line, config_path = _first_match(_LOADING_RE, reversed(lines))
    for line in lines:
        if "Syntax error on line" in line:
            return info("bad-config", line, config_path)
    options = {match.group(1) for match in map(_OPTION_RE.match, lines) if match}
    if not options:
        if _LOADING_RE.search(lines[-1]):
            return info("bad-config", _UNREADABLE, config_path)
        return info("client-broken", lines[-1])
    if not _NEEDED_OPTIONS <= options:
        return info("client-unknown")
    return info()


def probe_client(path, popen=None, environ=None):
    """
    The ClientInfo of the program ``path``, from its answer to --help. For
    that the client opens no window and connects to nothing. There is no
    other way to ask: B7 has no --version and would start.
    """
    environ = os.environ if environ is None else environ
    try:
        output = _help_output(path, popen or default_popen, environ)
    except OSError as e:
        info = ClientInfo(path, error="client-broken", detail=e.strerror or str(e))
    else:
        if output is None:
            detail = _("no answer within %d seconds") % PROBE_TIMEOUT
            info = ClientInfo(path, error="client-broken", detail=detail)
        else:
            # The exit status says nothing: it is 255 when all is well. The
            # client repeats what a damaged settings file holds.
            info = _parse_help(path, output.decode("utf-8", errors="replace"))
    log.debug("Looking Glass client: %s", info)
    return info


# What detect_client() asked last -> the good answer
_GOOD_ANSWERS = {}


def _identity(path):
    """What changes when the file ``path`` does, or None without such a file"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def detect_client(environ=None, popen=None):
    """
    The ClientInfo of the client that open_screen() would start. A good
    answer is kept until the program changes. An error is not, because its
    cause can lie elsewhere, in a settings file or in a library.
    """
    if _is_root():
        # Every program of the user can replace the client in the first folder
        return ClientInfo(error="root")
    environ = os.environ if environ is None else environ
    path = find_client(environ)
    if path is None:
        return ClientInfo(error="no-client")
    identity = _identity(path)
    info = _GOOD_ANSWERS.get(identity)
    if info is None:
        info = probe_client(path, popen, environ)
        if info.error is None and identity is not None:
            _GOOD_ANSWERS.clear()
            _GOOD_ANSWERS[identity] = info
    return info


#########
# Start #
#########


def _spice_problem(reason):
    """The ScreenError for a SPICE display that the client cannot or must not use"""
    return message("spice-settings", reason=reason)


def spice_endpoint(live_guest):
    """
    The Endpoint of the SPICE display of a running VM. ``live_guest`` is
    parsed from the live XML, because the port exists only there. ScreenError
    for a display that other computers can reach, although the client could
    connect to it, and for one that it cannot connect to.
    """
    displays = [dev for dev in live_guest.devices.graphics if dev.type == "spice"]
    if not displays:
        raise _spice_problem(_("The VM has no SPICE display"))
    display = displays[0]
    if any(listen.type == "socket" for listen in display.listens):
        raise _spice_problem(_("The SPICE display of the VM uses a socket file"))
    addresses = [display.listen] + [listen.address for listen in display.listens]
    addresses = [address for address in addresses if address] or ["127.0.0.1"]
    for address in addresses:
        try:
            local = ipaddress.IPv4Address(address).is_loopback
        except ValueError:
            # B7 takes a host name for this computer, whatever it means
            raise _spice_problem(
                _("The SPICE display of the VM listens on %(address)s, not on an IPv4 address")
                % {"address": quote(address)}
            ) from None
        if not local:
            raise _spice_problem(
                _(
                    "The SPICE display of the VM listens on %(address)s, where other computers "
                    "may reach it"
                )
                % {"address": quote(address)}
            )
    if not isinstance(display.port, int) or not 1 <= display.port <= 65535:
        raise _spice_problem(
            _("The SPICE display of the VM has no port for connections without encryption")
        )
    return Endpoint(addresses[0], display.port)


def build_argv(client, endpoint):
    """
    The command that shows the VM at ``endpoint`` with ``client``. Every
    option has a value: B7 toggles one that has none.
    """
    # -f always, or the client prefers the /dev/kvmfr0 of another program
    argv = [client.path, "-f", lgshm.SHM_PATH, "-c", endpoint.address, "-p", str(endpoint.port)]
    if client.rules is not None:
        argv += client.rules.extra_args
    return argv


def _check_memory(conn, hostfs):
    """ScreenError when the client must not or cannot use the shared memory file"""
    facts = lgshm.read_shm_facts(hostfs)
    ids = lgshm.local_ids(conn.caps.host.get_qemu_baselabel())
    # The VM runs, so the size that it needs is no question any more
    state = lgshm.shm_state(facts, 0, ids)
    if state == lgshm.STATE_MISSING:
        raise message("shm-missing")
    if state == lgshm.STATE_UNKNOWN:
        # The client will say what is wrong, if anything is
        log.debug("Cannot read the state of %s: %s", lgshm.SHM_PATH, facts.error)
        return
    if state == lgshm.STATE_NO_USER:
        raise message("shm-no-admin")
    # Not only STATE_FOREIGN: shm_state() names first what keeps a VM from
    # starting. The client trusts the file, so its owner counts in any case.
    known_owners = (0, ids.file_uid, ids.qemu_uid, ids.user_uid)
    if state == lgshm.STATE_NOT_A_FILE or facts.uid not in known_owners or not facts.user_rw:
        raise message("shm-denied")
    if facts.size == 0:
        # The VM still uses an older file, which has no name any more
        raise message("shm-empty")


def _error_text(error, path):
    """
    The text of an OSError with its file, without the number that str() has.
    ``path`` is the file for an error that names none, as when there are too
    many processes or open files.
    """
    return "%s: %s" % (error.strerror or str(error), error.filename or path)


def _new_log(log_path):
    """
    A file descriptor of a new log. An older client, which can still run
    after a restart of blueVM, keeps its own file, which loses its name.
    """
    with contextlib.suppress(FileNotFoundError):
        os.unlink(log_path)
    return os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def _limit_log(process):
    """
    Let the client write at most LOG_LIMIT bytes into its log, which Windows
    can make it fill without end
    """
    try:
        _soft, hard = resource.prlimit(process.pid, resource.RLIMIT_FSIZE)
        if hard == resource.RLIM_INFINITY or hard > LOG_LIMIT:
            resource.prlimit(process.pid, resource.RLIMIT_FSIZE, (LOG_LIMIT, LOG_LIMIT))
    except ProcessLookupError:
        log.debug("The Looking Glass client has ended already")


def _start_client(argv, log_path, environ, popen):
    """The process of ``argv``, with a new log. OSError when that does not work."""
    log_fd = _new_log(log_path)
    try:
        # The client outlives blueVM. restore_signals: Python ignores SIGXFSZ,
        # and only a client that does so too goes on when its log is full.
        process = popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            env=client_environ(environ),
            cwd="/",
            start_new_session=True,
            close_fds=True,
            restore_signals=False,
        )
    finally:
        os.close(log_fd)
    try:
        _limit_log(process)
    except OSError as e:
        _kill(process)
        # prlimit() names no file, and the user has to know which one it is
        e.filename = log_path
        raise
    return process


def open_screen(conn, dom, log_path, *, automatic=False, hostfs=None, environ=None, popen=None):
    """
    Open a VM screen for the running VM ``dom`` and return its Session. The
    client writes into a new file ``log_path``. ``automatic`` means that
    blueVM does this by itself, without a click of the user.

    ScreenError for the first thing that is missing. Then no client runs. An
    error of libvirt passes through, except one about the setup record, which
    only the messages need.
    """
    if _is_root():
        raise message("root")
    hostfs = local_hostfs(conn, hostfs)
    if conn.is_remote() or not conn.is_qemu_privileged() or hostfs is None:
        raise message("remote")
    guest = parse_guest(conn, dom.XMLDesc(0))
    # For a VM that is off libvirt gives the stored XML, which has no id
    if guest.id is None:
        raise message("vm-off")
    if not is_bluevm_guest(guest) or provisioning.display_mode(guest) != provisioning.DISPLAY_LG:
        raise message("not-looking-glass")
    try:
        _record, record_state = provisioning.read_record_state(conn, dom)
    except libvirt.libvirtError as e:
        log.debug("Cannot read the setup record of %s: %s", guest.name, e)
        record_state = None
    way = picture_way(guest, record_state)
    environ = os.environ if environ is None else environ
    client = detect_client(environ, popen)
    if client.error is not None:
        raise message(client.error, client=client, way=way, automatic=automatic)
    endpoint = spice_endpoint(guest)
    _check_memory(conn, hostfs)
    argv = build_argv(client, endpoint)
    log.debug("Opening the VM screen of %s: %s", guest.name, " ".join(argv))
    started = time.monotonic()
    try:
        process = _start_client(argv, log_path, environ, popen or default_popen)
    except OSError as e:
        error = _error_text(e, client.path)
        raise message("cannot-start", client=client, way=way, error=error) from e
    return Session(process, client, guest.name, log_path, started, way)


def stop_session(session):
    """
    End the client of ``session``. False when it still runs after two
    signals and 2 * STOP_TIMEOUT seconds.
    """
    session.stop_requested = True
    for _attempt in range(2):
        # B7 ends in order after the first signal, except while it waits for
        # a silent display server. The second one ends it at once.
        session.process.terminate()
        try:
            session.process.wait(timeout=STOP_TIMEOUT)
            return True
        except subprocess.TimeoutExpired:
            log.debug("The Looking Glass client %s still runs", session.process.pid)
    return False
