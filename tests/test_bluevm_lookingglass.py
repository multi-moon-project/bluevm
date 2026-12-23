# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/lookingglass.py (section 11.1 of
docs/rancangan/FASE5-LOOKING-GLASS.md): how blueVM finds the Looking Glass
client, asks it for its version, starts it and ends it.

No test starts a real client or opens a window. The client is a Python
script below tmp_path, the VM one of libvirt's test driver, and the shared
memory file a ShmFacts. What the real client B7 printed is in
tests/data/bluevm/lookingglass (section 11.6 of the design).
"""

import ast
import dataclasses
import errno
import fcntl
import functools
import itertools
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time
import types

import libvirt
import pytest

from tests import utils
from tests.bluevm_fakes import RecordingPopen, expect_violations, looking_glass_client
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_propcheck import KNOWN_UNMAINTAINED
from tests.bluevm_testutil import (
    VARIANT_MAIN,
    VARIANT_NONQEMU,
    VARIANT_REMOTE,
    VARIANT_SESSION,
    reference_options,
    wizard_conn,
)
from virtinst.bluevm import lgshm, lookingglass, provisioning
from virtinst.bluevm.hostfs import HostAccessForbidden, HostFS
from virtinst.bluevm.lookingglass import (
    CLIENTS,
    WAY_CONSOLE,
    WAY_NEWER,
    WAY_RESET,
    WAY_RESTORE,
    WAY_SET_UP,
    WAYS,
    ClientInfo,
    ClientRules,
    Endpoint,
    ScreenError,
    build_argv,
    client_environ,
    detect_client,
    find_client,
    message,
    picture_way,
    probe_client,
    quote,
    spice_endpoint,
    stop_session,
)
from virtinst.bluevm.profile import build_guest, parse_guest
from virtinst.buildconfig import BuildConfig

DATA = os.path.join(utils.DATADIR, "bluevm", "lookingglass")
SETTINGS = "/home/tester/.config/looking-glass/client.ini"

# The accounts of a computer on which libvirt runs QEMU as another user than
# qemu, so that no test takes one for the other
QEMU, OTHER_QEMU, WHEEL, USER, STRANGER = 107, 108, 10, 1007, 1008
IDS = lgshm.ShmIds(
    file_uid=QEMU, file_gid=WHEEL, qemu_uid=OTHER_QEMU, qemu_gids=(OTHER_QEMU, WHEEL), user_uid=USER
)
# The file of setup-looking-glass after a VM has used it
PREPARED = lgshm.ShmFacts(
    exists=True,
    is_regular=True,
    nlink=1,
    uid=QEMU,
    gid=WHEEL,
    mode=0o660,
    size=32 << 20,
    label=lgshm.SHM_LABEL,
    user_rw=True,
    enforcing=True,
)
USER_LABEL = "unconfined_u:object_r:user_tmp_t:s0"

# What the client does after its start: it runs until a signal ends it
RUN = "time.sleep(60)"


###########
# Helpers #
###########


@functools.lru_cache(maxsize=None)
def _recorded(name):
    """What the real client printed, see section 11.6 of the design"""
    with open(os.path.join(DATA, name), "rb") as f:
        return f.read()


def _replace(data, old, new):
    assert data.count(old) == 1, old
    return data.replace(old, new)


def _without_line(data, part):
    """``data`` without its one line that holds ``part``"""
    lines = data.split(b"\n")
    assert sum(part in line for line in lines) == 1, part
    return b"\n".join(line for line in lines if part not in line)


def _wait_for(condition, seconds=20):
    """Wait until ``condition()`` is true, for another process"""
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "nothing happened in %d seconds" % seconds
        time.sleep(0.01)


def _text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _program(path, code):
    """Make ``path`` a program that runs ``code``, also when it is asked for help"""
    header = "#!%s -IS\nimport os, sys, time\n" % sys.executable
    path.write_text(header + textwrap.dedent(code), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.fixture(name="popen")
def _popen_fixture():
    popen = RecordingPopen()
    yield popen
    popen.end()


@pytest.fixture(name="folders", autouse=True)
def _folders_fixture(tmp_path, monkeypatch):
    """
    The folders in which blueVM looks for the client, all empty, with an
    ordinary user, also when root runs the tests, and enough time for a
    client on a busy computer
    """
    folders = types.SimpleNamespace(
        home=tmp_path / "home",
        own=tmp_path / "home" / ".local" / "bin",
        local=tmp_path / "usr-local-bin",
        system=tmp_path / "usr-bin",
        environ={"HOME": str(tmp_path / "home"), "PATH": "", "LANG": "C.UTF-8"},
    )
    system = [str(folders.local), str(folders.system)]
    monkeypatch.setattr(lookingglass, "_system_folders", lambda: system)
    monkeypatch.setattr(lookingglass, "_is_root", lambda: False)
    monkeypatch.setattr(lookingglass, "PROBE_TIMEOUT", 60)
    monkeypatch.setattr(lookingglass, "_GOOD_ANSWERS", {})
    return folders


# What _folders_fixture() replaces
_SYSTEM_FOLDERS = getattr(lookingglass, "_system_folders")
_IS_ROOT = getattr(lookingglass, "_is_root")
PROBE_TIMEOUT = lookingglass.PROBE_TIMEOUT


@functools.lru_cache(maxsize=None)
def _profile_xml():
    """
    The XML of a VM with the reference profile. It has a fixed SPICE port,
    because the test driver chooses none for a VM that starts.
    """
    conn = wizard_conn()
    xml = build_guest(conn, reference_options()).get_xml()
    return _edited(
        xml,
        (r'<graphics type="spice"[^>]*>', '<graphics type="spice" autoport="no" port="5900">'),
    )


def _edited(xml, *edits):
    """``xml`` with each (pattern, replacement) of ``edits`` applied once"""
    for pattern, replacement in edits:
        xml, count = re.subn(pattern, replacement, xml, flags=re.S)
        assert count == 1, pattern
    return xml


# Edits of the VM
NO_MARKER = (r"<bluevm:vm [^>]*/>", "")
NEWER_MARKER = (r'(<bluevm:vm [^>]*version=")1"', r'\g<1>2"')
DIRECT = (r'<shmem name="looking-glass">', '<shmem name="other">')
NO_PICTURE = (r'<model type="vga"/>', '<model type="none"/>')


def _listen(address):
    return (r'port="5900">', 'port="5900"><listen type="address" address="%s"/>' % address)


class _Scene:
    """
    All that a VM screen needs: a running VM with Looking Glass on a
    connection that says qemu:///system, the client in the user's folder and
    a prepared shared memory file. ``spoil`` names what is missing, with the
    names of _PROBLEMS.
    """

    def __init__(self, tmp_path, folders, monkeypatch, popen, *edits, spoil=(), start=RUN):
        self.log_path = str(tmp_path / "looking-glass.log")
        self.folders = folders
        self.environ = folders.environ
        self.popen = popen
        self.facts = PREPARED
        self.client = None
        variant = VARIANT_MAIN
        running = True
        if "root" in spoil:
            monkeypatch.setattr(lookingglass, "_is_root", lambda: True)
        if "remote" in spoil:
            variant = VARIANT_REMOTE
        if "vm-off" in spoil:
            running = False
        if "not-looking-glass" in spoil:
            edits += (DIRECT,)
        if "no-client" not in spoil:
            self.install(start=start)
        if "spice-settings" in spoil:
            edits += (_listen("0.0.0.0"),)
        if "shm-missing" in spoil:
            self.facts = lgshm.ShmFacts()
        self.conn = wizard_conn(variant)
        self.dom = self.conn.defineXML(_edited(_profile_xml(), *edits))
        if running:
            self.dom.create()
        self.hostfs = HostFS(str(tmp_path / "root"))
        monkeypatch.setattr(lgshm, "read_shm_facts", self._read_shm_facts)
        monkeypatch.setattr(lgshm, "local_ids", self._local_ids)

    def install(self, answer="b7-help.txt", start=RUN):
        """Install a client that prints the recorded ``answer`` for --help"""
        start = textwrap.dedent(start)
        self.client = looking_glass_client(self.folders.own, _recorded(answer), start)

    def _read_shm_facts(self, hostfs):
        assert hostfs is self.hostfs
        return self.facts

    def _local_ids(self, qemu_label):
        # What the capabilities of the test connection say
        assert qemu_label == ("root", 0)
        return IDS

    def open(self, **kwargs):
        arguments = {"hostfs": self.hostfs, "environ": self.environ, "popen": self.popen}
        arguments.update(kwargs)
        return lookingglass.open_screen(self.conn, self.dom, self.log_path, **arguments)

    def error(self, **kwargs):
        """The ScreenError of open(), which must not have started the client"""
        with pytest.raises(ScreenError) as info:
            self.open(**kwargs)
        assert not self.started()
        return info.value

    def started(self):
        """The command lines that started the client, not only asked it"""
        return [argv for argv, _kwargs in self.popen.calls if argv[1:] != ["--help"]]


@pytest.fixture(name="scene")
def _scene_fixture(tmp_path, folders, monkeypatch, popen):
    """_Scene(), with the edits and the keyword arguments that the test gives"""
    return functools.partial(_Scene, tmp_path, folders, monkeypatch, popen)


########################
# Constants, structure #
########################


def test_bluevm_lookingglass_constants():
    # The values of section 4.1; slice L2b and the GUI use most of them
    assert lookingglass.CLIENT_NAME == "looking-glass-client"
    assert PROBE_TIMEOUT == 5
    assert lookingglass.START_LIMIT == 15
    assert lookingglass.NO_PICTURE_LIMIT == 10
    assert lookingglass.WAITING_LIMIT == 120
    assert lookingglass.QUICK_END == 5
    assert lookingglass.STOP_TIMEOUT == 5
    assert lookingglass.LOG_NAME == "looking-glass.log"
    assert lookingglass.LOG_LIMIT == 64 * 1024 * 1024
    assert lookingglass.LOG_PART == 64 * 1024
    assert lookingglass.LOG_LINES == 40
    assert lookingglass.QUOTE_LIMIT == 200


def test_bluevm_lookingglass_imports():
    # The root process of bluevm-host must not import code that starts
    # programs of the user, and provisioning.py is imported from here
    folder = os.path.join(utils.TOPDIR, "virtinst", "bluevm")
    for name in sorted(os.listdir(folder)):
        relpath = "virtinst/bluevm/" + name
        if not name.endswith(".py") or relpath in KNOWN_UNMAINTAINED:
            continue
        names = set()
        for node in ast.walk(ast.parse(_text(os.path.join(folder, name)))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(alias.name.split(".")[-1] for alias in node.names)
                names.update((getattr(node, "module", None) or "").split("."))
        assert "lookingglass" not in names, name


def test_bluevm_lookingglass_defaults(monkeypatch, scene, popen):
    # A test without a popen of its own starts nothing, neither the probe ...
    vm = scene()
    with expect_violations("HostAccessForbidden"), pytest.raises(HostAccessForbidden):
        vm.open(popen=None)
    # ... nor, when a good answer is known, the client
    detect_client(vm.environ, popen)
    with expect_violations("HostAccessForbidden"), pytest.raises(HostAccessForbidden):
        vm.open(popen=None)
    assert not vm.started()

    # In production popen is subprocess.Popen, looked up at that moment, the
    # environment is that of blueVM, and local_hostfs() gives the host's files
    asked = []

    def local_hostfs(*args):
        asked.append(args)
        return vm.hostfs

    monkeypatch.setattr(lookingglass, "local_hostfs", local_hostfs)
    monkeypatch.setattr(lookingglass, "tripwire_armed", lambda: False)
    monkeypatch.setattr(lookingglass, "_GOOD_ANSWERS", {})
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setenv("HOME", vm.environ["HOME"])
    popen.calls.clear()
    assert lookingglass.open_screen(vm.conn, vm.dom, vm.log_path)
    assert asked == [(vm.conn, None)]
    assert [argv[:2] for argv, _kwargs in popen.calls] == [[vm.client, "--help"], [vm.client, "-f"]]
    # The Setup tab asks for the client alone
    assert detect_client() == probe_client(vm.client) == dataclasses.replace(B7, path=vm.client)
    assert all(kwargs["env"]["HOME"] == vm.environ["HOME"] for _argv, kwargs in popen.calls)


##############
# The client #
##############


def test_bluevm_lookingglass_find_order(monkeypatch, tmp_path, folders):
    environ = folders.environ
    first, second = tmp_path / "first", tmp_path / "second"
    environ["PATH"] = "%s:%s" % (first, second)
    paths = []
    for folder in (folders.own, folders.local, folders.system, first, second):
        paths.append(looking_glass_client(folder, b""))
    for path in paths:
        assert find_client(environ) == path
        os.unlink(path)
    assert find_client(environ) is None

    # The two folders of the system. Nothing in the test suite looks there.
    with expect_violations("HostAccessForbidden"), pytest.raises(HostAccessForbidden):
        _SYSTEM_FOLDERS()
    monkeypatch.setattr(lookingglass, "tripwire_armed", lambda: False)
    assert _SYSTEM_FOLDERS() == ["/usr/local/bin", "/usr/bin"]


def test_bluevm_lookingglass_find_ignores_relative_path(monkeypatch, tmp_path):
    # A client in the working directory and below it, where every one of
    # these entries leads
    for folder in (".", "bin", ".local/bin"):
        looking_glass_client(tmp_path / "work" / folder, b"")
    absolute = str(tmp_path / "work" / "bin")
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path / "work")
        assert os.path.isfile("looking-glass-client")
        assert os.path.isfile(".local/bin/looking-glass-client")
        for path in ("", ":", ".", "bin", "./bin", "../work", ":.:bin:"):
            for home in ({}, {"HOME": ""}, {"HOME": "."}):
                assert find_client({"PATH": path, **home}) is None, path
        assert find_client({}) is None
        # The next absolute one counts
        found = find_client({"PATH": ":bin:%s:/nonexistent" % absolute})
        assert found == absolute + "/looking-glass-client"


def test_bluevm_lookingglass_find_not_executable(folders):
    path = looking_glass_client(folders.own, b"")
    good = looking_glass_client(folders.system, b"")
    assert find_client(folders.environ) == path
    os.chmod(path, 0o644)
    assert find_client(folders.environ) == good
    os.unlink(path)
    # A folder, which has the same permission bit
    os.mkdir(path)
    assert find_client(folders.environ) == good
    os.rmdir(path)
    os.symlink("nothing", path)
    assert find_client(folders.environ) == good
    os.unlink(path)
    # A link to a program is one
    os.symlink(good, path)
    assert find_client(folders.environ) == path
    # The system denies the right, for example on a drive without programs
    asked = []

    def access(path, mode):
        asked.append((path, mode))
        return False

    assert find_client(folders.environ, access) is None
    assert asked == [(path, os.X_OK), (good, os.X_OK)]


@pytest.fixture(name="probe")
def _probe_fixture(tmp_path, popen, folders):
    """probe(answer, status): the ClientInfo of a client that answers so, without its path"""

    def probe(answer, status=255):
        path = looking_glass_client(tmp_path / "client", answer, status=status)
        info = probe_client(path, popen, folders.environ)
        assert info.path == path
        return dataclasses.replace(info, path=None)

    return probe


B7 = ClientInfo(version="B7", rules=CLIENTS["B7"])


def _broken(detail, version=None):
    rules = CLIENTS.get(version)
    return ClientInfo(version=version, rules=rules, error="client-broken", detail=detail)


def test_bluevm_lookingglass_parse_help_b7(probe):
    assert probe(_recorded("b7-help.txt")) == B7
    assert B7.rules is not None


def test_bluevm_lookingglass_window_title_is_no_version(probe):
    # The table of the options holds "Looking Glass (client)"
    answer = _recorded("b7-help.txt")
    assert b"| Looking Glass (client) |" in answer
    version_line = answer.split(b"\n", 1)[0]
    assert version_line.endswith(b"| Looking Glass (B7)")
    info = probe(_without_line(answer, b"Looking Glass (B7)"))
    assert info == _broken(answer.split(b"\n")[1].decode())
    # Nor does the title count when it comes first
    assert probe(_without_line(answer, b"Looking Glass (B7)") + version_line) == B7


@pytest.mark.parametrize("version", ["B8", "B8-rc1", "B7-895-432f4a0c", "UNKNOWN", "b7", "B7 "])
def test_bluevm_lookingglass_other_versions_are_unknown(probe, version):
    new = ("Looking Glass (%s)" % version).encode()
    info = probe(_replace(_recorded("b7-help.txt"), b"Looking Glass (B7)", new))
    # It can be started, but blueVM has no rules for it
    assert info == ClientInfo(version=version)
    # The client says its version first. What it repeats later is none.
    later = _recorded("b7-help.txt") + ("| main | Looking Glass (%s)\n" % version).encode()
    assert probe(later) == B7


@pytest.mark.parametrize("option", [b"-f", b"-c", b"-p"])
def test_bluevm_lookingglass_short_options_missing(probe, option):
    answer = _replace(_recorded("b7-help.txt"), b"| %s    |" % option, b"|       |")
    assert probe(answer) == dataclasses.replace(B7, error="client-unknown")
    # The text elsewhere in the table is no option
    answer = _replace(answer, b"| looking-glass-client   |", b"| %s                     |" % option)
    assert probe(answer) == dataclasses.replace(B7, error="client-unknown")


def test_bluevm_lookingglass_short_options_enough(probe):
    # blueVM needs no other option than these three
    lines = _recorded("b7-help.txt").split(b"\n")
    rows = [line for line in lines if re.search(rb"\| -[fcp] ", line)]
    assert len(rows) == 3
    assert probe(b"\n".join(lines[:1] + rows)) == B7


def test_bluevm_lookingglass_syntax_error_is_bad_config(probe):
    answer = _recorded("b7-help-syntax.txt")
    line = answer.decode().split("\n")[-2]
    assert "Syntax error on line 1, module not specified for option" in line
    expected = dataclasses.replace(B7, error="bad-config", detail=line, config_path=SETTINGS)
    assert probe(answer) == expected
    # The client reads several files; the last one that it names has the error
    lines = answer.split(b"\n")
    assert SETTINGS.encode() in lines[-3]
    lines.insert(-3, _replace(lines[-3], SETTINGS.encode(), b"/etc/looking-glass-client.ini"))
    assert probe(b"\n".join(lines)) == expected
    # Without such a line the path is not known. A table does not make it good.
    answer = _without_line(answer, b"Loading config from: ")
    assert probe(answer) == dataclasses.replace(expected, config_path=None)
    answer = _recorded("b7-help.txt") + line.encode()
    assert probe(answer) == dataclasses.replace(expected, config_path=None)


def test_bluevm_lookingglass_unreadable_settings_is_bad_config(probe):
    answer = _recorded("b7-help-unreadable.txt")
    assert answer.endswith(("Loading config from: %s\n" % SETTINGS).encode())
    detail = "the client cannot read its settings"
    expected = dataclasses.replace(B7, error="bad-config", detail=detail, config_path=SETTINGS)
    assert probe(answer) == expected
    # The file for all users, and a name with blanks
    for path in ("/etc/looking-glass-client.ini", "/home/a b/.config/looking-glass/client.ini"):
        info = probe(_replace(answer, SETTINGS.encode(), path.encode()))
        assert info == dataclasses.replace(expected, config_path=path)
    # With a table the client could read it
    answer = _recorded("b7-help.txt") + answer.split(b"\n")[-2]
    assert probe(answer) == B7


def test_bluevm_lookingglass_settings_folder_is_a_file(probe):
    answer = _recorded("b7-help-folder.txt")
    line = answer.decode().split("\n")[-2]
    path = os.path.dirname(SETTINGS)
    assert line.endswith("Expected to be a directory: " + path)
    expected = dataclasses.replace(B7, error="bad-config", detail=line, config_path=path)
    assert probe(answer, status=2) == expected
    # The client cannot get further than this, whatever else it says
    other = _recorded("b7-help-syntax.txt").split(b"\n", 1)[1]
    assert probe(answer + other, status=2) == expected
    assert probe(answer + _recorded("b7-help.txt"), status=2) == expected


def test_bluevm_lookingglass_no_table_is_broken(probe):
    # The client says its version and then something that blueVM does not know
    lines = _recorded("b7-help.txt").split(b"\n")[:4]
    assert probe(b"\n".join(lines) + b"\n\n") == _broken(lines[-1].decode(), version="B7")
    # A line of the settings that is not the last one explains nothing
    loading = _recorded("b7-help-unreadable.txt").split(b"\n")[-2]
    answer = b"\n".join([lines[0], loading, b"Segmentation fault"])
    assert probe(answer) == _broken("Segmentation fault", version="B7")
    # A row of the table has the name of the option in its first cell
    line = b"00:00:00.000 [E] main.c:1 | main | spice:host | -c | -f | -p |"
    assert probe(lines[0] + b"\n" + line) == _broken(line.decode(), version="B7")


def test_bluevm_lookingglass_no_version_line(probe):
    # A library is missing after an upgrade of Fedora: the program cannot begin
    answer = _recorded("b7-library-missing.txt")
    detail = answer.decode().rstrip("\n")
    assert detail.endswith("cannot open shared object file: No such file or directory")
    assert probe(answer, status=127) == _broken(detail)
    # Its first line says why, not a later one, and not an empty one
    assert probe(b"\n  \n" + answer + b"another line\n", status=127) == _broken(detail)


def test_bluevm_lookingglass_probe_prints_nothing(probe):
    for answer in (b"", b"\n", b" \n\t\n"):
        assert probe(answer) == _broken("it printed nothing")


def test_bluevm_lookingglass_probe_cannot_start(folders):
    # What subprocess raises for a program for another kind of processor, and
    # for a file that is gone
    for error, text in [
        (OSError(errno.ENOEXEC, os.strerror(errno.ENOEXEC), "/p"), "Exec format error"),
        (OSError(errno.ENOENT, os.strerror(errno.ENOENT), "/p"), "No such file or directory"),
        (OSError("no number"), "no number"),
    ]:

        def popen(_argv, error=error, **_kwargs):
            raise error

        info = probe_client("/p", popen, folders.environ)
        assert info == dataclasses.replace(_broken(text), path="/p")


def test_bluevm_lookingglass_help_with_wrong_bytes(probe):
    # A damaged settings file makes the client repeat bytes that are no UTF-8
    answer = _replace(_recorded("b7-help.txt"), b"| 1024x768 ", b"| \xff\xfe\x00\x80 ")
    assert probe(answer) == B7
    answer = _replace(_recorded("b7-help-syntax.txt"), b"for option", b"for \xc3(\x1b[31m")
    info = probe(answer)
    assert info.error == "bad-config"
    assert info.detail.endswith("module not specified for \ufffd(\x1b[31m")


def test_bluevm_lookingglass_probe_accepts_255(probe):
    for status in (255, 0, 1, 2, 127):
        assert probe(_recorded("b7-help.txt"), status=status) == B7


def _is_locked(path):
    with open(path, "w", encoding="utf-8") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def test_bluevm_lookingglass_probe_timeout_ends_child(monkeypatch, tmp_path, popen, folders):
    # The version alone is no answer, because the client goes on. It has also
    # started another program, as a script around the real client can. Both
    # hold the lock.
    lock = str(tmp_path / "lock")
    code = """
        import fcntl
        lock = open(%r, "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.fork()
        os.write(2, b"Looking Glass (B7)\\n")
        time.sleep(20)
    """
    path = _program(tmp_path / "client", code % lock)
    with monkeypatch.context() as patch:
        patch.setattr(lookingglass, "PROBE_TIMEOUT", 1)
        start = time.monotonic()
        info = probe_client(path, popen, folders.environ)
        assert 1 <= time.monotonic() - start < 15
    assert info == ClientInfo(path, error="client-broken", detail="no answer within 1 seconds")
    assert popen.processes[0].returncode == -signal.SIGKILL
    _wait_for(lambda: not _is_locked(lock), seconds=10)

    # The text with the real limit
    monkeypatch.setattr(lookingglass, "PROBE_TIMEOUT", PROBE_TIMEOUT)
    monkeypatch.setattr(lookingglass, "_help_output", lambda *_args: None)
    info = probe_client(path, popen, folders.environ)
    assert info.detail == "no answer within 5 seconds"


def test_bluevm_lookingglass_probe_does_not_end(tmp_path, popen, folders):
    # The whole answer is there, but the program goes on
    help_path = os.path.join(DATA, "b7-help.txt")
    code = "os.write(2, open(%r, 'rb').read())\nos.close(2)\ntime.sleep(20)" % help_path
    path = _program(tmp_path / "client", code)
    limits = []

    def impatient(argv, **kwargs):
        process = popen(argv, **kwargs)
        wait = process.wait

        def short_wait(timeout):
            limits.append(timeout)
            return wait(min(timeout, 1))

        process.wait = short_wait
        return process

    info = probe_client(path, impatient, folders.environ)
    assert info == dataclasses.replace(B7, path=path)
    # It gets the rest of the time that the answer has left
    assert 0 < limits[0] < 60
    assert popen.processes[0].returncode == -signal.SIGKILL


def test_bluevm_lookingglass_probe_prints_without_end(tmp_path, popen, folders):
    code = "while True:\n    os.write(2, b'Help! ' * 1000 + b'\\n')"
    path = _program(tmp_path / "client", code)
    start = time.monotonic()
    info = probe_client(path, popen, folders.environ)
    # blueVM has stopped to read long before the time is up, and that ends
    # the program
    assert time.monotonic() - start < 30
    assert info.error == "client-broken"
    assert info.detail.startswith("Help! Help! ")
    assert popen.processes[0].returncode not in (None, 0, -signal.SIGKILL)


def test_bluevm_lookingglass_answer_limit(monkeypatch):
    read_answer = getattr(lookingglass, "_read_answer")
    monkeypatch.setattr(lookingglass, "_HELP_LIMIT", 8)
    for text in (b"12345678", b"123456789"):
        reader, writer = os.pipe()
        with open(reader, "rb") as stream, open(writer, "wb", buffering=0) as other_end:
            other_end.write(text)
            # The time is up, also for a program that never stops to print
            assert read_answer(stream, time.monotonic() - 1) is None
            # At once, although the other end is still open
            assert read_answer(stream, time.monotonic() + 1) == b"12345678"


def test_bluevm_lookingglass_probe_argv_is_help_only(monkeypatch, popen, folders):
    path = looking_glass_client(folders.own, _recorded("b7-help.txt"))
    folders.environ["SSH_ASKPASS_REQUIRE"] = "force"
    # The number of a program that has ended can belong to another one
    monkeypatch.setattr(os, "killpg", None)
    probe_client(path, popen, folders.environ)
    [(argv, kwargs)] = popen.calls
    # Never --version, which B7 does not know: it would start
    assert argv == [path, "--help"]
    assert kwargs == {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.PIPE,
        "env": {"HOME": str(folders.home), "PATH": "", "LANG": "C.UTF-8"},
        "cwd": "/",
        "start_new_session": True,
        "close_fds": True,
    }
    assert popen.processes[0].stderr.closed


def test_bluevm_lookingglass_detect_as_root_starts_nothing(monkeypatch, popen, folders):
    looking_glass_client(folders.own, _recorded("b7-help.txt"))
    # Not even a look at the folders of the user
    monkeypatch.setattr(lookingglass, "find_client", None)
    monkeypatch.setattr(lookingglass, "_is_root", lambda: True)
    assert detect_client(folders.environ, popen) == ClientInfo(error="root")
    assert not popen.calls
    for uid, euid in itertools.product((0, 1000), repeat=2):
        with monkeypatch.context() as patch:
            patch.setattr(os, "getuid", lambda uid=uid: uid)
            patch.setattr(os, "geteuid", lambda euid=euid: euid)
            assert _IS_ROOT() is (uid == 0 or euid == 0)


def test_bluevm_lookingglass_detect_no_client(popen, folders):
    assert detect_client(folders.environ, popen) == ClientInfo(error="no-client")
    assert not popen.calls


def _asked(folders, popen, expected):
    """How many programs detect_client() starts, when it gives ``expected`` twice"""
    before = len(popen.calls)
    assert detect_client(folders.environ, popen) == expected
    assert detect_client(folders.environ, popen) == expected
    return len(popen.calls) - before


@pytest.mark.parametrize("version", ["B7", "B8-rc1"])
def test_bluevm_lookingglass_detect_keeps_good_result(popen, folders, version):
    answer = _replace(_recorded("b7-help.txt"), b"(B7)", b"(%s)" % version.encode())
    path = looking_glass_client(folders.system, answer)
    expected = ClientInfo(path, version, CLIENTS.get(version))
    assert _asked(folders, popen, expected) == 1
    assert _asked(folders, popen, expected) == 0
    # The user's own client comes first, although it is the same file. It is
    # a link here, as to the folder in which it was built.
    os.makedirs(folders.own)
    own = str(folders.own / "looking-glass-client")
    os.symlink(path, own)
    os.symlink(path + ".answer", own + ".answer")
    expected = dataclasses.replace(expected, path=own)
    assert _asked(folders, popen, expected) == 1
    # It is built again, and not even the size is another one
    looking_glass_client(folders.system, answer)
    assert _asked(folders, popen, expected) == 1
    os.unlink(path)
    looking_glass_client(folders.system, answer)
    assert _asked(folders, popen, expected) == 1


@pytest.mark.parametrize("field", ["st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"])
def test_bluevm_lookingglass_detect_notices_change(monkeypatch, popen, folders, field):
    path = looking_glass_client(folders.own, _recorded("b7-help.txt"))
    expected = dataclasses.replace(B7, path=path)
    assert _asked(folders, popen, expected) == 1
    original = os.stat

    def changed(path, **kwargs):
        st = original(path, **kwargs)
        values = {name: getattr(st, name) for name in dir(st) if name.startswith("st_")}
        values[field] += 1
        return types.SimpleNamespace(**values)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", changed)
        asked = _asked(folders, popen, expected)
    assert asked == 1


def test_bluevm_lookingglass_detect_changed_while_asked(popen, folders):
    # The program is replaced while the old one answers
    path = looking_glass_client(folders.own, _recorded("b7-help.txt"))

    def replacing(argv, **kwargs):
        process = popen(argv, **kwargs)
        process.wait(20)
        looking_glass_client(folders.own, _recorded("b7-library-missing.txt"))
        os.utime(path, ns=(1, 1))
        return process

    assert detect_client(folders.environ, replacing).version == "B7"
    assert detect_client(folders.environ, popen).error == "client-broken"


def test_bluevm_lookingglass_detect_asks_again_after_error(popen, folders):
    # The user repairs the settings file; the program stays as it is
    path = looking_glass_client(folders.own, _recorded("b7-help-syntax.txt"))
    before = os.stat(path)
    assert detect_client(folders.environ, popen).error == "bad-config"
    assert detect_client(folders.environ, popen).error == "bad-config"
    assert len(popen.calls) == 2
    with open(path + ".answer", "wb") as f:
        f.write(_recorded("b7-help.txt"))
    after = os.stat(path)
    assert (after.st_ino, after.st_ctime_ns) == (before.st_ino, before.st_ctime_ns)
    assert detect_client(folders.environ, popen) == dataclasses.replace(B7, path=path)


###############
# The command #
###############

LOCAL = Endpoint("127.0.0.1", 5900)


def test_bluevm_lookingglass_argv():
    client = ClientInfo("/home/user/.local/bin/looking-glass-client", "B7", CLIENTS["B7"])
    assert build_argv(client, LOCAL) == [
        "/home/user/.local/bin/looking-glass-client",
        "-f",
        "/dev/shm/looking-glass",
        "-c",
        "127.0.0.1",
        "-p",
        "5900",
    ]
    argv = build_argv(client, Endpoint("127.0.0.2", 65535))
    assert argv[3:] == ["-c", "127.0.0.2", "-p", "65535"]


@pytest.mark.parametrize("version", sorted(CLIENTS) + ["B9"])
def test_bluevm_lookingglass_argv_never_has(version):
    rules = CLIENTS.get(version)
    argv = build_argv(ClientInfo("/p", version, rules), LOCAL)
    # Each word is one of the three options, its value, or an option of the
    # version's rules in the form name=value. B7 toggles one without a value.
    assert argv[1:7:2] == ["-f", "-c", "-p"]
    assert not any(value.startswith("-") for value in argv[2:7:2])
    assert argv[7:] == list(rules.extra_args if rules else ())
    assert all(re.fullmatch(r"\w+:\w+=[^=]+", word) for word in argv[7:]), argv
    # No other settings file, and the window belongs to the user
    assert "-C" not in argv
    assert not any("win:" in word for word in argv)


def test_bluevm_lookingglass_argv_extra_args():
    extra = ("spice:waitForServer=no", "spice:usbAudio=no")
    argv = build_argv(ClientInfo("/p", "B8", ClientRules(extra_args=extra)), LOCAL)
    assert argv[:7] == ["/p", "-f", "/dev/shm/looking-glass", "-c", "127.0.0.1", "-p", "5900"]
    assert argv[7:] == list(extra)
    assert build_argv(ClientInfo("/p", "B8"), LOCAL) == argv[:7]
    assert build_argv(ClientInfo("/p", "B7", CLIENTS["B7"]), LOCAL) == argv[:7]


OUTSIDE = "The SPICE display of the VM listens on %s, where other computers may reach it"
NO_IPV4 = "The SPICE display of the VM listens on %s, not on an IPv4 address"
NO_PORT = "The SPICE display of the VM has no port for connections without encryption"
SOCKET = "The SPICE display of the VM uses a socket file"
NONE = "The VM has no SPICE display"


def _display(attributes="", children="", kind="spice"):
    return "<graphics type='%s' %s>%s</graphics>" % (kind, attributes, children)


def _address(address, attributes="port='5900'"):
    """What libvirt writes for a running VM"""
    child = "<listen type='address' address='%s'/>" % address
    return _display("%s autoport='yes' listen='%s'" % (attributes, address), child)


@pytest.mark.parametrize(
    ("graphics", "expected"),
    [
        (_address("127.0.0.1"), LOCAL),
        (_address("127.0.0.2", "port='5901' tlsPort='5902'"), Endpoint("127.0.0.2", 5901)),
        (_address("127.255.255.254", "port='1'"), Endpoint("127.255.255.254", 1)),
        (_address("127.0.0.1", "port='65535'"), Endpoint("127.0.0.1", 65535)),
        # No address means this computer
        (_display("port='5900'"), LOCAL),
        (_display("port='5900' listen=''"), LOCAL),
        (_display("port='5900'", "<listen type='address'/>"), LOCAL),
        # The first SPICE display counts, not a VNC display before it
        (_display("port='5907'", kind="vnc") + _address("127.0.0.1"), LOCAL),
        (_address("127.0.0.1") + _address("0.0.0.0", "port='5905'"), LOCAL),
        (_address("0.0.0.0") + _address("127.0.0.1"), OUTSIDE % "0.0.0.0"),
        # Addresses that others can reach
        (_address("192.168.1.10"), OUTSIDE % "192.168.1.10"),
        (_address("10.0.0.1"), OUTSIDE % "10.0.0.1"),
        (_address("126.255.255.255"), OUTSIDE % "126.255.255.255"),
        (_address("128.0.0.0"), OUTSIDE % "128.0.0.0"),
        # ... also when only one of two places has it
        (_display("port='5900' listen='0.0.0.0'"), OUTSIDE % "0.0.0.0"),
        (
            _display("port='5900'", "<listen type='network' network='n' address='192.168.122.1'/>"),
            OUTSIDE % "192.168.122.1",
        ),
        (
            _display(
                "port='5900' listen='127.0.0.1'",
                "<listen type='address' address='127.0.0.1'/>"
                "<listen type='address' address='0.0.0.0'/>",
            ),
            OUTSIDE % "0.0.0.0",
        ),
        # No address in numbers of the kind that the client takes
        (_address("::1"), NO_IPV4 % "::1"),
        (_address("::ffff:127.0.0.1"), NO_IPV4 % "::ffff:127.0.0.1"),
        (_address("localhost"), NO_IPV4 % "localhost"),
        (_address("127.1"), NO_IPV4 % "127.1"),
        (_address("127.0.0.1 "), NO_IPV4 % "127.0.0.1 "),
        (_address("127.0.0.1&#x202e;"), NO_IPV4 % "127.0.0.1\\u202e"),
        # Ports
        (_address("127.0.0.1", "tlsPort='5901'"), NO_PORT),
        (_address("127.0.0.1", "port='-1' tlsPort='5901'"), NO_PORT),
        (_address("127.0.0.1", "port='-1'"), NO_PORT),
        (_address("127.0.0.1", "port='0'"), NO_PORT),
        (_address("127.0.0.1", "port='65536'"), NO_PORT),
        (_address("127.0.0.1", "port='many'"), NO_PORT),
        (_display("autoport='no'", "<listen type='none'/>"), NO_PORT),
        # A socket file, no SPICE display, no display at all
        (_display("", "<listen type='socket' socket='/run/spice.sock'/>"), SOCKET),
        (_display("port='5900'", kind="vnc"), NONE),
        ("", NONE),
    ],
    ids=itertools.count(),
)
def test_bluevm_lookingglass_endpoint_table(graphics, expected):
    xml = "<domain type='kvm' id='1'><name>vm</name><devices>%s</devices></domain>" % graphics
    guest = parse_guest(wizard_conn(), xml)
    if isinstance(expected, Endpoint):
        assert spice_endpoint(guest) == expected
        return
    with pytest.raises(ScreenError) as info:
        spice_endpoint(guest)
    assert info.value.code == "spice-settings"
    assert info.value.text.startswith(expected + '. Press "Shut Down..." in the Setup tab. ')


def test_bluevm_lookingglass_environ_cleaned():
    environ = {
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "GSETTINGS_SCHEMA_DIR": "/usr/share/glib-2.0/schemas",
        "SSH_ASKPASS_REQUIRE": "force",
        "SSH_ASKPASS": "/usr/bin/askpass",
        "PATH": "/usr/bin",
    }
    before = dict(environ)
    assert client_environ(environ) == {
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "SSH_ASKPASS": "/usr/bin/askpass",
        "PATH": "/usr/bin",
    }
    assert environ == before


#########
# Start #
#########

# What can be wrong, in the order in which open_screen() looks for it. The
# names are the codes of the messages.
_PROBLEMS = (
    "root",
    "remote",
    "vm-off",
    "not-looking-glass",
    "no-client",
    "spice-settings",
    "shm-missing",
)


@pytest.mark.parametrize(
    "problems",
    [(problem,) for problem in _PROBLEMS] + list(itertools.combinations(_PROBLEMS, 2)),
    ids="+".join,
)
def test_bluevm_lookingglass_open_order(scene, problems):
    vm = scene(spoil=problems)
    with open(vm.log_path, "w", encoding="utf-8") as f:
        f.write("of the last VM screen")
    assert vm.error().code == problems[0]
    # The log of the last VM screen stays when there is no new one
    assert _text(vm.log_path) == "of the last VM screen"


def test_bluevm_lookingglass_refuses_root(monkeypatch, tmp_path, popen):
    monkeypatch.setattr(lookingglass, "_is_root", lambda: True)
    # Before anything else is asked
    with pytest.raises(ScreenError) as info:
        lookingglass.open_screen(None, None, str(tmp_path / "log"), popen=popen)
    assert info.value.code == "root"
    assert not popen.calls


@pytest.mark.parametrize("variant", [VARIANT_REMOTE, VARIANT_SESSION, VARIANT_NONQEMU])
def test_bluevm_lookingglass_refuses_remote(tmp_path, popen, variant):
    conn = wizard_conn(variant)
    log_path = str(tmp_path / "log")
    # The VM is not asked. A given hostfs does not make the VM a local one.
    for hostfs in (None, HostFS(str(tmp_path))):
        with pytest.raises(ScreenError) as info:
            lookingglass.open_screen(conn, None, log_path, hostfs=hostfs, popen=popen)
        assert info.value.code == "remote"
    assert not popen.calls


def test_bluevm_lookingglass_refuses_test_connection(scene):
    # The test driver has no VM whose memory this computer holds
    assert scene().error(hostfs=None).code == "remote"


@pytest.mark.parametrize("edit", [NO_MARKER, DIRECT], ids=["marker", "direct"])
def test_bluevm_lookingglass_refuses_other_vms(scene, edit):
    assert scene(edit).error().code == "not-looking-glass"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ("b7-help-syntax.txt", "bad-config"),
        ("b7-help-unreadable.txt", "bad-config"),
        ("b7-help-folder.txt", "bad-config"),
        ("b7-library-missing.txt", "client-broken"),
    ],
)
def test_bluevm_lookingglass_refuses_client(scene, answer, code):
    vm = scene(NO_PICTURE)
    vm.install(answer)
    # The message has all that the probe found
    client = detect_client(vm.environ, vm.popen)
    assert client.error == code
    error = vm.error(automatic=True)
    assert error.code == code
    assert error.text == message(code, client=client, way=WAY_SET_UP).text


def _facts(**changes):
    """The prepared file with ``changes``"""
    return dataclasses.replace(PREPARED, **changes)


@pytest.mark.parametrize(
    ("facts", "code"),
    [
        (PREPARED, None),
        # The VM runs, so nothing counts here that would only keep it from
        # starting: a label, the right of QEMU, a smaller size
        (_facts(uid=USER, gid=USER, mode=0o600), None),
        (_facts(uid=USER, label=USER_LABEL), None),
        (_facts(uid=0, gid=0, mode=0o666, size=1), None),
        (_facts(uid=OTHER_QEMU, has_acl=True), None),
        # The state cannot be read: the client will tell
        (lgshm.ShmFacts(exists=None, enforcing=True, error="Permission denied"), None),
        (lgshm.ShmFacts(enforcing=True), "shm-missing"),
        # Prepared, but this user is not in the group wheel, whatever the size
        (_facts(user_rw=False), "shm-no-admin"),
        (_facts(user_rw=False, size=0), "shm-no-admin"),
        (_facts(user_rw=False, size=1), "shm-no-admin"),
        # The file that QEMU makes itself
        (_facts(uid=OTHER_QEMU, gid=OTHER_QEMU, mode=0o644, user_rw=False), "shm-denied"),
        (_facts(uid=0, mode=0o600, user_rw=False), "shm-denied"),
        # Another account made it, whatever else is wrong with it
        (_facts(uid=STRANGER, mode=0o666), "shm-denied"),
        (_facts(uid=STRANGER, mode=0o666, label=USER_LABEL), "shm-denied"),
        (_facts(uid=STRANGER, gid=USER, mode=0o664), "shm-denied"),
        (_facts(uid=STRANGER, mode=0o666, size=0), "shm-denied"),
        # A link, and a second name
        (_facts(is_regular=False, user_rw=False), "shm-denied"),
        (_facts(is_regular=False, uid=USER), "shm-denied"),
        (_facts(nlink=2), "shm-denied"),
        # Empty while the VM runs
        (_facts(size=0), "shm-empty"),
        (_facts(uid=USER, size=0), "shm-empty"),
    ],
)
def test_bluevm_lookingglass_refuses_foreign_file(scene, facts, code):
    vm = scene()
    vm.facts = facts
    if code is None:
        vm.open()
        assert len(vm.started()) == 1
    else:
        assert vm.error().code == code


def test_bluevm_lookingglass_reads_the_real_facts(monkeypatch, tmp_path, scene):
    # Without a stand-in for the facts: a file of this user, which lies where
    # libvirt puts the memory of the profile
    read_shm_facts = lgshm.read_shm_facts
    vm = scene()
    monkeypatch.setattr(lgshm, "read_shm_facts", read_shm_facts)
    ids = dataclasses.replace(IDS, user_uid=os.getuid())
    monkeypatch.setattr(lgshm, "local_ids", lambda _label: ids)
    assert vm.error().code == "shm-missing"
    path = tmp_path / "root" / "dev" / "shm" / "looking-glass"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    path.chmod(0o600)
    assert vm.error().code == "shm-empty"
    path.write_bytes(b"\0")
    vm.open()
    assert len(vm.started()) == 1


def test_bluevm_lookingglass_popen_arguments(scene, popen):
    vm = scene(_listen("127.0.0.3"))
    vm.environ.update(
        WAYLAND_DISPLAY="wayland-0", GSETTINGS_SCHEMA_DIR="/schemas", SSH_ASKPASS_REQUIRE="force"
    )
    times = []

    def timed(argv, **kwargs):
        times.append(time.monotonic())
        return popen(argv, **kwargs)

    session = vm.open(popen=timed)
    [_probe, (argv, kwargs)] = popen.calls
    memory = ["-f", "/dev/shm/looking-glass"]
    assert argv == [vm.client] + memory + ["-c", "127.0.0.3", "-p", "5900"]
    log_fd = kwargs.pop("stdout")
    # No shell, and SIGXFSZ stays ignored in the client, see the log limit
    assert kwargs == {
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "env": {
            "HOME": vm.environ["HOME"],
            "PATH": "",
            "LANG": "C.UTF-8",
            "WAYLAND_DISPLAY": "wayland-0",
        },
        "cwd": "/",
        "start_new_session": True,
        "close_fds": True,
        "restore_signals": False,
    }
    # blueVM keeps no hold on the log
    with pytest.raises(OSError, match=os.strerror(errno.EBADF)):
        os.fstat(log_fd)
    assert session.process is popen.processes[-1]
    assert session.client == dataclasses.replace(B7, path=vm.client)
    assert session.vm_name == vm.dom.name()
    assert session.log_path == vm.log_path
    # Right before the start, so without the time that the probe took
    assert times[0] < session.started <= times[1]
    assert not session.stop_requested
    assert not session.silent


@pytest.mark.parametrize("version", ["B8-rc1", "B7-895-432f4a0c"])
def test_bluevm_lookingglass_opens_unknown_version(scene, version):
    # blueVM has no rules for this client, and starts it like the one it knows
    vm = scene()
    answer = _replace(_recorded("b7-help.txt"), b"(B7)", b"(%s)" % version.encode())
    looking_glass_client(vm.folders.own, answer, RUN)
    session = vm.open()
    [argv] = vm.started()
    memory = ["-f", "/dev/shm/looking-glass"]
    assert argv == [vm.client] + memory + ["-c", "127.0.0.1", "-p", "5900"]
    assert session.client == ClientInfo(vm.client, version, rules=None, error=None)
    assert session.process.poll() is None


def test_bluevm_lookingglass_client_process(scene):
    # What the started process sees of all this
    report = """
        import json
        print(json.dumps({
            "argv": sys.argv[1:],
            "cwd": os.getcwd(),
            "leader": os.getsid(0) == os.getpid(),
            "input": os.read(0, 1) == b"",
            "files": sorted(os.listdir("/proc/self/fd")),
            "environ": dict(os.environ),
        }), flush=True)
        os.write(2, b"to stderr\\n")
        time.sleep(60)
    """
    vm = scene(start=report)
    vm.environ.update(GSETTINGS_SCHEMA_DIR="/schemas", XDG_RUNTIME_DIR="/run/user/1000")
    vm.open()
    _wait_for(lambda: _text(vm.log_path).endswith("to stderr\n"))
    seen = json.loads(_text(vm.log_path).split("\n")[0])
    # Files 0 to 2, and the one that lists the folder
    assert len(seen.pop("files")) == 4
    assert seen == {
        "argv": ["-f", "/dev/shm/looking-glass", "-c", "127.0.0.1", "-p", "5900"],
        "cwd": "/",
        "leader": True,
        "input": True,
        "environ": {
            "HOME": vm.environ["HOME"],
            "PATH": "",
            "LANG": "C.UTF-8",
            "XDG_RUNTIME_DIR": "/run/user/1000",
        },
    }


def test_bluevm_lookingglass_way_from_live_xml(scene):
    # The VM was finalised while it was off, and the next start will give it
    # an emulated display and another port again
    vm = scene(NO_PICTURE)
    options = reference_options()
    guest = parse_guest(vm.conn, _profile_xml())
    vm.conn.defineXML(_edited(_profile_xml(), (r'port="5900"', 'port="5977"')))
    record = provisioning.new_record(guest, options, now="2026-12-21T10:00:00Z")
    provisioning.write_record(vm.conn, vm.dom, record)
    stored = parse_guest(vm.conn, vm.dom.XMLDesc(2))
    assert provisioning.has_emulated_display(stored)
    assert stored.devices.graphics[0].port == 5977
    session = vm.open()
    assert session.way == WAY_RESTORE
    [argv] = vm.started()
    assert argv[-1] == "5900"


@pytest.mark.parametrize(
    ("edits", "way"),
    [((), WAY_CONSOLE), ((NO_PICTURE,), WAY_SET_UP), ((NO_PICTURE, NEWER_MARKER), WAY_NEWER)],
    ids=["console", "set-up", "newer"],
)
def test_bluevm_lookingglass_way_in_messages(scene, edits, way):
    vm = scene(*edits, spoil=["no-client"])
    for automatic in (False, True):
        error = vm.error(automatic=automatic)
        assert error.code == "no-client"
        assert error.text == message("no-client", way=way, automatic=automatic).text
    # The user has built the client. A VM of a newer blueVM gets a VM screen
    # too, because that changes nothing.
    vm.install()
    assert vm.open().way == way


@pytest.mark.parametrize(
    ("edits", "way"), [((), WAY_CONSOLE), ((NO_PICTURE,), None)], ids=["console", "none"]
)
def test_bluevm_lookingglass_opens_undefined_vm(scene, edits, way):
    # The VM was undefined while it runs. libvirt then refuses to read the
    # setup record, and the Setup tab, which the other ways lead to, does not
    # show the VM.
    vm = scene(*edits, spoil=["no-client"])
    vm.dom.undefine()
    assert vm.dom.isActive()
    assert vm.dom.UUIDString() not in [one.uuid for one in provisioning.list_setup_vms(vm.conn)]
    error = vm.error()
    assert error.code == "no-client"
    assert error.text == message("no-client", way=way).text
    vm.install()
    assert vm.open().way == way
    assert len(vm.started()) == 1


def test_bluevm_lookingglass_libvirt_error(scene):
    # Not a problem of the VM screen, so it has no message here
    vm = scene(spoil=["vm-off"])
    vm.dom.undefine()
    with pytest.raises(libvirt.libvirtError):
        vm.open()
    assert not vm.popen.calls


def test_bluevm_lookingglass_cannot_start(monkeypatch, scene, popen):
    vm = scene(NO_PICTURE)

    def expected(error, path):
        # message() cuts the path when the folder of the test has a long one
        return message("cannot-start", way=WAY_SET_UP, error="%s: %s" % (error, path)).text

    # The log cannot be made: its folder is gone, or its name is a folder
    log_path = vm.log_path
    vm.log_path = log_path + "/missing/looking-glass.log"
    error = vm.error()
    assert error.code == "cannot-start"
    assert error.text == expected("No such file or directory", vm.log_path)
    vm.log_path = log_path
    os.mkdir(log_path)
    error = vm.error()
    assert error.code == "cannot-start"
    assert error.text == expected("Is a directory", log_path)
    os.rmdir(log_path)

    # Another program makes a file of that name in the moment after blueVM
    # has removed the old one
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("not from blueVM")
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", lambda _path: None)
        error = vm.error()
    assert error.code == "cannot-start"
    assert error.text == expected("File exists", log_path)
    assert _text(log_path) == "not from blueVM"

    # The program was fine when it was asked, and is not any more. Too many
    # processes are an error without a file.
    for reason, text in [
        (OSError(errno.ENOEXEC, os.strerror(errno.ENOEXEC), vm.client), "Exec format error"),
        (OSError(errno.EAGAIN, os.strerror(errno.EAGAIN)), "Resource temporarily unavailable"),
        (OSError("no number"), "no number"),
    ]:

        def refuse(argv, reason=reason, **kwargs):
            if argv[1:] == ["--help"]:
                return popen(argv, **kwargs)
            raise reason

        error = vm.error(popen=refuse)
        assert error.code == "cannot-start"
        assert error.text == expected(text, vm.client)

    # The log cannot be limited: then the client does not run on
    def prlimit(*_args):
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(resource, "prlimit", prlimit)
    with pytest.raises(ScreenError) as info:
        vm.open()
    assert info.value.code == "cannot-start"
    assert info.value.text == expected("Operation not permitted", log_path)
    assert len(vm.started()) == 1
    assert popen.processes[-1].returncode == -signal.SIGKILL


############
# Log file #
############


def test_bluevm_lookingglass_log_is_a_new_file(tmp_path, scene, popen):
    # Each client writes another line when the test makes a file for it
    late = str(tmp_path / "late-")
    vm = scene(
        start="""
        print("first line", flush=True)
        while not os.path.exists(%r + str(os.getpid())):
            time.sleep(0.01)
        print("late line", flush=True)
        time.sleep(60)
        """
        % late
    )
    # Somebody else's file behind a link with the name of the log
    other = tmp_path / "other"
    other.write_text("not a log")
    os.symlink(other, vm.log_path)
    # The rights do not depend on the umask
    umask = os.umask(0)
    try:
        vm.open()
    finally:
        os.umask(umask)
    first = os.lstat(vm.log_path)
    assert stat.S_ISREG(first.st_mode)
    assert stat.S_IMODE(first.st_mode) == 0o600
    assert other.read_text() == "not a log"

    with open(vm.log_path, encoding="utf-8") as old_log:
        # blueVM was started again, and the old client still runs
        vm.open()
        second = os.lstat(vm.log_path)
        assert (second.st_dev, second.st_ino) != (first.st_dev, first.st_ino)
        assert popen.processes[1].poll() is None
        with open(late + str(popen.processes[1].pid), "w", encoding="utf-8"):
            pass
        lines = []
        _wait_for(lambda: lines.extend(old_log) or "late line\n" in lines)
        assert lines == ["first line\n", "late line\n"]
    _wait_for(lambda: _text(vm.log_path))
    assert _text(vm.log_path) == "first line\n"


def test_bluevm_lookingglass_log_limit(monkeypatch, tmp_path, scene):
    limit = 100000
    monkeypatch.setattr(lookingglass, "LOG_LIMIT", limit)
    done = str(tmp_path / "done")
    vm = scene(
        start="""
        import resource
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if resource.getrlimit(resource.RLIMIT_FSIZE)[0] == %d:
                break
            time.sleep(0.01)
        refused = 0
        for _part in range(500):
            try:
                os.write(2, b"x" * 1023 + b"\\n")
            except OSError:
                refused += 1
        with open(%r, "w") as f:
            f.write(str(refused))
        time.sleep(60)
        """
        % (limit, done)
    )
    session = vm.open()
    pid = session.process.pid
    assert resource.prlimit(pid, resource.RLIMIT_FSIZE) == (limit, limit)
    _wait_for(lambda: os.path.exists(done) and _text(done))
    # The log is full, and the client goes on
    assert int(_text(done)) == 500 - (limit // 1024 + 1)
    assert os.stat(vm.log_path).st_size == limit
    assert session.process.poll() is None


def test_bluevm_lookingglass_log_limit_sends_no_signal(tmp_path, scene, popen):
    # A Python program ignores the signal of the limit by itself. The real
    # client goes on only when it ignores the signal from its first moment.
    status = str(tmp_path / "status")

    def watched(argv, **kwargs):
        before_exec = functools.partial(shutil.copyfile, "/proc/self/status", status)
        return popen(argv, preexec_fn=before_exec, **kwargs)

    scene().open(popen=watched)
    [ignored] = re.findall(r"^SigIgn:\s*([0-9a-f]+)$", _text(status), re.M)
    assert int(ignored, 16) & 1 << signal.SIGXFSZ - 1


def test_bluevm_lookingglass_log_limit_kept(scene, popen):
    # A lower limit of the desktop stays, because no user may raise it
    lower = (3000, 4000)

    def limited(argv, **kwargs):
        process = popen(argv, **kwargs)
        if argv[1:] != ["--help"]:
            resource.prlimit(process.pid, resource.RLIMIT_FSIZE, lower)
        return process

    session = scene().open(popen=limited)
    assert resource.prlimit(session.process.pid, resource.RLIMIT_FSIZE) == lower


@pytest.mark.parametrize(
    ("infinity", "hard", "limited"),
    [
        # What Python says for "no limit", since version 3.15 and before
        ((1 << 64) - 1, (1 << 64) - 1, True),
        (-1, -1, True),
        (-1, lookingglass.LOG_LIMIT + 1, True),
        (-1, lookingglass.LOG_LIMIT, False),
        (-1, 0, False),
    ],
)
def test_bluevm_lookingglass_log_limit_table(monkeypatch, infinity, hard, limited):
    calls = []

    def prlimit(*args):
        calls.append(args)
        return 0, hard

    monkeypatch.setattr(resource, "RLIM_INFINITY", infinity)
    monkeypatch.setattr(resource, "prlimit", prlimit)
    getattr(lookingglass, "_limit_log")(types.SimpleNamespace(pid=4711))
    both = (64 << 20, 64 << 20)
    changes = [(4711, resource.RLIMIT_FSIZE, both)] if limited else []
    assert calls == [(4711, resource.RLIMIT_FSIZE)] + changes


def test_bluevm_lookingglass_log_limit_of_ended_client(monkeypatch, scene, popen):
    # The client can end at once, for example without one of its libraries.
    # Its log says why, so that is no error here.
    def ended(argv, **kwargs):
        process = popen(argv, **kwargs)
        if argv[1:] != ["--help"]:
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        return process

    vm = scene(start="sys.exit(127)")
    assert vm.open(popen=ended).process.wait(20) == 127

    def prlimit(*_args):
        raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))

    monkeypatch.setattr(resource, "prlimit", prlimit)
    assert vm.open(popen=ended).process.wait(20) == 127


#######
# End #
#######


@pytest.mark.parametrize("signals", [1, 2])
def test_bluevm_lookingglass_stop_twice(monkeypatch, scene, signals):
    # A client that ends after so many signals
    start = """
        count = 0

        def caught(_signum, _frame):
            global count
            count += 1
            print("signal", count, flush=True)
            if count == %d:
                os._exit(7)

        signal.signal(signal.SIGTERM, caught)
        print("ready", flush=True)
        while True:
            time.sleep(60)
    """
    vm = scene(start=start % signals)
    session = vm.open()
    real_wait = session.process.wait
    timeouts = []

    def wait(timeout):
        """Wait only until the client has caught the signal, or for its end"""
        timeouts.append(timeout)
        _wait_for(lambda: "signal %d\n" % len(timeouts) in _text(vm.log_path))
        return real_wait(20 if len(timeouts) == signals else 0)

    _wait_for(lambda: _text(vm.log_path) == "ready\n")
    with monkeypatch.context() as patch:
        patch.setattr(session.process, "wait", wait)
        assert stop_session(session) is True
    assert timeouts == [5] * signals
    assert session.process.returncode == 7
    assert session.stop_requested
    assert not session.silent


def test_bluevm_lookingglass_stop_ended_client(scene):
    session = scene(start="sys.exit(3)").open()
    assert session.process.wait(20) == 3
    assert stop_session(session) is True


class _Deaf:
    """A process that ignores every signal, with a clock of its own"""

    pid = 4711

    def __init__(self):
        self.clock = 0
        self.signals = []

    def terminate(self):
        self.signals.append(self.clock)

    def wait(self, timeout):
        self.clock += timeout
        raise subprocess.TimeoutExpired("looking-glass-client", timeout)


def test_bluevm_lookingglass_stop_gives_up():
    process = _Deaf()
    session = lookingglass.Session(process, B7, "vm", "/log", 0.0, WAY_CONSOLE)
    assert stop_session(session) is False
    assert process.signals == [0, 5]
    assert process.clock == 10
    assert session.stop_requested


############
# Messages #
############


def test_bluevm_lookingglass_screen_error_parts():
    error = ScreenError("a-code", "The title", "The text.", ["line 1", "line 2"], "/the/log")
    assert isinstance(error, provisioning.ActionError)
    assert error.code == "a-code"
    # Code that knows only an ActionError never shows a line of the log
    assert (error.title, error.text) == ("The title", "The text.")
    assert (error.message, error.details) == ("The title", "The text.")
    assert str(error) == "The title"
    assert error.log_lines == ("line 1", "line 2")
    assert error.log_path == "/the/log"
    error = message("cannot-start", error="x", log_lines=["a line"], log_path="/the/log")
    assert (error.log_lines, error.log_path) == (("a line",), "/the/log")
    assert "a line" not in error.text
    error = message("vm-off")
    assert (error.log_lines, error.log_path) == ((), None)


def test_bluevm_lookingglass_picture_way_table():
    conn = wizard_conn()
    vga, none = '<video><model type="vga"/></video>', '<video><model type="none"/></video>'
    markers = {
        1: '<b:vm xmlns:b="urn:bluevm:libvirt:domain:1.0" version="1"/>',
        2: '<b:vm xmlns:b="urn:bluevm:libvirt:domain:1.0" version="2"/>',
        None: '<b:vm xmlns:b="urn:bluevm:libvirt:domain:1.0" version="damaged"/>',
    }

    def way(videos, record_state, marker=1):
        xml = "<domain type='kvm'><metadata>%s</metadata><devices>%s</devices></domain>"
        return picture_way(parse_guest(conn, xml % (markers[marker], videos)), record_state)

    states = {
        provisioning.RECORD_OK: WAY_RESTORE,
        provisioning.RECORD_NONE: WAY_SET_UP,
        provisioning.RECORD_INVALID: WAY_RESET,
        provisioning.RECORD_MISMATCH: WAY_RESET,
        provisioning.RECORD_TOO_NEW: WAY_NEWER,
    }
    for state, expected in states.items():
        assert way(none, state) == expected
        assert way("", state) == expected
        # The console window shows an emulated display, whatever the record is
        for marker in markers:
            assert way(vga, state, marker) == WAY_CONSOLE
            assert way(none + vga, state, marker) == WAY_CONSOLE
        # The Setup tab changes no VM with another marker
        assert way(none, state, 2) == WAY_NEWER
        assert way(none, state, None) == WAY_NEWER
    assert set(states.values()) | {WAY_CONSOLE} == set(WAYS)
    # libvirt cannot read the record of a VM that was undefined while it runs
    for marker in markers:
        assert way(none, None, marker) is None
        assert way("", None, marker) is None
        assert way(vga, None, marker) == WAY_CONSOLE


FORCE_OFF = (
    'If you cannot see Windows: press "Shut Down..." in the Setup tab, or "Force Off..." if the '
    "VM still runs after two minutes. Then press "
)
START = ' and "Start VM...". The console window then shows Windows.'
WAY_TEXTS = {
    WAY_CONSOLE: "If you cannot see Windows, use the console window.",
    WAY_RESTORE: FORCE_OFF + '"Restore Setup Display..."' + START,
    WAY_SET_UP: FORCE_OFF + '"Set Up This VM...", "Restore Setup Display..."' + START,
    WAY_RESET: FORCE_OFF + '"Reset Setup Record...", "Restore Setup Display..."' + START,
    WAY_NEWER: "If you cannot see Windows: switch your monitor to the input of the NVIDIA card, "
    "or use the newer blueVM that set this VM up.",
}
WITH_WAY = ("no-client", "client-broken", "client-unknown", "cannot-start")
CODES = WITH_WAY + (
    "bad-config",
    "root",
    "remote",
    "vm-off",
    "not-looking-glass",
    "spice-settings",
    "shm-missing",
    "shm-denied",
    "shm-no-admin",
    "shm-empty",
)
FULL = ClientInfo(
    "/opt/the client", "B8-rc1", None, "bad-config", "the line", "/etc/looking-glass-client.ini"
)


def test_bluevm_lookingglass_works_without_picture():
    parts = {"error": "ERROR", "reason": "REASON"}
    assert set(getattr(lookingglass, "_message_texts")()) == set(CODES)
    for code in CODES:
        plain = message(code, client=FULL, **parts)
        assert plain.code == code
        assert plain.title
        assert not plain.title.endswith(".")
        assert plain.text.endswith(".")
        # Every name has got its value
        assert "%" not in plain.title + plain.text
        assert "None" not in plain.text
        assert "To stop this message" not in plain.text
        for way in WAYS:
            text = message(code, client=FULL, way=way, **parts).text
            if code in WITH_WAY:
                assert text == plain.text + " " + WAY_TEXTS[way]
            else:
                assert text == plain.text
        # Only a missing client is a reason to switch the automatic start off
        text = message(code, client=FULL, way=WAY_CONSOLE, automatic=True, **parts).text
        assert ("To stop this message, switch off" in text) == (code == "no-client")


def test_bluevm_lookingglass_no_forbidden_advice():
    texts = getattr(lookingglass, "_message_texts")()
    words = [word for pair in texts.values() for word in pair]
    words += [getattr(lookingglass, "_way_text")(way) for way in WAYS]
    for text in words:
        assert not re.search(
            "permissive|setenforce|setsebool|semanage|chcon|disable secure boot|copr|rpmfusion|"
            "kvm_hidden|vendor_id|amd_iommu|nodedev",
            text,
            re.I,
        )
        # Paths, commands and addresses of the web are values, so that no
        # translation changes them
        assert "/" not in text
        assert "bluevm-host" not in text


def test_bluevm_lookingglass_message_texts():
    guide = quote(os.path.join(utils.TOPDIR, "docs", "PANDUAN-LOOKING-GLASS.md"))
    known = lgshm.KNOWN_VERSION
    broken = ClientInfo("/opt/lg", error="client-broken", detail="it printed nothing")
    texts = {
        "no-client": (None, "The guide %s shows how to build version %s on" % (guide, known)),
        "client-broken": (broken, "/opt/lg cannot be used: it printed nothing. This can happen"),
        "client-unknown": (FULL, "/opt/the client has version B8-rc1 and lacks an option"),
        "bad-config": (
            FULL,
            "The client says: the line. Correct or rename /etc/looking-glass-client.ini, then",
        ),
        "shm-missing": (None, "run sudo bluevm-host setup-looking-glass in a terminal, then"),
        "shm-denied": (None, "run sudo bluevm-host setup-looking-glass in a terminal, then"),
    }
    for code, (client, part) in texts.items():
        assert part in message(code, client=client).text, code
    assert "as the guide %s shows." % guide in message("client-broken", client=broken).text
    text = message("client-unknown", client=FULL).text
    assert text.endswith("Build version %s as the guide %s shows." % (known, guide))
    # The client named no version and no settings file
    unknown = ClientInfo("/opt/lg", detail="the line")
    text = message("client-unknown", client=unknown).text
    assert "/opt/lg has version %s and" % known in text
    text = message("bad-config", client=unknown).text
    assert "Correct or rename ~/.config/looking-glass/client.ini, then" in text
    # The sentence about the automatic start comes before the way
    text = message("no-client", way=WAY_CONSOLE, automatic=True).text
    assert text.endswith(
        'on this computer. To stop this message, switch off "Open the VM screen automatically '
        'when this VM starts" in the Setup tab. ' + WAY_TEXTS[WAY_CONSOLE]
    )


def test_bluevm_lookingglass_message_unreadable_settings(probe):
    # The client does not say that itself, so the text does not claim it
    client = probe(_recorded("b7-help-unreadable.txt"))
    expected = "The client cannot read its settings. Correct or rename %s, then try again."
    assert message("bad-config", client=client).text == expected % SETTINGS


def test_bluevm_lookingglass_message_quotes():
    evil = "a\nb\x1b[31m\u202e" + "x" * 300
    quoted = "a\\x0ab\\x1b[31m\\u202e" + "x" * 179 + "\u2026"
    client = ClientInfo(evil, evil, None, "client-broken", evil, evil)
    for code, count in [("client-broken", 2), ("client-unknown", 2), ("bad-config", 2)]:
        text = message(code, client=client).text
        assert text.isprintable()
        assert text.count(quoted) == count, code
        assert text.count("xxx") == quoted.count("xxx") * count, code
    text = message("cannot-start", error=evil).text
    assert text.startswith(quoted + ". Check the file")
    # Each line of the log for itself
    lines = message("client-broken", client=client, log_lines=[evil, "a line"]).log_lines
    assert lines == (quoted, "a line")


def test_bluevm_lookingglass_quote():
    assert quote("a line") == "a line"
    assert quote("a\nb\r\t\x00\x1b[0m") == "a\\x0ab\\x0d\\x09\\x00\\x1b[0m"
    assert quote("\u202eabc") == "\\u202eabc"
    assert quote("é\u4e16") == "é\u4e16"
    # 200 characters, the escapes counted
    assert quote("x" * 200) == "x" * 200
    assert quote("x" * 201) == "x" * 199 + "\u2026"
    assert quote("\n" * 51) == "\\x0a" * 49 + "\\x0" + "\u2026"
    assert len(quote("\n" * 51)) == 200


def test_bluevm_lookingglass_guide_path(monkeypatch):
    in_docs = os.path.join(utils.TOPDIR, "docs", "PANDUAN-LOOKING-GLASS.md")
    assert lookingglass.guide_path() == in_docs
    monkeypatch.setattr(BuildConfig, "running_from_srcdir", False)
    packaged = "/usr/share/doc/virt-manager-common/PANDUAN-LOOKING-GLASS.md"
    assert lookingglass.guide_path() == packaged
