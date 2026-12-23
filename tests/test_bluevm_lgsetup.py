# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/lgsetup.py, the command setup-looking-glass, and of
the two methods of HostWriter that only this command uses (section 6 of
docs/rancangan/FASE5-LOOKING-GLASS.md).

The shared memory file of every test lies below a fake root, never in the
/dev/shm of the computer that runs the tests.
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison

import builtins
import dataclasses
import errno
import json
import os
import pwd
import shutil
import stat
import tempfile

import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostcli, hostfs, hostrun, hostwrite, lgsetup, lgshm, txn
from virtinst.bluevm.hostwrite import HostWriteError

NAME = "setup-looking-glass"
RUN = (NAME, "--yes")
OTHER = ("test-other", "--yes")
DIR = "/usr/local/lib/tmpfiles.d"
CONF = DIR + "/bluevm-looking-glass.conf"
SHM = "/dev/shm/looking-glass"
TOOL = "/usr/bin/systemd-tmpfiles"
LABEL = "system_u:object_r:svirt_image_t:s0"
QEMU_LABEL = "system_u:object_r:svirt_tmpfs_t:s0:c12,c34"

DIR_ID, CONF_ID, SHM_ID = IDS = ("dir:" + DIR, "file:" + CONF, "shared-memory:" + SHM)

REFUSED = hostcli.EXIT_REFUSED
RESTORED = hostcli.EXIT_FAILED_RESTORED
INCOMPLETE = hostcli.EXIT_RESTORE_INCOMPLETE

# Section 6.1 of the design
TEXT = b"""\
# Managed by bluevm-host. To undo setup-looking-glass, see "bluevm-host history".
# bluevm-format: 1
# The shared memory file of Looking Glass. QEMU (the owner) and the
# administrators of this computer (the group wheel) may open it.
f /dev/shm/looking-glass 0660 qemu wheel -
t /dev/shm/looking-glass - - - - security.selinux=system_u:object_r:svirt_image_t:s0
"""
# What an earlier version of blueVM may have written
OLDER = TEXT.replace(b"0660", b"0640")
# Content of the shared memory file that must not turn up anywhere
MARKER = b"BLUEVM-PICTURE-OF-WINDOWS"

ADMINISTRATORS = (
    "Administrators of this computer (the group wheel), and every program they run, can see and "
    "change the picture of a VM that uses Looking Glass."
)
DISCARDED = "The current content of the file is discarded."
NO_RESTART = "No restart is needed."
ROOT_OPEN = "Needs root to check: which programs have /dev/shm/looking-glass open."
GONE = "The earlier content of /dev/shm/looking-glass does not come back."
WANTED = "owner qemu, group wheel, mode 0660, SELinux label " + LABEL
AFTER = "After the change: " + WANTED
IN_USE = "/dev/shm/looking-glass stays as it is, because it is in use: qemu-system-x86 (pid 4242)."
DISAPPEARS = "It disappears at the next restart."
KEEP = "Keep /dev/shm/looking-glass, which is prepared already"
NOT_PREPARED = "systemd did not prepare /dev/shm/looking-glass as it should: "


#########
# Hosts #
#########


def _build(root, selinux):
    """A small host with all that the command reads"""
    build = fakes.SysfsBuilder(root)
    # An empty code directory: make_env() need not copy the code
    build.mkdir(fakes.CODE_DIR)
    for path in ("/etc/modprobe.d", "/run", "/usr/local/lib", "/var/lib"):
        build.mkdir(path)
    build.mkdir("/dev/shm", 0o1777)
    build.write("/dev/shm/other", b"of another program")
    # Stands for the device, which only root could make
    build.write("/dev/null", b"")
    build.write("/usr/lib/tmpfiles.d/x11.conf", "D! /tmp/.X11-unix 1777 root root 10d\n")
    build.write("/proc/1/comm", "systemd\n")
    for name in ("restorecon", "systemd-tmpfiles"):
        build.tool(name)
    build.selinux(selinux)
    build.btime(int(fakes.FIXED_NOW.timestamp()) - 3600)
    return build


class Host:
    """A fake host: its env, its SysfsBuilder, and what tests do with them"""

    def __init__(self, env):
        self.env = env
        self.build = fakes.SysfsBuilder(env.root, env)
        self.shm = fakes.SharedMemory(env)

    def run(self, *argv, wanted=hostcli.EXIT_OK):
        """Run bluevm-host and return its standard output"""
        code, out, err = fakes.run_cli(self.env, argv)
        assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
        return out

    def json(self, *argv, wanted=hostcli.EXIT_OK):
        return json.loads(self.run(*argv, "--json", wanted=wanted))

    def plan(self, *argv, wanted=hostcli.EXIT_OK):
        """The plan of a --dry-run, which must not change anything"""
        argv = [*(argv or (NAME,)), "--dry-run", "--json"]
        code, out, err = fakes.assert_read_only(self.env, argv)
        assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
        return json.loads(out)["plan"]

    def apply(self):
        """Run the command and return its transaction id"""
        return self.json(*RUN)["result"]["txid"]

    def fail(self, wanted=RESTORED):
        """The messages of a run that fails, whose record says so"""
        result = self.json(*RUN, wanted=wanted)["result"]
        state = "failed-restored" if wanted == RESTORED else "restore-failed"
        assert self.record(result["txid"])["state"] == result["state"] == state
        return result["messages"]

    def undo(self, txid):
        """The messages of a rollback that ends well"""
        result = self.json("rollback", txid, "--yes")["result"]
        assert result["state"] == "rolled-back"
        return result["messages"]

    def both(self):
        """This host for root and for a normal user"""
        user = Host(fakes.user_env(self.env))
        user.env.nss = self.env.nss
        return self, user

    def open(self, path=SHM, pid=4242, comm="qemu-system-x86"):
        """A program that has a file open"""
        fakes.B550.process(self.build, pid, comm, opened=["/dev/null", path])

    def path(self, hostpath):
        return os.path.join(self.env.root, hostpath[1:])

    def read(self, hostpath):
        """The content of a file, None when it is missing"""
        try:
            with open(self.path(hostpath), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def mode(self, hostpath):
        return stat.S_IMODE(os.lstat(self.path(hostpath)).st_mode)

    def inode(self):
        return os.lstat(self.path(SHM)).st_ino

    def facts(self):
        return lgshm.read_shm_facts(self.env.hostfs)

    def prepared(self):
        """True when the shared memory file is there as the lines say, and empty"""
        facts = self.facts()
        return facts.size == 0 and lgshm.is_prepared(facts, os.getuid(), os.getgid())

    def tree(self):
        return fakes.host_tree(self.env.root)

    def record(self, txid):
        return json.loads(self.read(txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME))

    def calls(self, name="systemd-tmpfiles"):
        """The command lines of a tool so far"""
        return [argv for argv in self.env.runner.calls if os.path.basename(argv[0]) == name]


class Hosts:
    """Makes hosts, each in a directory of its own"""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.count = 0

    def _path(self):
        self.count += 1
        path = self.tmp_path / ("host%d" % self.count)
        path.mkdir()
        return path

    def __call__(self, prepare=None, selinux="enforcing", **kwargs):
        """``prepare`` changes the Host; ``kwargs`` go to make_env()"""
        path = self._path()
        _build(path / "root", selinux)
        host = Host(fakes.make_env(path, **kwargs))
        if prepare is not None:
            prepare(host)
        return host

    def reference(self):
        """A whole reference host, which can restart"""
        host = Host(fakes.make_env(self._path()))
        host.build.reference_host()
        return host


def _other_operation():
    """A change that has nothing to do with this command"""
    step = txn.FileStep("/etc/modprobe.d/bluevm-vfio.conf", b"# another change\n", 0o644)
    return hostcli.Operation(
        "test-other",
        "Another change",
        inspect=lambda _env, _args: None,
        plan=lambda _facts, _args: txn.Plan("test-other", [step.change(None)], [step]),
    )


@pytest.fixture(name="hosts")
def _hosts(tmp_path, monkeypatch):
    # A simulated crash copies the files as they are, synced or not
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    monkeypatch.setitem(hostcli.SUBCOMMANDS, "test-other", (__name__, "_other_operation"))
    monkeypatch.setitem(txn.OPERATION_CHANGE_IDS, "test-other", ("file:/etc/modprobe.d/*",))
    return Hosts(tmp_path)


def _with_dir(host):
    host.build.mkdir(DIR)


def _older(host):
    """The lines and the file of an earlier version of blueVM"""
    host.build.write(CONF, OLDER)
    host.shm.put(mode=0o640, label=LABEL)


def _qemus_file(host):
    """What QEMU makes when nobody prepared the file; it holds pictures"""
    host.shm.put(MARKER * 100, 0o644, label=QEMU_LABEL)


def _without_lines(host):
    """A prepared file and no lines, as a rollback leaves it to a running VM"""
    host.shm.put(MARKER * 100, 0o660, label=LABEL)


def _other_lines(host):
    """A prepared file, and lines of blueVM that would make another one"""
    host.build.write(CONF, OLDER)
    _without_lines(host)


def _deny(host, *paths):
    """From now on ``host`` cannot read ``paths`` either: (path, kind) of a deny set"""
    usual = () if host.env.privileged else hostrun.ROOT_ONLY_PATHS
    xattrs = fakes.FakeXattrs(host.env)
    host.env.hostfs = hostfs.HostFS(host.env.root, deny=[*usual, *paths], getxattr=xattrs)


def _codes(plan):
    return [refusal["code"] for refusal in plan["refusals"]]


def _changes(plan):
    return [(change["id"], change["action"]) for change in plan["changes"]]


def _details(plan, change_id=SHM_ID):
    """The lines below a change"""
    [change] = [change for change in plan["changes"] if change["id"] == change_id]
    return change["diff"].splitlines()


def _owner():
    """Whose files of a test are, as a record and --abandon write it"""
    owner = (os.getuid(), os.getgid())
    return "root:root" if owner == (0, 0) else "%d:%d" % owner


def _satisfied(plan):
    return (plan["changes"], plan["refusals"]) == ([], [])


def _text(monkeypatch, old, new):
    """Let the command write other lines for systemd"""
    text = lgsetup.TMPFILES_TEXT
    assert text.count(old) == 1
    monkeypatch.setattr(lgsetup, "TMPFILES_TEXT", text.replace(old, new))


def _unreadable(host, monkeypatch):
    """From now on nobody can tell what the shared memory file is"""

    def failing(_path, _name):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(host.env.hostfs, "getxattr", failing)


def _refusals(plan):
    return [(item["code"], item["message"], item["advice"]) for item in plan["refusals"]]


def _after_tmpfiles(monkeypatch, action):
    """Let ``action()`` run after every start of systemd-tmpfiles"""

    class Disturbed(fakes.FakeTmpfiles):
        def __call__(self, argv, input_bytes):
            result = super().__call__(argv, input_bytes)
            action()
            return result

    monkeypatch.setitem(fakes.SIMULATORS, "systemd-tmpfiles", Disturbed)


#############
# Constants #
#############


@pytest.mark.parametrize("selinux", ["enforcing", "permissive"])
def test_bluevm_lgsetup_golden_file(hosts, selinux):
    # Byte for byte, in a directory that dracut does not copy into the boot
    # image (/etc/tmpfiles.d is one that it copies)
    assert lgsetup.TMPFILES_TEXT.encode("utf-8") == TEXT
    host = hosts(selinux=selinux)
    host.run(*RUN)
    assert host.read(CONF) == TEXT
    assert (host.mode(DIR), host.mode(CONF)) == (0o755, 0o644)
    for path in (DIR, CONF):
        assert host.env.labeler.context(path) == "system_u:object_r:lib_t:s0"
    assert host.prepared()
    assert not host.facts().has_acl
    assert os.listdir(host.path(DIR)) == ["bluevm-looking-glass.conf"]


def test_bluevm_lgsetup_constants():
    # The step, the allowlist, the runner and the client's side agree
    assert (hostrun.TMPFILES_CONF, lgsetup.TMPFILES_DIR) == (CONF, DIR)
    assert hostwrite.SHARED_MEMORY == lgshm.SHM_PATH == SHM
    assert (lgshm.SHM_USER, lgshm.SHM_GROUP, lgshm.SHM_MODE) == ("qemu", "wheel", 0o660)
    assert lgshm.SHM_LABEL == LABEL
    assert lgsetup.TMPFILES_DIRS == (
        "/etc/tmpfiles.d",
        "/run/tmpfiles.d",
        "/usr/local/lib/tmpfiles.d",
        "/usr/lib/tmpfiles.d",
    )


def test_bluevm_lgsetup_command():
    # What the messages of the VM screen tell the user to type
    assert lgshm.SETUP_COMMAND == "sudo bluevm-host " + lgsetup.NAME
    assert hostcli.SUBCOMMANDS[lgsetup.NAME] == ("virtinst.bluevm.lgsetup", "setup_operation")
    operation = lgsetup.setup_operation()
    assert operation.name == lgsetup.NAME == NAME
    assert list(map(list, operation.examples)) == [[], ["--dry-run"]]
    assert txn.MANUAL_REMOVAL[NAME] == "sudo rm -f %s %s" % (CONF, SHM)
    # It cannot make a computer unbootable, and is no way out of anything
    assert NAME not in txn.EMERGENCY_EXITS
    assert lgsetup.SharedMemoryStep.kind not in txn.BOOT_KINDS
    assert not lgsetup.SharedMemoryStep.restart_required


############
# The plan #
############


def test_bluevm_lgsetup_plan_fresh(hosts):
    host = hosts()
    for each in host.both():
        plan = each.plan()
        assert _changes(plan) == [(DIR_ID, "create"), (CONF_ID, "create"), (SHM_ID, "ensure")]
        assert [line[1:] for line in _details(plan, CONF_ID)] == TEXT.decode().splitlines()
        assert _details(plan) == ["Now: absent", AFTER]
        assert (plan["notes"], plan["warnings"]) == ([ADMINISTRATORS, NO_RESTART], [])
        assert not plan["reboot_required"]
        assert plan["complete_view"]
    [_dir, _file, change] = plan["changes"]
    assert (
        change["summary"] == "Make /dev/shm/looking-glass, the shared memory file of Looking Glass"
    )
    host = hosts(_with_dir)
    assert _changes(host.plan()) == [(CONF_ID, "create"), (SHM_ID, "ensure")]


def test_bluevm_lgsetup_confirmation(hosts):
    # Nothing without a yes, and nothing without root
    host = hosts()
    start = host.tree()
    host.run(NAME, wanted=hostcli.EXIT_NOT_CONFIRMED)
    obj = host.both()[1].json(*RUN, wanted=hostcli.EXIT_NEEDS_ROOT)
    # The GUI has no button for it
    command = "sudo bluevm-host setup-looking-glass --yes --json"
    assert obj["error"]["message"] == "Needs root: run '%s'." % command
    assert host.tree() == start
    for answer, wanted in (("n", hostcli.EXIT_NOT_CONFIRMED), ("y", hostcli.EXIT_OK)):
        host = hosts(tty_answers=[answer])
        host.run(NAME, wanted=wanted)
        assert host.prepared() == (answer == "y")


@pytest.mark.parametrize("size", [0, 1, 1 << 20])
def test_bluevm_lgsetup_plan_satisfied_any_size(hosts, size):
    # QEMU gives the file the size of the VM
    host = hosts()
    host.run(*RUN)
    host.shm.grow(size)
    txids = fakes.txid_dirs(host.env.root)
    for each in host.both():
        code, out, _err = fakes.assert_read_only(each.env, RUN)
        assert (code, out) == (0, "Nothing to do.\n")
        plan = each.plan()
        assert (_satisfied(plan), plan["notes"], plan["complete_view"]) == (True, [], True)
    # Also while a VM uses it: no refusal when there is nothing to do
    host.open()
    assert host.run(*RUN) == "Nothing to do.\n"
    assert fakes.txid_dirs(host.env.root) == txids
    assert host.facts().size == size


@pytest.mark.parametrize(
    ("disturb", "wanted"),
    [
        (lambda host: host.build.write(CONF, OLDER), [(CONF_ID, "update")]),
        (lambda host: host.build.write(CONF, TEXT + b"\n"), [(CONF_ID, "update")]),
        (lambda host: os.chmod(host.path(CONF), 0o600), [(CONF_ID, "update")]),
        (lambda host: host.build.remove(CONF), [(CONF_ID, "create")]),
        (lambda host: host.build.remove(DIR), [(DIR_ID, "create"), (CONF_ID, "create")]),
        (lambda host: host.build.remove(SHM), []),
        (lambda host: os.chmod(host.path(SHM), 0o640), []),
        (lambda host: os.chmod(host.path(SHM), 0o4660), []),
        (lambda host: host.shm.set(label=QEMU_LABEL), []),
        (lambda host: host.shm.set(label=LABEL + ":c1"), []),
        (lambda host: host.shm.set(label=None), []),
        (lambda host: host.shm.set(acl="an ACL"), []),
        (lambda host: os.link(host.path(SHM), host.path("/dev/shm/second-name")), []),
        (lambda host: host.env.nss.names.update(qemu=(1, 1)), []),
        (lambda host: host.env.nss.groups.update(wheel=(1, [])), []),
    ],
)
def test_bluevm_lgsetup_plan_repairs(hosts, disturb, wanted):
    # Whatever is not as section 6.5 says is put right, and nothing else. A
    # prepared file stays when only the lines are wrong. It is in the plan,
    # because the rollback of the lines decides about it too.
    host = hosts()
    host.run(*RUN)
    inode = host.inode()
    disturb(host)
    plan = host.plan()
    assert _changes(plan) == [*wanted, (SHM_ID, "ensure")]
    assert (plan["changes"][-1]["summary"] == KEEP) == bool(wanted)
    # The test cannot give a file to somebody else
    host.env.nss = fakes.FakeNSS()
    host.run(*RUN)
    assert (host.read(CONF), host.mode(CONF)) == (TEXT, 0o644)
    assert host.prepared()
    if wanted:
        assert host.inode() == inode
    assert _satisfied(host.plan())


@pytest.mark.parametrize(
    ("uid", "gid", "wanted"),
    [(107, 10, True), (10, 107, False), (108, 10, False), (107, 108, False)],
)
def test_bluevm_lgsetup_owner_and_group(hosts, monkeypatch, uid, gid, wanted):
    # The user id of qemu and the group id of wheel, not the group of qemu
    # and not the two the wrong way round. All files of a test have the same
    # owner, so the facts say another one.
    host = hosts(_lines_only)
    host.env.nss = fakes.FakeNSS(names={"qemu": (107, 108)}, groups={"wheel": (10, [])})
    host.shm.put(mode=0o660, label=LABEL)
    facts = dataclasses.replace(host.facts(), uid=uid, gid=gid)
    monkeypatch.setattr(lgshm, "read_shm_facts", lambda _hostfs: facts)
    assert _satisfied(host.plan()) == wanted
    problems = lgsetup.SharedMemoryStep().verify_applied(host.env)
    state = "owner %d, group %d, mode 0660, SELinux label %s." % (uid, gid, LABEL)
    assert problems == ([] if wanted else [NOT_PREPARED + state])


def test_bluevm_lgsetup_plan_keeps_a_prepared_file(hosts, monkeypatch):
    # Only the lines are written, whoever uses the file. A run that fails
    # leaves it too.
    host = hosts(_without_lines)
    host.open()
    start, inode = host.tree(), host.inode()
    plan = host.plan()
    assert _changes(plan) == [(DIR_ID, "create"), (CONF_ID, "create"), (SHM_ID, "ensure")]
    assert (plan["changes"][-1]["summary"], _details(plan)) == (KEEP, [])
    assert plan["notes"] == [ADMINISTRATORS, NO_RESTART]
    with monkeypatch.context() as patch:
        patch.setattr(lgsetup.SharedMemoryStep, "verify_applied", lambda _step, _env: ["Wrong."])
        assert host.fail() == ["The change failed: Wrong.", "The previous state was restored."]
    assert (host.tree(), host.inode()) == (start, inode)
    txid = host.apply()
    assert (host.read(SHM), host.inode(), host.calls()) == (MARKER * 100, inode, [])
    step = host.record(txid)["steps"][-1]
    assert (step["status"], step["untouched"]) == ("applied", True)
    assert step["before"] == step["after"]


def test_bluevm_lgsetup_kept_file_changed_meanwhile(hosts, monkeypatch):
    # The plan promised that the file stays, and it is not prepared any more
    host = hosts(_without_lines)
    real = lgsetup.SharedMemoryStep.snapshot

    def snapshot(step, env, txdir):
        real(step, env, txdir)
        os.chmod(host.path(SHM), 0o666)

    monkeypatch.setattr(lgsetup.SharedMemoryStep, "snapshot", snapshot)
    assert host.fail() == [
        "The change failed: %s was changed by another program." % SHM,
        "The previous state was restored.",
    ]
    assert (host.read(CONF), host.read(SHM), host.mode(SHM)) == (None, MARKER * 100, 0o666)


def test_bluevm_lgsetup_plan_shows_existing_file(hosts):
    # The user sees exactly what goes: owner, group, mode and label. The
    # file and its label can come from any user of the computer.
    uid, gid = os.getuid(), os.getgid()
    group = "root" if gid == 0 else str(gid)
    evil = "user_u:object_r:\x1b[31mred_t\n:s0"
    host = hosts(lambda host: host.shm.put(MARKER, 0o604, label=evil, acl="an ACL"))
    os.link(host.path(SHM), host.path("/dev/shm/second-name"))
    host.env.nss = fakes.FakeNSS(
        users={uid: ("evil\x1b[2J\nuser", gid)},
        names={"qemu": (107, 107)},
        groups={"wheel": (10, [])},
    )
    plan = host.plan()
    [now, after] = _details(plan)
    assert now == (
        "Now: owner evil\\x1b[2J\\x0auser, group %s, mode 0604, SELinux label "
        "user_u:object_r:\\x1b[31mred_t\\x0a:s0, 2 names, an access control list" % group
    )
    assert after == AFTER
    assert plan["changes"][-1]["summary"] == "Remove %s and make it anew, empty" % SHM
    assert plan["notes"] == [ADMINISTRATORS, DISCARDED, NO_RESTART]
    text = host.run(NAME, "--dry-run")
    assert now in text
    assert "\x1b" not in text
    assert MARKER.decode() not in text
    # Without a name in the list of users, the numbers
    host.env.nss.users = {1: ("nobody-else", 1)}
    assert _details(host.plan())[0].startswith("Now: owner %d, group %s, " % (uid, group))
    # The usual case: QEMU made it
    host = hosts(_qemus_file)
    assert _details(host.plan())[0] == "Now: owner qemu, group wheel, mode 0644, SELinux label " + (
        QEMU_LABEL
    )
    host.env.nss.groups["wheel"] = (gid + 1, [])
    assert "group %s," % group in _details(host.plan())[0]
    host.shm.set(label=None)
    assert _details(host.plan())[0].endswith("SELinux label none")


def test_bluevm_lgsetup_count_of_names(hosts, monkeypatch):
    # Some languages have several plural forms, and the number decides
    plural = "<%d>"
    monkeypatch.setattr(
        builtins, "ngettext", lambda _one, many, count: plural % count + many, raising=False
    )
    host = hosts(_qemus_file)
    os.link(host.path(SHM), host.path("/dev/shm/second-name"))
    assert _details(host.plan())[0].endswith(", <2>2 names")


@pytest.mark.parametrize("prepare", [None, _qemus_file, _older])
def test_bluevm_lgsetup_digest_equal_root_and_user(hosts, prepare):
    host = hosts(prepare)
    root, user = [each.plan() for each in host.both()]
    assert root["digest"] == user["digest"]
    unknown = [ROOT_OPEN] if prepare is not None else []
    assert user["notes"] == root["notes"] + unknown
    assert (root["complete_view"], user["complete_view"]) == (True, not unknown)
    # A VM that starts changes the size: no reason to ask again
    if prepare is not None:
        host.shm.grow(host.facts().size + 4096)
        # What a program has open, only root can see
        host.open()
        refused = host.plan(wanted=REFUSED)
        assert (_codes(refused), refused["digest"]) == (["shm-in-use"], root["digest"])
        host.build.remove("/proc/4242")
    host.run(*RUN, "--expect-plan", user["digest"])
    assert host.prepared()


@pytest.mark.parametrize(
    "change",
    [
        lambda host: host.shm.put(MARKER, 0o644, label=LABEL),
        lambda host: os.chmod(host.path(SHM), 0o600),
        lambda host: host.shm.set(acl="an ACL"),
        lambda host: os.link(host.path(SHM), host.path("/dev/shm/second-name")),
        lambda host: host.build.remove(SHM),
    ],
)
def test_bluevm_lgsetup_digest_of_another_file(hosts, change):
    # The user agreed to the removal of the file that the preview showed
    host = hosts(_qemus_file)
    digest = host.plan()["digest"]
    change(host)
    start = host.tree()
    host.run(*RUN, "--expect-plan", digest, wanted=hostcli.EXIT_PLAN_CHANGED)
    assert host.tree() == start


def test_bluevm_lgsetup_change_ids(hosts):
    # Every change of every plan is in the class of the operation, and the
    # class has nothing else
    assert txn.OPERATION_CHANGE_IDS[NAME] == IDS
    found = set()
    for prepare in (None, _with_dir, _older, _qemus_file, _without_lines):
        host = hosts(prepare)
        ids = [change["id"] for change in host.plan()["changes"]]
        txid = host.apply()
        assert host.record(txid)["change_ids"] == sorted(ids)
        ids += [change["id"] for change in host.plan("rollback", txid)["changes"]]
        assert txn.in_operation_class(NAME, ids)
        found.update(ids)
    assert found == set(IDS)


############
# Refusals #
############


def _link_above(host):
    """/usr/local of an image-based Fedora"""
    os.rename(host.path("/usr/local"), host.path("/var/usrlocal"))
    host.build.symlink("/usr/local", "/var/usrlocal")


DIRECTORIES = (
    "/usr/local/lib/tmpfiles.d and what is above it must be directories, no links, that only root "
    "can change. Repair that, then run the command again. A computer where one of them is a link "
    "by design, such as an image-based Fedora, is not supported yet."
)
RESTART = "Restart the computer, which sets up /dev/shm again."
UNREADABLE = (
    "shm-unreadable",
    "/dev/shm/looking-glass cannot be examined: Input/output error",
    RESTART,
)
LOOK = "Look at the file, and move it away if it is not needed."
LINK = "%s is not safe to use: it is a symlink or not a directory."
REFUSALS = [
    (
        "container",
        lambda host: host.build.container_marker("/run/.containerenv"),
        "bluevm-host is running inside a container (/run/.containerenv).",
        "Run it on the host.",
    ),
    ("unsafe-path", _link_above, LINK % "/usr/local", DIRECTORIES),
    (
        "unsafe-path",
        lambda host: host.build.write(DIR, "a file"),
        LINK % DIR,
        DIRECTORIES,
    ),
    (
        "unsafe-path",
        lambda host: host.build.mkdir(DIR, 0o775),
        DIR + " is not safe to use: its group can write to it.",
        DIRECTORIES,
    ),
    (
        "unsafe-path",
        lambda host: host.build.mkdir(DIR, 0o1777),
        DIR + " is not safe to use: its group can write to it.",
        DIRECTORIES,
    ),
    (
        "unsafe-path",
        lambda host: host.build.remove("/usr/local/lib"),
        "/usr/local/lib does not exist.",
        "Create it with 'sudo mkdir /usr/local/lib && sudo restorecon /usr/local/lib'.",
    ),
    (
        "unsafe-path",
        lambda host: os.chmod(host.path("/dev/shm"), 0o777),
        "/dev/shm is not safe to use: every user can remove the files of others there.",
        RESTART,
    ),
    (
        "unsafe-path",
        lambda host: os.chmod(host.path("/dev"), 0o777),
        "/dev is not safe to use: its group can write to it.",
        RESTART,
    ),
    (
        "unsafe-path",
        lambda host: host.build.remove("/dev/shm"),
        "/dev/shm does not exist.",
        RESTART,
    ),
    (
        "no-qemu-user",
        lambda host: host.env.nss.names.clear(),
        "The user qemu does not exist: QEMU is not installed.",
        "Run 'bluevm-host check': its result about the libvirt service names the packages.",
    ),
    (
        "no-wheel-group",
        lambda host: host.env.nss.groups.pop("wheel"),
        "The group wheel of the administrators does not exist. A computer without it is not "
        "supported yet.",
        None,
    ),
    (
        "no-selinux",
        lambda host: host.build.selinux("disabled"),
        "SELinux is switched off, so the file cannot get its label. A computer without SELinux is "
        "not supported yet.",
        None,
    ),
    (
        "foreign-file",
        lambda host: host.build.write(CONF, TEXT.split(b"\n", 2)[2]),
        CONF + " was not written by bluevm-host.",
        LOOK,
    ),
    (
        "foreign-file",
        lambda host: host.build.symlink(CONF, "/usr/lib/tmpfiles.d/x11.conf"),
        CONF + " is not a regular file.",
        LOOK,
    ),
    (
        "other-tmpfiles-entry",
        lambda host: host.build.write(
            "/usr/lib/tmpfiles.d/10-looking-glass.conf",
            "# From a guide\n\nf\t/dev/shm/looking-glass 0660 user kvm -  \n",
        ),
        "Another line for systemd is about /dev/shm/looking-glass too: "
        "/usr/lib/tmpfiles.d/10-looking-glass.conf, line 3: "
        '"f\\x09/dev/shm/looking-glass 0660 user kvm -"',
        "Remove this line first, then run the command again.",
    ),
    (
        "other-tmpfiles-entry",
        lambda host: host.build.write("/etc/tmpfiles.d/bluevm-looking-glass.conf", ""),
        "systemd would read /etc/tmpfiles.d/bluevm-looking-glass.conf instead of %s, which has "
        "the same name." % CONF,
        "Remove /etc/tmpfiles.d/bluevm-looking-glass.conf first, then run the command again.",
    ),
    (
        "other-tmpfiles-entry",
        lambda host: host.build.symlink("/run/tmpfiles.d/bluevm-looking-glass.conf", "/dev/null"),
        "systemd would read /run/tmpfiles.d/bluevm-looking-glass.conf instead of %s, which has "
        "the same name." % CONF,
        "Remove /run/tmpfiles.d/bluevm-looking-glass.conf first, then run the command again.",
    ),
    (
        "no-systemd-tmpfiles",
        lambda host: host.build.remove(TOOL),
        "systemd-tmpfiles is missing, or it is not a file in /usr/bin or /usr/sbin that only root "
        "can change.",
        "Run 'sudo dnf reinstall systemd', then run the command again.",
    ),
    (
        "no-systemd-tmpfiles",
        lambda host: os.chmod(host.path(TOOL), 0o775),
        "systemd-tmpfiles is missing, or it is not a file in /usr/bin or /usr/sbin that only root "
        "can change.",
        "Run 'sudo dnf reinstall systemd', then run the command again.",
    ),
] + [
    (
        "not-a-file",
        make,
        "/dev/shm/looking-glass is not a regular file.",
        "Restart the computer, which empties /dev/shm. If it comes back, find the program that "
        "makes it.",
    )
    for make in (
        lambda host: host.build.mkdir(SHM),
        lambda host: host.build.symlink(SHM, "/etc/passwd"),
        lambda host: host.build.symlink(SHM, "/dev/shm/other"),
        lambda host: os.mkfifo(host.path(SHM)),
    )
]


@pytest.mark.parametrize(
    ("code", "prepare", "message", "advice"),
    REFUSALS,
    ids=["%s-%d" % (case[0], number) for number, case in enumerate(REFUSALS)],
)
def test_bluevm_lgsetup_refusal_table(hosts, code, prepare, message, advice):
    # Before anything is changed, and without root too
    host = hosts(prepare)
    start = host.tree()
    for each in host.both():
        assert _refusals(each.plan(wanted=REFUSED)) == [(code, message, advice)]
        out = each.run(NAME, "--dry-run", wanted=REFUSED)
        assert message in out
    host.run(*RUN, wanted=REFUSED)
    assert host.tree() == start
    assert fakes.txid_dirs(host.env.root) == []
    assert host.calls() == []
    texts = "%s %s" % (message, advice)
    for word in ("permissive", "setenforce", "setsebool", "chcon", "semanage", "chmod"):
        assert word not in texts


def test_bluevm_lgsetup_refused_directories(hosts):
    # Each of the two gets its refusal, and what is wrong above both only one
    host = hosts(lambda host: host.build.mkdir(DIR, 0o775))
    os.chmod(host.path("/dev/shm"), 0o777)
    host.build.write(CONF, "f %s 0666 root root\n" % SHM)
    for each in host.both():
        assert _refusals(each.plan(wanted=REFUSED)) == [
            (
                "unsafe-path",
                DIR + " is not safe to use: its group can write to it.",
                DIRECTORIES,
            ),
            (
                "unsafe-path",
                "/dev/shm is not safe to use: every user can remove the files of others there.",
                RESTART,
            ),
        ]
    both = hosts().both()
    os.chmod(both[0].env.root, 0o775)
    for each in both:
        refusals = _refusals(each.plan(wanted=REFUSED))
        assert [refusal for refusal in refusals if refusal[0] == "unsafe-path"] == [
            ("unsafe-path", "/ is not safe to use: its group can write to it.", DIRECTORIES)
        ]


def test_bluevm_lgsetup_closed_shm(hosts):
    # Only root can open /dev/shm: that is no reason to refuse, and no error
    host = hosts()
    root, user = host.both()
    _deny(user, ("/dev/shm", hostfs.DENY_LINK))
    plan = user.plan()
    assert plan["notes"][2:] == ["Needs root to check: the directory /dev/shm."]
    assert not plan["complete_view"]
    assert plan["digest"] == root.plan()["digest"]
    # Root does not go on with a directory that it could not check
    _deny(root, ("/dev/shm", hostfs.DENY_LINK))
    start = host.tree()
    code, _out, err = fakes.run_cli(root.env, RUN)
    assert (code, "Permission denied: '/dev/shm'" in err) == (hostcli.EXIT_ERROR, True)
    assert host.tree() == start


def test_bluevm_lgsetup_closed_lines(hosts, monkeypatch):
    # A normal user cannot read the lines, and root can go on
    host = hosts(_with_dir)
    root, user = host.both()
    _deny(user, (DIR, hostfs.DENY_DIR))
    plan = user.plan()
    assert plan["notes"][2:] == [
        "Needs root to check: the directory %s." % DIR,
        "Needs root to check: the lines for systemd in %s, %s." % (DIR, CONF),
    ]
    assert not plan["complete_view"]
    root.run(*RUN, "--expect-plan", plan["digest"])
    # The lines of blueVM with a wrong mode: root sees that, so it asks again
    os.chmod(host.path(CONF), 0o600)
    _deny(user, (CONF, hostfs.DENY_FILE))
    plan = user.plan()
    assert plan["notes"][2:] == ["Needs root to check: the lines for systemd in %s." % CONF]
    assert not plan["complete_view"]
    root.run(*RUN, "--expect-plan", plan["digest"], wanted=hostcli.EXIT_PLAN_CHANGED)
    root.run(*RUN)
    assert (host.read(CONF), host.mode(CONF)) == (TEXT, 0o644)

    # Nobody else can look for root, and root cannot help with a bad disk
    def failing(_path):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    _deny(root, (CONF, hostfs.DENY_FILE))
    _deny(user)
    monkeypatch.setattr(user.env.hostfs, "read_bytes", failing)
    for each in (root, user):
        [(code, message, advice)] = _refusals(each.plan(wanted=REFUSED))
        assert (code, advice) == ("foreign-file", LOOK)
        assert message.startswith(CONF + " cannot be read: ")


def test_bluevm_lgsetup_refused_in_use(hosts):
    # Only root can see it. The program is never harmed, nor its picture.
    host = hosts(_qemus_file)
    host.open()
    host.open(pid=5000, comm="looking-glass-\x1b[c")
    host.open("/dev/shm/other", pid=6000)
    # A program that kept a file whose name is gone does not count
    host.open(SHM + " (deleted)", pid=7000)
    root, user = host.both()
    assert user.plan()["notes"][-1] == ROOT_OPEN
    for each in (root.plan(wanted=REFUSED), root.json(*RUN, wanted=REFUSED)["plan"]):
        [refusal] = each["refusals"]
        assert (refusal["code"], refusal["message"], refusal["advice"]) == (
            "shm-in-use",
            "/dev/shm/looking-glass is in use: qemu-system-x86 (pid 4242), "
            "looking-glass-\\x1b[c (pid 5000).",
            "Shut down the VM and close the VM screen, then run the command again.",
        )
    assert host.read(SHM) == MARKER * 100
    # The lines alone can be written while a VM uses a prepared file
    host = hosts(lambda host: host.shm.put(MARKER, 0o660, label=LABEL))
    host.open()
    host.run(*RUN)
    assert (host.read(CONF), host.read(SHM)) == (TEXT, MARKER)


def test_bluevm_lgsetup_refused_several(hosts):
    # The user sees everything at once; what is wrong with a file that need
    # not be made again does not matter
    def prepare(host):
        host.build.container_marker("/run/.containerenv")
        host.build.selinux("disabled")
        host.build.write(CONF, "f %s 0666 root root\n" % SHM)
        host.build.write("/etc/tmpfiles.d/lg.conf", "f %s 0666 root root\n" % SHM)
        host.build.mkdir(SHM)
        host.build.remove(TOOL)

    for each, unknown in zip(hosts(prepare).both(), ([], [ROOT_OPEN])):
        plan = each.plan(wanted=REFUSED)
        assert _codes(plan) == [
            "container",
            "no-selinux",
            "foreign-file",
            "other-tmpfiles-entry",
            "not-a-file",
            "no-systemd-tmpfiles",
        ]
        assert (plan["notes"], plan["complete_view"]) == (unknown, not unknown)
    host = hosts(lambda host: host.shm.put(b"", 0o660, label=LABEL))
    host.build.remove(TOOL)
    host.run(*RUN)
    assert host.read(CONF) == TEXT


def test_bluevm_lgsetup_refused_unreadable(hosts, monkeypatch):
    # "Cannot tell" is not "missing"
    host = hosts(_qemus_file)
    _unreadable(host, monkeypatch)
    assert _refusals(host.plan(wanted=REFUSED)) == [UNREADABLE]


def test_bluevm_lgsetup_refused_foreign_shm(hosts, monkeypatch):
    # A /dev/shm of another account: its owner could take any name away
    host = hosts()
    inode = os.lstat(host.path("/dev/shm")).st_ino
    real = os.fstat

    def foreign(fd):
        st = real(fd)
        if st.st_ino != inode:
            return st
        values = list(st[:10])
        values[stat.ST_UID] = 1234
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", foreign)
    message = "/dev/shm is not safe to use: it belongs to user 1234."
    assert _refusals(host.plan(wanted=REFUSED)) == [("unsafe-path", message, RESTART)]


def test_bluevm_lgsetup_refused_no_restorecon(hosts):
    # The engine's rule for every file that gets a label
    host = hosts(lambda host: host.build.remove("/usr/bin/restorecon"))
    assert _codes(host.plan(wanted=REFUSED)) == ["no-restorecon"]
    # systemd labels the shared memory file itself
    host = hosts()
    txid = host.apply()
    host.build.remove(SHM)
    host.build.remove("/usr/bin/restorecon")
    second = host.apply()
    assert host.prepared()
    host.undo(second)
    # The removal of the lines needs no label
    host.undo(txid)


def _other(name, text):
    """For Hosts: a file for systemd with ``text``"""
    return lambda host: host.build.write(name, text)


@pytest.mark.parametrize(
    ("line", "wanted"),
    [
        # The path itself, with every kind of line
        ("f /dev/shm/looking-glass 0660 user kvm -", True),
        ("f+! /dev/shm/looking-glass", True),
        ("r /dev/shm/looking-glass", True),
        ("  z\t/dev/shm/looking-glass 0600", True),
        ("d /dev/shm//looking-glass", True),
        ("d /dev/shm/looking-glass/", True),
        ("d /dev/./shm/looking-glass", True),
        ('f "/dev/shm/looking-glass" 0660', True),
        ("f '/dev/shm/looking-glass' 0660", True),
        ("f /dev/shm/looking\\x2dglass", True),
        ("f /dev/shm/looking\\X2dglass", False),
        ("w /dev/shm/looking-glass - - - - it's", True),
        # Patterns
        ("z /dev/shm/*", True),
        ("z /dev/shm/looking*", True),
        ("z /dev/shm/looking?glass", True),
        ("z /dev/shm/[l]ooking-glass", True),
        ("z /dev/shm/[!a]ooking-glass", True),
        ("z /dev/shm/[^a]ooking-glass", True),
        ("z /dev/shm/[^l]ooking-glass", False),
        ("z /*/*/*", True),
        ("z /dev/*", False),
        ("z /dev/shm/{looking-glass,other}", True),
        ("z /dev/{a,shm}/looking-{x,glass}", True),
        ("z /dev/{a,b}/looking-glass", False),
        ("z /dev/shm/looking-glass?", False),
        ("z /dev/shm/Looking-glass", False),
        # What changes everything below a directory
        ("Z /dev/shm", True),
        ("Z /dev/shm/ 0700", True),
        ("Z! /dev", True),
        ("Z /", True),
        ("Z /dev/sh*", True),
        ("T /dev/shm - - - - user.a=b", True),
        ("H /dev/shm - - - - +C", True),
        ("A+ /dev/shm - - - - u:user:rw", True),
        ("K+ /dev/shm - - - - cap_chown=ep", True),
        ("Z /dev/shm/looking-glass", True),
        ("Z /dev/shm/looking-glass/below", False),
        ("Z /dev/shm2", False),
        ("Z /run", False),
        # What only makes or cleans the directory
        ("d /dev/shm 1777 root root", False),
        ("z /dev/shm", False),
        ("a /dev/shm - - - - u:user:rw", False),
        ("t /dev/shm - - - - user.a=b", False),
        ("h /dev/shm - - - - +C", False),
        ("k /dev/shm - - - - cap_chown=ep", False),
        ("e /dev/shm - - - 10d", False),
        # No line about it
        ("# f /dev/shm/looking-glass 0660 user kvm -", False),
        ("  # f /dev/shm/looking-glass", False),
        ("#f /dev/shm/looking-glass 0660 user kvm -", False),
        ("", False),
        ("f", False),
        ("''", False),
        ("'' /dev/shm/looking-glass", True),
        ("f /dev/shm/looking-glass2 0660", False),
        ("f /run/looking-glass 0660", False),
        ("f looking-glass", False),
        ("L /run/lg - - - - /dev/shm/looking-glass", False),
    ],
)
def test_bluevm_lgsetup_other_tmpfiles_entry_wildcard(hosts, line, wanted):
    # systemd takes the line of the first file name, and a wildcard counts in
    # every file, so none of these lines may be there
    host = hosts(_other("/usr/lib/tmpfiles.d/zz.conf", "# one\n%s\n" % line))
    found = lgsetup.OtherLines(host.env.hostfs)
    place = ("/usr/lib/tmpfiles.d/zz.conf", 2, line.strip())
    assert found.lines == ([place] if wanted else [])
    assert (found.replacing, found.unreadable) == (None, [])


def test_bluevm_lgsetup_other_tmpfiles_entry_files(hosts):
    # The files that systemd reads: all names with .conf of the four
    # directories, of several with one name only the first
    line = "f /dev/shm/looking-glass 0600 user user -\n"

    def prepare(host):
        for path, text in (
            ("/usr/lib/tmpfiles.d/a.conf", line),
            ("/usr/lib/tmpfiles.d/b.conf", line),
            ("/etc/tmpfiles.d/b.conf", "# nothing\n"),
            ("/run/tmpfiles.d/c.conf", "\n" + line),
            ("/usr/local/lib/tmpfiles.d/d.conf", line * 2),
            ("/usr/lib/tmpfiles.d/.hidden.conf", line),
            ("/usr/lib/tmpfiles.d/e.conf.rpmsave", line),
            ("/usr/lib/tmpfiles.d/bluevm-looking-glass.conf", line),
            ("/etc/lg-line", line),
            ("/var/tmpfiles.d/f.conf", line),
        ):
            host.build.write(path, text)
        host.build.symlink("/etc/tmpfiles.d/g.conf", "/etc/lg-line")
        host.build.symlink("/etc/tmpfiles.d/h.conf", "/dev/null")
        host.build.write("/etc/tmpfiles.d/i.conf", b"\xff\xfe\n" + line.encode())

    host = hosts(prepare)
    found = lgsetup.OtherLines(host.env.hostfs)
    assert [(path, number) for path, number, _line in found.lines] == [
        ("/usr/lib/tmpfiles.d/a.conf", 1),
        ("/run/tmpfiles.d/c.conf", 2),
        ("/usr/local/lib/tmpfiles.d/d.conf", 1),
        ("/usr/local/lib/tmpfiles.d/d.conf", 2),
        ("/etc/tmpfiles.d/g.conf", 1),
        ("/etc/tmpfiles.d/i.conf", 2),
    ]
    # A file of the same name in /usr/lib is the one that ours replaces
    assert (found.replacing, found.unreadable) == (None, [])
    plan = host.plan(wanted=REFUSED)
    assert _codes(plan) == ["other-tmpfiles-entry"] * 6
    # blueVM's own file is no other one
    host = hosts()
    host.run(*RUN)
    assert lgsetup.OtherLines(host.env.hostfs).lines == []
    assert _satisfied(host.plan())


def test_bluevm_lgsetup_other_tmpfiles_entry_text(hosts):
    # What another program wrote there is shown, short and without control
    # characters
    line = "f /dev/shm/looking-glass 0660 user kvm - \x1b[31m" + "x" * 300
    host = hosts(_other("/usr/lib/tmpfiles.d/evil\x1b.conf", line))
    [refusal] = host.plan(wanted=REFUSED)["refusals"]
    assert "\\x1b[31mxxx" in refusal["message"]
    assert "x" * 200 not in refusal["message"]
    text = host.run(NAME, "--dry-run", wanted=REFUSED)
    assert "\x1b" not in text


def test_bluevm_lgsetup_other_tmpfiles_entry_unreadable(hosts):
    # A normal user cannot read every file, not even on every Fedora 45:
    # said, and not in the digest
    audit = "/usr/lib/tmpfiles.d/audit.conf"
    host = hosts(_other(audit, "d /run/secret\n"))
    host.build.symlink("/etc/tmpfiles.d/link.conf", "/srv/closed/link.conf")
    host.build.write("/srv/closed/link.conf", "d /run/secret\n")
    host.build.mkdir("/run/tmpfiles.d")
    root, user = host.both()
    denied = [
        (audit, hostfs.DENY_FILE),
        ("/run/tmpfiles.d", hostfs.DENY_DIR),
        ("/srv/closed", hostfs.DENY_DIR),
    ]
    places = "/run/tmpfiles.d, %s, /etc/tmpfiles.d/link.conf" % audit
    _deny(user, *denied)
    plan = user.plan()
    assert plan["notes"][2:] == ["Needs root to check: the lines for systemd in %s." % places]
    assert not plan["complete_view"]
    assert plan["digest"] == root.plan()["digest"]
    assert root.plan()["complete_view"]
    # Nobody else can look for root, say on a damaged disk
    _deny(root, *denied)
    unread = "The lines for systemd in %s cannot be read and were not checked." % places
    plan = root.plan()
    assert (plan["notes"][2:], plan["complete_view"]) == ([unread], False)
    root.run(*RUN)
    assert root.run(*RUN) == "Nothing to do.\n" + unread + "\n"


@pytest.mark.parametrize(
    "make",
    [
        lambda host, path: host.build.mkdir(path),
        lambda host, path: host.build.symlink(path, "/etc/tmpfiles.d"),
        lambda host, path: host.build.symlink(path, "/etc/missing"),
        lambda host, path: (host.build.mkdir(os.path.dirname(path)), os.mkfifo(host.path(path))),
    ],
)
def test_bluevm_lgsetup_other_tmpfiles_entry_no_file(hosts, make):
    # systemd passes over a name that leads to no file. It does not hide a
    # file in a later directory, not even that of blueVM, and nobody has to
    # read it.
    host = hosts(lambda host: make(host, "/etc/tmpfiles.d/x.conf"))
    make(host, "/run/tmpfiles.d/bluevm-looking-glass.conf")
    for each in host.both():
        plan = each.plan()
        assert (plan["notes"], plan["complete_view"]) == ([ADMINISTRATORS, NO_RESTART], True)
    host.build.write("/usr/lib/tmpfiles.d/x.conf", "f %s 0600 user user -\n" % SHM)
    [refusal] = host.plan(wanted=REFUSED)["refusals"]
    assert "/usr/lib/tmpfiles.d/x.conf, line 1" in refusal["message"]


def test_bluevm_lgsetup_other_tmpfiles_entry_masked(hosts, monkeypatch):
    # A link to the real /dev/null hides the file in a later directory
    host = hosts(_other("/usr/lib/tmpfiles.d/x.conf", "f %s 0600 user user -\n" % SHM))
    host.build.symlink("/etc/tmpfiles.d/x.conf", "/dev/null")
    real = host.env.hostfs.lstat

    def lstat(path):
        st = real(path)
        if path != "/dev/null":
            return st
        return os.stat_result((stat.S_IFCHR | 0o666, *st[1:]))

    monkeypatch.setattr(host.env.hostfs, "lstat", lstat)
    found = lgsetup.OtherLines(host.env.hostfs)
    assert (found.lines, found.replacing, found.unreadable) == ([], None, [])


##############
# The change #
##############


def _spy(monkeypatch):
    """
    The list of everything that opens the shared memory file that is there,
    from now on; what makes a new one has O_EXCL
    """
    seen = []

    def concerned(path):
        return isinstance(path, (str, bytes, os.PathLike)) and (
            os.path.basename(os.fsdecode(path)) == "looking-glass"
        )

    real_open, real_os_open = builtins.open, os.open

    def os_open(path, flags, *args, **kwargs):
        if concerned(path) and not flags & os.O_EXCL:
            seen.append("os.open")
        return real_os_open(path, flags, *args, **kwargs)

    def python_open(path, *args, **kwargs):
        if concerned(path):
            seen.append("open")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(builtins, "open", python_open)
    for name in ("state", "read", "copy_out", "atomic_copy_in", "atomic_write", "remove"):

        def method(self, path, *args, _name=name, _real=getattr(hostwrite.HostWriter, name), **kw):
            if concerned(path):
                seen.append(_name)
            return _real(self, path, *args, **kw)

        monkeypatch.setattr(hostwrite.HostWriter, name, method)
    return seen


def test_bluevm_lgsetup_never_reads_the_file(hosts, monkeypatch):
    # It can hold pictures of the Windows desktop
    prepared = (_qemus_file, _upgraded, _lines_only, _without_lines)
    host, failing, kept, ready = map(hosts, prepared)
    root, user = host.both()
    seen = _spy(monkeypatch)
    with open(host.path(SHM), "rb"):
        assert seen == ["open"]
    seen.clear()
    user.run(NAME, "--dry-run")
    txid = root.apply()
    for argv in (("history", txid), ("rollback", txid, "--abandon", "--dry-run")):
        root.run(*argv)
    root.run("rollback", txid, "--dry-run")
    root.undo(txid)
    # The other ways out: a failure, and a file that stays
    failing.env.faults = fakes.FaultPlan().at("create", path=SHM)
    failing.fail()
    txid = kept.apply()
    kept.open()
    kept.undo(txid)
    assert os.path.exists(kept.path(SHM))
    ready.undo(ready.apply())
    assert seen == []


def test_bluevm_lgsetup_no_content_in_backups(hosts, tmp_path):
    log_path = str(tmp_path / "bluevm-host.log")
    host = hosts(_upgraded, log_path=log_path)
    # The backup is that of the lines
    assert host.plan()["backup_bytes"] == len(OLDER)
    txid = host.apply()
    out = host.run("history", txid) + host.run("rollback", txid, "--dry-run")
    host.undo(txid)
    with open(log_path, encoding="utf-8") as f:
        log = f.read()
    assert "Made " + SHM in log
    assert MARKER.decode() not in log + out
    names = []
    for directory, _dirs, files in os.walk(host.path("/var/lib/bluevm")):
        for name in files:
            with open(os.path.join(directory, name), "rb") as f:
                assert MARKER not in f.read(), name
            names.append(name)
    assert sorted(names) == ["0-0.bin", "apply.log", "journal.json", "record.json", "undo.log"]


def test_bluevm_lgsetup_new_inode(hosts):
    # A process that kept the old file open does not see the new one, and
    # what it writes is not in the picture of the VM
    host = hosts(lambda host: host.shm.put(MARKER, 0o666))
    os.link(host.path(SHM), host.path("/dev/shm/second-name"))
    with open(host.path(SHM), "r+b") as old:
        inode = os.fstat(old.fileno()).st_ino
        host.run(*RUN)
        old.write(b"FORGED")
        old.flush()
        assert host.prepared()
        assert host.inode() != inode
        # The old file is still what it was, without this name
        assert os.fstat(old.fileno()).st_nlink == 1
    assert host.read("/dev/shm/second-name") == b"FORGED" + MARKER[6:]
    assert host.mode("/dev/shm/second-name") == 0o666
    assert host.read("/dev/shm/other") == b"of another program"


def test_bluevm_lgsetup_argv_exact(hosts):
    host = hosts(_qemus_file)
    txid = host.apply()
    assert host.calls() == [[TOOL, "--create", CONF]]
    # systemd sets the label of the shared memory file, restorecon never
    paths = {word for argv in host.calls("restorecon") for word in argv if word.startswith("/")}
    assert {DIR, CONF} < paths
    assert not [path for path in paths if path.startswith("/dev")]
    log = host.read(txn.TxStore.txdir(txid) + "/logs/apply.log").decode()
    assert "%s --create %s" % (TOOL, CONF) in log
    host.undo(txid)
    assert len(host.calls()) == 1


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (" qemu ", " nosuchuser ", "Failed to resolve user 'nosuchuser': Unknown user"),
        (" wheel ", " nosuchgroup ", "Failed to resolve group 'nosuchgroup': Unknown group"),
        (" 0660 ", " 09 ", "Invalid mode '09'."),
        # The good lines make the right file all the same
        ("\nf ", "\ngarbage\nf ", "Syntax error."),
    ],
)
@pytest.mark.parametrize("prepare", [None, _older])
def test_bluevm_lgsetup_tool_exit_65_undoes(hosts, monkeypatch, prepare, old, new, error):
    # A mistake in the lines shows now, not after the next restart
    _text(monkeypatch, old, new)
    host = hosts(prepare)
    start = host.tree()
    messages = host.fail()
    assert messages[0].startswith("The change failed: ")
    assert "systemd-tmpfiles" in messages[0]
    assert "%s:5: %s" % (CONF, error) in messages[0]
    assert messages[1] == "The previous state was restored."
    assert host.tree() == start
    # An earlier version's file is prepared again from the lines of then
    assert messages[2:] == ([GONE] if prepare is not None else [])


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (
            "svirt_image_t",
            "nosuchtype_t",
            "Failed to set extended attribute security.selinux="
            "system_u:object_r:nosuchtype_t:s0 on '%s': Invalid argument" % SHM,
        ),
        ("svirt_image_t", "tmpfs_t", "mode 0660, SELinux label system_u:object_r:tmpfs_t:s0."),
        (
            TEXT.decode().splitlines()[-1],
            "",
            "mode 0660, SELinux label " + fakes.SharedMemory.LABEL,
        ),
        (" 0660 ", " 0600 ", "mode 0600, SELinux label " + LABEL),
        (TEXT.decode().splitlines()[-2], "", "mode 0600, SELinux label " + LABEL),
    ],
)
def test_bluevm_lgsetup_wrong_label_undoes(hosts, monkeypatch, old, new, error):
    # An exit status of 0 does not say that the file is as it should be
    _text(monkeypatch, old, new)
    host = hosts()
    start = host.tree()
    messages = host.fail()
    if "Failed to set" not in error:
        ids = (os.getuid(), os.getgid())
        error = NOT_PREPARED + "owner %d, group %d, " % ids + error
    assert error in messages[0]
    assert messages[1:] == ["The previous state was restored."]
    assert host.tree() == start


# Of a file as the lines want it
MINE = "owner %d, group %d, mode 0660, SELinux label %s." % (os.getuid(), os.getgid(), LABEL)


def _swap(host):
    """Another file, exactly as the lines want it"""
    local = host.path(SHM)
    with open(local + ".new", "wb"):
        pass
    os.chmod(local + ".new", 0o660)
    os.rename(local + ".new", local)
    host.shm.set(label=LABEL)


def _replace_by_directory(host):
    # Both exist for a moment. A directory that is made after the file is gone
    # can get its inode number, for example on ext4, and then it does not look
    # like another file. /dev/shm is a tmpfs, which never uses a number again.
    host.build.mkdir(SHM + ".new")
    host.build.remove(SHM)
    os.rename(host.path(SHM + ".new"), host.path(SHM))


@pytest.mark.parametrize(
    ("disturb", "error"),
    [
        (_swap, SHM + " was changed by another program."),
        (_replace_by_directory, SHM + " was changed by another program."),
        (lambda host: host.build.remove(SHM), NOT_PREPARED + "absent."),
        (
            lambda host: os.link(host.path(SHM), host.path("/dev/shm/second-name")),
            LABEL + ", 2 names.",
        ),
        (lambda host: host.shm.set(acl="an ACL"), LABEL + ", an access control list."),
        (lambda host: host.shm.grow(4096), LABEL + ", 4096 B."),
        (lambda host: os.chmod(host.path(SHM), 0o666), "mode 0666, SELinux label " + LABEL),
        # Another owner: the test cannot give a file to somebody else
        (lambda host: host.env.nss.names.update(qemu=(1, 1)), MINE),
        (lambda host: host.env.nss.groups.update(wheel=(1, [])), MINE),
    ],
)
def test_bluevm_lgsetup_checks_the_result(hosts, monkeypatch, disturb, error):
    # Everybody may work in /dev/shm while the command runs
    host = hosts()
    _after_tmpfiles(monkeypatch, lambda: disturb(host))
    messages = host.fail()
    assert messages[0].startswith("The change failed: ")
    assert error in messages[0]
    if disturb is _replace_by_directory:
        assert messages[2:] == [SHM + " is not a regular file. It is left as it is."]
        host.build.remove(SHM)
    host.build.remove("/dev/shm/second-name")
    assert host.tree() == hosts().tree()


def test_bluevm_lgsetup_vm_starts_meanwhile(hosts, monkeypatch):
    # A VM that starts right after the change gives the file its size. That
    # is no reason to undo, and another change is one.
    real = lgsetup.SharedMemoryStep.verify_applied

    def started(step, env):
        host.shm.grow(4096)
        return real(step, env)

    monkeypatch.setattr(lgsetup.SharedMemoryStep, "verify_applied", started)
    host = hosts()
    host.run(*RUN)
    assert host.facts().size == 4096

    def changed(step, env):
        os.chmod(host.path(SHM), 0o666)
        return real(step, env)

    monkeypatch.setattr(lgsetup.SharedMemoryStep, "verify_applied", changed)
    host = hosts()
    assert "mode 0666" in host.fail()[0]
    assert host.tree() == hosts().tree()


def _lines_only(host):
    """blueVM's lines are there, but the file is one that QEMU made"""
    host.build.write(CONF, TEXT)
    _qemus_file(host)


@pytest.mark.parametrize(
    ("disturb", "error"),
    [
        (
            lambda host: host.build.remove(TOOL),
            "systemd-tmpfiles is missing, or it is not a file in /usr/bin or /usr/sbin that only "
            "root can change.",
        ),
        (
            lambda host: host.build.write(CONF, TEXT + b"# another line\n"),
            CONF + " was changed by another program.",
        ),
        (
            lambda host: os.chmod(host.path(CONF), 0o666),
            CONF + " was changed by another program.",
        ),
        (
            lambda host: os.chmod(host.path(DIR), 0o777),
            CONF + " was changed by another program.",
        ),
        (
            lambda host: os.chmod(host.path("/dev/shm"), 0o777),
            "/dev/shm is not safe to use: every user can remove the files of others there.",
        ),
        (_replace_by_directory, SHM + " is not safe to use: it is not a regular file."),
        (
            lambda host: (host.build.remove(SHM), host.build.symlink(SHM, "/dev/shm/other")),
            SHM + " is not safe to use: it is not a regular file.",
        ),
    ],
)
def test_bluevm_lgsetup_refused_late(hosts, monkeypatch, disturb, error):
    # What the plan saw is not there any more. Then the step changes nothing
    # and leaves no open record, which would block every other change.
    host = hosts(_lines_only)
    real = lgsetup.SharedMemoryStep.snapshot

    def snapshot(step, env, txdir):
        real(step, env, txdir)
        disturb(host)

    monkeypatch.setattr(lgsetup.SharedMemoryStep, "snapshot", snapshot)
    assert _changes(host.plan()) == [(SHM_ID, "ensure")]
    result = host.json(*RUN, wanted=RESTORED)["result"]
    assert result["messages"] == [
        "The change failed: " + error,
        "The previous state was restored.",
    ]
    [step] = host.record(result["txid"])["steps"]
    assert (step["status"], step["untouched"]) == ("failed", True)
    assert host.calls() == []
    # Nothing was removed, neither here nor by the undo
    if os.path.isfile(host.path(SHM)) and not os.path.islink(host.path(SHM)):
        assert host.read(SHM) == MARKER * 100
    else:
        assert "not a regular file" in error
    assert host.read("/dev/shm/other") == b"of another program"


def test_bluevm_lgsetup_refused_late_with_a_prepared_file(hosts, monkeypatch):
    # The update of a package has run the new lines meanwhile. The step has
    # done nothing all the same: its undo would fail where it was refused.
    host = hosts()
    real = lgsetup.SharedMemoryStep.snapshot

    def snapshot(step, env, txdir):
        real(step, env, txdir)
        host.shm.put(mode=0o660, label=LABEL)
        os.chmod(host.path("/dev/shm"), 0o777)

    monkeypatch.setattr(lgsetup.SharedMemoryStep, "snapshot", snapshot)
    assert host.fail()[1:] == ["The previous state was restored."]
    assert not os.path.exists(host.path(DIR))
    assert host.prepared()


def test_bluevm_lgsetup_refused_late_unreadable(hosts, monkeypatch):
    # The step does not take what it cannot examine for a missing file
    host = hosts(_lines_only)
    start = host.tree()
    real = lgsetup.SharedMemoryStep.snapshot
    with monkeypatch.context() as patch:

        def snapshot(step, env, txdir):
            _unreadable(host, patch)
            real(step, env, txdir)

        patch.setattr(lgsetup.SharedMemoryStep, "snapshot", snapshot)
        assert host.fail() == [
            "The change failed: " + UNREADABLE[1],
            "The previous state was restored.",
        ]
    assert host.tree() == start


def test_bluevm_lgsetup_foreign_lines_meanwhile(hosts, monkeypatch):
    # Another program writes a file with the name of ours after the plan
    host = hosts(_with_dir)
    real = txn.FileStep.snapshot
    foreign = b"d /run/other\n"

    def snapshot(step, env, txdir):
        host.build.write(CONF, foreign)
        real(step, env, txdir)

    monkeypatch.setattr(txn.FileStep, "snapshot", snapshot)
    assert host.fail()[0] == (
        "The change failed: %s was not written by bluevm-host; it is left as it is." % CONF
    )
    assert (host.read(CONF), host.read(SHM), host.calls()) == (foreign, None, [])


class Acting(fakes.FaultPlan):
    """Calls ``action`` once, right before the first ``point`` of the shared memory file"""

    def __init__(self, point, action):
        super().__init__()
        self.wanted = point
        self.action = action

    def hit(self, point, path, env):
        if (point, path) == (self.wanted, SHM) and self.action is not None:
            action, self.action = self.action, None
            action()
        super().hit(point, path, env)


@pytest.mark.parametrize("make", ["file", "link", "directory"])
def test_bluevm_lgsetup_name_taken_meanwhile(hosts, make):
    # Another user makes the file right after the old one went. It is not
    # used: root never prepares what somebody else has open.
    host = hosts(_qemus_file)
    local = host.path(SHM)

    def take():
        if make == "file":
            with open(local, "wb") as f:
                f.write(b"FORGED")
        elif make == "link":
            os.symlink(host.path("/dev/shm/target"), local)
        else:
            os.mkdir(local)

    host.env.faults = Acting("create", take)
    messages = host.fail()
    assert messages[0] == (
        "The change failed: Another program made %s at the same moment. Run the command again."
        % SHM
    )
    assert host.calls() == []
    assert not os.path.lexists(host.path("/dev/shm/target"))
    assert not os.path.exists(host.path(DIR))
    if make == "file":
        assert messages[2:] == [GONE]
        assert not os.path.lexists(local)
    else:
        assert messages[2:] == [SHM + " is not a regular file. It is left as it is.", GONE]
        assert os.path.lexists(local)


@pytest.mark.parametrize("point", ["open-parent", "unlink", "create"])
def test_bluevm_lgsetup_undo_after_a_fault(hosts, point):
    # Before the old file goes it is not touched, afterwards the user learns
    # that its content does not come back
    host = hosts(_qemus_file)
    start = host.tree()
    host.env.faults = fakes.FaultPlan().at(point, path=SHM)
    messages = host.fail()
    if point == "create":
        assert messages[2:] == [GONE]
        assert start.pop(SHM)
    else:
        assert messages[2:] == []
    assert host.tree() == start


#############################
# The methods of HostWriter #
#############################


def _writer(host):
    host.env.active_step = "a step"
    return host.env.writer


def _open_files():
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize("prepare", [None, _qemus_file])
def test_bluevm_lgsetup_writer(hosts, prepare):
    host = hosts(prepare)
    writer = _writer(host)
    count = _open_files()
    made = writer.make_shared_memory()
    st = os.lstat(host.path(SHM))
    assert made == (st.st_dev, st.st_ino)
    assert (stat.S_IMODE(st.st_mode), st.st_uid, st.st_size) == (0o600, os.getuid(), 0)
    # Always a new file
    with open(host.path(SHM), "rb"):
        assert writer.make_shared_memory() != made
    writer.remove_shared_memory()
    writer.remove_shared_memory()
    assert sorted(os.listdir(host.path("/dev/shm"))) == ["other"]
    assert _open_files() == count


def test_bluevm_lgsetup_writer_outside_a_step(hosts):
    host = hosts(_qemus_file)
    for method in (host.env.writer.make_shared_memory, host.env.writer.remove_shared_memory):
        with pytest.raises(hostrun.HostChangeOutsideStep):
            method()
    assert host.read(SHM) == MARKER * 100


@pytest.mark.parametrize(
    ("prepare", "path", "why"),
    [
        (lambda host: host.build.mkdir(SHM), SHM, "it is not a regular file."),
        (lambda host: host.build.symlink(SHM, "other"), SHM, "it is not a regular file."),
        (lambda host: host.build.symlink(SHM, "missing"), SHM, "it is not a regular file."),
        (lambda host: os.mkfifo(host.path(SHM)), SHM, "it is not a regular file."),
        (
            lambda host: os.chmod(host.path("/dev/shm"), 0o777),
            "/dev/shm",
            "every user can remove the files of others there.",
        ),
        (lambda host: os.chmod(host.path("/dev"), 0o775), "/dev", "its group can write to it."),
        (
            lambda host: (
                os.rename(host.path("/dev/shm"), host.path("/dev/real")),
                host.build.symlink("/dev/shm", "real"),
            ),
            "/dev/shm",
            "it is a symlink or not a directory.",
        ),
    ],
)
def test_bluevm_lgsetup_writer_refuses(hosts, prepare, path, why):
    # Nothing goes that is no regular file, and nothing at all in a
    # directory where another user could exchange it
    host = hosts(prepare)
    writer = _writer(host)
    start = host.tree()
    count = _open_files()
    for method in (writer.make_shared_memory, writer.remove_shared_memory):
        with pytest.raises(HostWriteError) as caught:
            method()
        assert (caught.value.reason, caught.value.hostpath) == ("unsafe-path", path)
        assert str(caught.value) == "%s is not safe to use: %s" % (path, why)
    assert host.tree() == start
    assert _open_files() == count


############
# The undo #
############


@pytest.mark.parametrize("prepare", [None, _with_dir])
def test_bluevm_lgsetup_rollback(hosts, prepare):
    host = hosts(prepare)
    start = host.tree()
    txid = host.apply()
    # A VM ran since: its size is no change by others
    host.shm.grow(4096)
    plan = host.plan("rollback", txid)
    made = [(DIR_ID, "remove")] if prepare is None else []
    assert _changes(plan) == [(CONF_ID, "remove"), *made, (SHM_ID, "remove")]
    assert plan["changes"][-1]["summary"] == "Remove " + SHM
    assert (plan["notes"], plan["warnings"], plan["reboot_required"]) == ([], [], False)
    assert host.undo(txid) == [txid + " was rolled back."]
    assert host.tree() == start
    out = host.run("rollback", txid, "--yes")
    assert out == "Nothing to do: %s is already rolled-back.\n" % txid
    # And again from the start
    host.run(*RUN)
    assert host.prepared()


def test_bluevm_lgsetup_rollback_of_a_replaced_file(hosts):
    # The earlier file does not come back; the user hears it before and after
    host = hosts(_qemus_file)
    start = host.tree()
    assert start.pop(SHM)
    txid = host.apply()
    assert host.plan("rollback", txid)["notes"] == [GONE]
    assert host.undo(txid) == [GONE, txid + " was rolled back."]
    assert host.tree() == start


def test_bluevm_lgsetup_rollback_without_the_file(hosts):
    host = hosts()
    start = host.tree()
    txid = host.apply()
    host.build.remove(SHM)
    [_file, _dir, change] = host.plan("rollback", txid)["changes"]
    assert (change["action"], change["summary"]) == ("ensure", "Already undone: " + SHM)
    host.undo(txid)
    assert host.tree() == start


def test_bluevm_lgsetup_rollback_while_in_use(hosts):
    # A running VM keeps its picture. That is no failure: the file goes at
    # the next restart, because the lines are gone.
    host = hosts(_qemus_file)
    txid = host.apply()
    host.shm.grow(4096)
    host.open()
    inode = host.inode()
    plan = host.plan("rollback", txid)
    assert _changes(plan) == [(CONF_ID, "remove"), (DIR_ID, "remove"), (SHM_ID, "ensure")]
    [change] = [each for each in plan["changes"] if each["id"] == SHM_ID]
    assert (change["summary"], change["params"]) == ("Keep " + SHM, {"undo": "keep"})
    assert plan["notes"] == [IN_USE + " " + DISAPPEARS, GONE]
    assert host.undo(txid) == [*plan["notes"], txid + " was rolled back."]
    assert (host.inode(), host.facts().size) == (inode, 4096)
    assert not os.path.exists(host.path(DIR))
    # The user changes his mind: only the lines are missing
    assert _changes(host.plan()) == [(DIR_ID, "create"), (CONF_ID, "create"), (SHM_ID, "ensure")]
    host.run(*RUN)
    assert host.inode() == inode


@pytest.mark.usefixtures("restarts")
@pytest.mark.parametrize("restart", [False, True])
def test_bluevm_lgsetup_rollback_of_a_kept_file(hosts, restart):
    # The first rollback had to leave its file, and the second run found it
    # prepared. Once no program has it open, it goes with the lines.
    host = hosts()
    first = host.apply()
    host.shm.grow(4096)
    host.open()
    host.undo(first)
    inode = host.inode()
    txid = host.apply()
    assert (host.inode(), host.facts().size, len(host.calls())) == (inode, 4096, 1)
    plan = host.plan("rollback", txid)
    assert _changes(plan) == [(CONF_ID, "remove"), (DIR_ID, "remove"), (SHM_ID, "ensure")]
    assert plan["notes"] == [IN_USE + " " + DISAPPEARS]
    host.build.remove("/proc/4242")
    if restart:
        host.build.simulate_reboot(host.env.clock())
        assert host.prepared()
    plan = host.plan("rollback", txid)
    assert _changes(plan) == [(CONF_ID, "remove"), (DIR_ID, "remove"), (SHM_ID, "remove")]
    assert plan["notes"] == [GONE]
    assert host.undo(txid) == [GONE, txid + " was rolled back."]
    assert not os.path.exists(host.path(DIR))
    assert os.listdir(host.path("/dev/shm")) == ([] if restart else ["other"])


def test_bluevm_lgsetup_rollback_of_changed_lines(hosts):
    # Only the lines were repaired, and what they said before comes back: for
    # the shared memory file too, as after a restart
    host = hosts(_other_lines)
    txid = host.apply()
    assert (host.read(CONF), host.read(SHM), host.calls()) == (TEXT, MARKER * 100, [])
    plan = host.plan("rollback", txid)
    assert _changes(plan) == [(CONF_ID, "update"), (SHM_ID, "create")]
    assert plan["notes"] == [GONE]
    assert host.undo(txid) == [GONE, txid + " was rolled back."]
    facts = host.facts()
    assert (host.read(CONF), facts.mode, facts.label, facts.size) == (OLDER, 0o640, LABEL, 0)


def test_bluevm_lgsetup_rollback_opened_meanwhile(hosts):
    # A VM that starts after the user said yes counts too
    host = hosts()
    txid = host.apply()
    host.env.faults = Acting("undo:2:after-undo-all", host.open)
    assert host.undo(txid) == [IN_USE + " " + DISAPPEARS, txid + " was rolled back."]
    assert os.path.exists(host.path(SHM))


@pytest.mark.parametrize("prepare", [_older, _qemus_file])
def test_bluevm_lgsetup_rollback_restores_older_file(hosts, prepare):
    # The lines of an earlier version come back, and systemd prepares the
    # shared memory file from them, as it will at the next restart
    host = hosts(prepare)
    host.build.write(CONF, OLDER)
    start = host.tree()
    [_file, _shm] = host.plan()["changes"]
    txid = host.apply()
    assert (host.read(CONF), host.prepared()) == (TEXT, True)
    calls = len(host.calls())
    plan = host.plan("rollback", txid)
    assert _changes(plan) == [(CONF_ID, "update"), (SHM_ID, "create")]
    assert plan["changes"][1]["summary"] == "Make %s again from %s" % (SHM, CONF)
    assert plan["notes"] == [GONE]
    assert host.undo(txid) == [GONE, txid + " was rolled back."]
    assert host.calls()[calls:] == [[TOOL, "--create", CONF]]
    facts = host.facts()
    assert (facts.mode, facts.label, facts.size) == (0o640, LABEL, 0)
    tree = host.tree()
    if prepare is _qemus_file:
        assert start.pop(SHM) != tree.pop(SHM)
    assert tree == start


def test_bluevm_lgsetup_rollback_of_second_run(hosts):
    # The lines are from the first run, so the rollback of the second one
    # leaves a prepared file
    host = hosts()
    start = host.tree()
    first = host.apply()
    _qemus_file(host)
    second = host.apply()
    assert [step["kind"] for step in host.record(second)["steps"]] == ["shared-memory"]
    host.shm.grow(4096)
    assert "later-transaction" in _codes(host.plan("rollback", first, wanted=REFUSED))
    plan = host.plan("rollback", second)
    assert (_changes(plan), plan["notes"]) == ([(SHM_ID, "create")], [GONE])
    host.undo(second)
    assert host.prepared()
    assert host.read(CONF) == TEXT
    # In use, it stays, and the next restart does not take it away for good
    _qemus_file(host)
    second = host.apply()
    host.open()
    assert host.undo(second) == [IN_USE, GONE, second + " was rolled back."]
    host.build.remove("/proc/4242")
    host.undo(first)
    assert host.tree() == start


@pytest.mark.parametrize("how", ["user", "tool", "replaced", "fault"])
def test_bluevm_lgsetup_rollback_cannot_make_it_again(hosts, monkeypatch, how):
    # Then no file is left, QEMU makes one of its own as before, and nothing
    # is left for the user to repair
    host = hosts(_lines_only)
    txid = host.apply()
    if how == "user":
        host.env.nss.names.clear()
        error = "%s:5: Failed to resolve user 'qemu': Unknown user" % CONF
    elif how == "tool":
        host.build.remove(TOOL)
        error = "systemd-tmpfiles is missing"
    elif how == "replaced":
        _after_tmpfiles(monkeypatch, lambda: _swap(host))
        host.env.runner = fakes.FakeRunner(host.env)
        error = SHM + " was changed by another program."
    else:
        host.env.faults = fakes.FaultPlan().at("create", path=SHM)
        error = "create " + SHM
    messages = host.undo(txid)
    assert messages[0] == GONE
    assert messages[1].startswith(
        SHM + " could not be made again; systemd tries it at the next restart too: "
    )
    assert error in messages[1]
    assert messages[2:] == [txid + " was rolled back."]
    assert host.read(CONF) == TEXT
    assert not os.path.lexists(host.path(SHM))


@pytest.mark.parametrize("how", ["unsafe", "directory"])
def test_bluevm_lgsetup_rollback_cannot_replace_it(hosts, how):
    # Nobody can remove what is there. It stays until the next restart, and
    # that is no reason to keep the record open and block every other change.
    host = hosts(_lines_only)
    txid = host.apply()
    inode = host.inode()
    if how == "unsafe":
        os.chmod(host.path("/dev/shm"), 0o777)
        error = "/dev/shm is not safe to use: every user can remove the files of others there."
    else:
        host.env.faults = Acting("create", lambda: host.build.mkdir(SHM))
        error = "Another program made %s at the same moment." % SHM
    assert host.undo(txid) == [
        GONE,
        "%s could not be made again and stays as it is until the next restart: %s" % (SHM, error),
        txid + " was rolled back.",
    ]
    if how == "unsafe":
        assert (host.inode(), host.prepared()) == (inode, True)
    assert host.read(CONF) == TEXT
    host.run(*OTHER)


def test_bluevm_lgsetup_rollback_leaves_half_a_file(hosts, monkeypatch):
    # A new file without its group and its label is no use to anybody, so
    # the user has to hear of it
    host = hosts(_lines_only)
    txid = host.apply()
    with monkeypatch.context() as patch:
        _after_tmpfiles(patch, lambda: os.chmod(host.path("/dev/shm"), 0o777))
        host.env.runner = fakes.FakeRunner(host.env)
        host.env.nss.names.clear()
        result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    assert result["manual_steps"] == [
        "sudo rm -f " + SHM,
        "sudo systemd-tmpfiles --create " + CONF,
        "sudo bluevm-host rollback " + txid,
    ]
    assert host.mode(SHM) == 0o600
    os.chmod(host.path("/dev/shm"), 0o1777)
    host.env.runner, host.env.nss = fakes.FakeRunner(host.env), fakes.FakeNSS()
    host.undo(txid)
    assert host.prepared()


@pytest.mark.parametrize("how", ["mode", "marker", "owner"])
def test_bluevm_lgsetup_rollback_untrusted_lines(hosts, monkeypatch, how):
    # root never lets systemd run lines that somebody else could have written
    host = hosts(_lines_only)
    txid = host.apply()
    calls = len(host.calls())
    if how == "mode":
        os.chmod(host.path(CONF), 0o666)
    elif how == "marker":
        host.build.write(CONF, "f /dev/shm/looking-glass 0666 qemu wheel -\n")
    else:
        monkeypatch.setattr(hostrun, "code_trusted", lambda env, path: path != CONF)
    assert _changes(host.plan("rollback", txid)) == [(SHM_ID, "remove")]
    host.undo(txid)
    assert len(host.calls()) == calls
    assert not os.path.lexists(host.path(SHM))


@pytest.mark.parametrize("mode", [0o664, 0o646])
def test_bluevm_lgsetup_rollback_untrusted_older_lines(hosts, mode):
    # The lines of then come back with their mode, but root does not run them
    host = hosts(_older)
    os.chmod(host.path(CONF), mode)
    txid = host.apply()
    calls = len(host.calls())
    assert _changes(host.plan("rollback", txid)) == [(CONF_ID, "update"), (SHM_ID, "remove")]
    host.undo(txid)
    assert (host.read(CONF), host.mode(CONF)) == (OLDER, mode)
    assert len(host.calls()) == calls
    assert not os.path.lexists(host.path(SHM))


def test_bluevm_lgsetup_rollback_of_a_directory(hosts):
    # Somebody put a directory there since: nothing of blueVM's
    host = hosts()
    txid = host.apply()
    _replace_by_directory(host)
    host.build.write(SHM + "/a file", "text")
    host.open()
    plan = host.plan("rollback", txid)
    assert _changes(plan)[-1] == (SHM_ID, "ensure")
    assert plan["notes"] == [SHM + " is not a regular file. It is left as it is."]
    host.undo(txid)
    assert host.read(SHM + "/a file") == b"text"


def test_bluevm_lgsetup_rollback_of_edited_lines(hosts):
    # There is no command that removes them: the advice names none
    host = hosts()
    txid = host.apply()
    host.build.write(CONF, TEXT + b"# mine\n")
    [(code, message, advice)] = _refusals(host.plan("rollback", txid, wanted=REFUSED))
    assert (code, CONF in message) == ("drift", True)
    assert advice == ("Check the file, then run 'sudo bluevm-host rollback %s --abandon'." % txid)


def test_bluevm_lgsetup_rollback_unreadable(hosts, monkeypatch):
    # "Cannot tell" is not "gone"
    host = hosts()
    start = host.tree()
    txid = host.apply()
    applied = host.tree()
    with monkeypatch.context() as patch:
        _unreadable(host, patch)
        assert _refusals(host.plan("rollback", txid, wanted=REFUSED)) == [UNREADABLE]
        host.run("rollback", txid, "--yes", wanted=REFUSED)
    assert host.tree() == applied
    # After the user said yes, the record stays open
    with monkeypatch.context() as patch:
        host.env.faults = Acting("undo:2:after-undo-all", lambda: _unreadable(host, patch))
        result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    assert UNREADABLE[1] in result["messages"]
    assert result["manual_steps"] == ["sudo bluevm-host rollback " + txid]
    assert host.prepared()
    host.undo(txid)
    assert host.tree() == start


def test_bluevm_lgsetup_rollback_of_a_step_that_did_nothing(hosts, monkeypatch):
    # It was refused, and the lines could not go at once. What became of the
    # file of QEMU since then is nothing that the rollback has to undo.
    host = hosts(_qemus_file)
    real = lgsetup.SharedMemoryStep.snapshot

    def snapshot(step, env, txdir):
        real(step, env, txdir)
        host.build.remove(TOOL)

    with monkeypatch.context() as patch:
        patch.setattr(lgsetup.SharedMemoryStep, "snapshot", snapshot)
        host.env.faults = fakes.FaultPlan().at("undo:1:undo", path=CONF)
        host.fail(INCOMPLETE)
    [txid] = fakes.txid_dirs(host.env.root)
    host.shm.grow(1 << 20)
    facts = host.facts()
    assert host.undo(txid) == [txid + " was rolled back."]
    assert (host.facts(), host.read(CONF)) == (facts, None)


def test_bluevm_lgsetup_rollback_when_the_lines_do_not_go(hosts):
    # Then the file stays with them, prepared
    host = hosts()
    start = host.tree()
    txid = host.apply()
    host.env.faults = fakes.FaultPlan().at("undo:1:undo", path=CONF)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    assert (host.read(CONF), host.prepared()) == (TEXT, True)
    host.undo(txid)
    assert host.tree() == start


def test_bluevm_lgsetup_rollback_incomplete(hosts):
    # Only when the file cannot go is the record left open, with the command
    # that helps
    host = hosts()
    txid = host.apply()
    os.chmod(host.path("/dev/shm"), 0o777)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    text = "/dev/shm is not safe to use: every user can remove the files of others there."
    assert text in result["messages"]
    assert result["manual_steps"] == ["sudo rm -f " + SHM, "sudo bluevm-host rollback " + txid]
    # After a restart the directory is right again
    os.chmod(host.path("/dev/shm"), 0o1777)
    host.undo(txid)
    assert host.tree() == hosts().tree()


##############
# The record #
##############


def test_bluevm_lgsetup_record(hosts):
    host = hosts(_qemus_file)
    txid = host.apply()
    step = host.record(txid)["steps"][-1]
    assert set(step) == set(fakes.STEP_SAMPLES["shared-memory"]) | {"index"}
    ids = {"uid": os.getuid(), "gid": os.getgid(), "ftype": "file", "exists": True}
    assert step["before"] == dict(
        ids, mode=0o644, size=len(MARKER) * 100, label=QEMU_LABEL, links=1, acl=False
    )
    assert step["after"] == dict(ids, mode=0o660, size=0, label=LABEL, links=1, acl=False)
    lines = host.run("history", txid).splitlines()
    start = lines.index("2. shared-memory /dev/shm/looking-glass: applied")
    assert lines[start + 1 : start + 5] == [
        "   Before: file 0644 %s %d B" % (_owner(), len(MARKER) * 100),
        "   After: file 0660 %s 0 B" % _owner(),
        "   SELinux label before: " + QEMU_LABEL,
        "   SELinux label after: " + LABEL,
    ]


def test_bluevm_lgsetup_history_without_labels(hosts):
    # A new file had none before; a file can be without one
    host = hosts()
    out = host.run("history", host.apply())
    assert "SELinux label before" not in out
    assert "SELinux label after: " + LABEL in out
    host = hosts(lambda host: host.shm.put(b"", 0o600, label=None))
    assert "SELinux label before: none" in host.run("history", host.apply())
    # A label comes from whoever made the file
    host = hosts(lambda host: host.shm.put(b"", 0o600, label="evil\x1b[2J:s0"))
    out = host.run("history", host.apply())
    assert "SELinux label before: evil\\x1b[2J:s0" in out
    assert "\x1b" not in out


def test_bluevm_lgsetup_abandon(hosts):
    # What the user needs to finish by hand
    host = hosts(_qemus_file)
    txid = host.apply()
    host.shm.grow(4096)
    [change] = host.plan("rollback", txid, "--abandon")["changes"]
    lines = [line.strip() for line in change["details"]]
    start = lines.index("2. shared-memory /dev/shm/looking-glass: applied")
    assert lines[start + 1 : start + 4] == [
        "Now: file 0660 %s 4096 B %s" % (_owner(), LABEL),
        "Before the change: file 0644 %s %d B %s" % (_owner(), len(MARKER) * 100, QEMU_LABEL),
        "After the change: file 0660 %s 0 B %s" % (_owner(), LABEL),
    ]
    assert lines[-3:] == ["sudo rm -f " + CONF, "sudo rmdir " + DIR, "sudo rm -f " + SHM]
    # With lines that stay, systemd makes the file again
    host = hosts(_lines_only)
    txid = host.apply()
    [change] = host.plan("rollback", txid, "--abandon")["changes"]
    assert [line.strip() for line in change["details"]][-2:] == [
        "sudo rm -f " + SHM,
        "sudo systemd-tmpfiles --create " + CONF,
    ]
    # Nothing to do by hand for a file that a VM uses
    host.open()
    [change] = host.plan("rollback", txid, "--abandon")["changes"]
    assert not [line for line in change["details"] if "sudo" in line]


def _recorded(**fields):
    """The state of a shared memory file in a record, with other values for ``fields``"""
    return dict(fakes.STEP_SAMPLES["shared-memory"]["after"], **fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"before": None},
        {"before": {}},
        {"before": {"exists": 1}},
        {"before": "absent"},
        {"before": _recorded(exists=1)},
        {"before": _recorded(ftype="link")},
        {"before": _recorded(label=7)},
        {"before": _recorded(mode="0660")},
        {"before": _recorded(uid=None)},
        {"before": _recorded(gid=True)},
        {"before": _recorded(acl=None)},
        {"after": _recorded(ftype=None)},
        {"after": _recorded(label=["x"])},
        {"after": _recorded(size=1.5)},
        {"after": _recorded(links="1")},
        {"after": _recorded(acl=0)},
        {"after": {"exists": None}},
        {"status": "applying", "before": None},
        {"status": "snapshotted", "before": None},
        {"status": "unknown"},
    ],
)
def test_bluevm_lgsetup_record_validation(fields):
    # A damaged record never leads the root process
    sample = dict(fakes.STEP_SAMPLES["shared-memory"], index=0, before=_recorded(label=None))
    step = lgsetup.SharedMemoryStep.from_json(sample)
    assert step.to_json() == sample
    with pytest.raises(txn.RecordInvalid):
        lgsetup.SharedMemoryStep.from_json(dict(sample, **fields))


@pytest.mark.parametrize("name", list(fakes.STEP_SAMPLES["shared-memory"]["after"]))
def test_bluevm_lgsetup_record_without_a_field(hosts, name):
    # The commands say that the record is damaged, and do not end in an error
    host = hosts(_qemus_file)
    txid = host.apply()
    good = host.record(txid)
    for field in ("before", "after"):
        record = json.loads(json.dumps(good))
        del record["steps"][-1][field][name]
        host.build.write(txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME, json.dumps(record))
        out = host.run("history", txid)
        assert "State: invalid\n" in out
        assert "Problem: a step does not say what was there before.\n" in out
        plan = host.plan("rollback", txid, wanted=REFUSED)
        assert _codes(plan) == ["record-invalid"]


def test_bluevm_lgsetup_record_of_an_early_end():
    # Before its snapshot a step knows nothing yet
    for status in ("pending", "failed", "undone"):
        data = {"kind": "shared-memory", "status": status, "derived": True, "index": 2}
        step = lgsetup.SharedMemoryStep.from_json(dict(data, before=None, after=None))
        assert (step.before, step.after, step.index) == (None, None, 2)


###########
# Restart #
###########


def test_bluevm_lgsetup_reboot_makes_file_again(hosts):
    host = hosts.reference()
    host.build.simulate_reboot(host.env.clock())
    assert os.listdir(host.path("/dev/shm")) == []
    start = host.tree()
    txid = host.apply()
    host.shm.grow(4096)
    host.build.write("/dev/shm/other", "of another program")
    host.build.simulate_reboot(host.env.clock())
    # Empty again, and as the client needs it: nothing to do
    assert os.listdir(host.path("/dev/shm")) == ["looking-glass"]
    assert host.prepared()
    for each in host.both():
        assert _satisfied(each.plan())
    host.undo(txid)
    assert host.tree() == start
    host.build.simulate_reboot(host.env.clock())
    assert host.tree() == start


def test_bluevm_lgsetup_reboot_after_a_kept_file(hosts):
    # "It disappears at the next restart."
    host = hosts.reference()
    txid = host.apply()
    host.open()
    assert host.undo(txid)[0].endswith(DISAPPEARS)
    host.build.remove("/proc/4242")
    host.build.simulate_reboot(host.env.clock())
    assert os.listdir(host.path("/dev/shm")) == []


###########
# Crashes #
###########


def _copies(host):
    """A make() that gives an env over a copy of this host as it is now"""
    frozen = fakes.freeze(host.env)
    source = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
    os.rename(frozen, source)

    def make():
        path = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
        shutil.copytree(source, path, symlinks=True)
        return fakes.recover(path)

    return make


def _without_bookkeeping(points, txid):
    """
    test_bluevm_txn.py has a crash at every point inside the writes of
    record.json and of the journal; here one after each of them is enough
    """
    paths = (txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME, txn.JOURNAL)
    return [each for each in points if each.path not in paths or each.point == "fsync-dir"]


def _upgraded(host):
    """An older version's lines, and a file that QEMU made"""
    host.build.write(CONF, OLDER)
    _qemus_file(host)


@pytest.mark.parametrize("run", fakes.CrashMatrix.RUNS)
@pytest.mark.parametrize("prepare", [None, _upgraded])
def test_bluevm_lgsetup_crash_at_every_step(hosts, monkeypatch, prepare, run):
    # T-05: a crash at any point of the command, of its restore and of its
    # rollback. What is left always leads back to the start, but for the
    # shared memory file: no undo brings that back (section 6.3).
    if prepare is not None:
        monkeypatch.setattr(fakes, "HOST_TREE_EXCLUDE", (*fakes.HOST_TREE_EXCLUDE, SHM))
    make = _copies(hosts(prepare))
    matrix = fakes.SinglePassMatrix(make, RUN, OTHER)
    points = _without_bookkeeping(matrix.points(run), matrix.txid)
    passed = {(point.point, point.path) for point in points}
    tool = "%s --create %s" % (TOOL, CONF)
    if run == "apply":
        assert {("runner:before", tool), ("runner:after", tool), ("rename", CONF)} <= passed
        assert {(name, SHM) for name in ("open-parent", "unlink", "create")} <= passed
        assert {point.window for point in points} == {"pre-txid", "none", "open", "closed"}
    else:
        index = 2 if prepare is None else 1
        assert {
            ("undo:%d:%s" % (index, name), SHM) for name in ("undo", "after-undo-all")
        } <= passed
        assert ("unlink", SHM) in passed
        assert (("runner:after", tool) in passed) == (prepare is not None)
    assert matrix.check_all(run, points) > 12


@pytest.fixture(name="restarts")
def _restarts(monkeypatch):
    """Lets a small host restart, where only /dev/shm matters"""
    rules = [rule for rule in fakes.REBOOT_RULES if rule.__name__ == "_reboot_shared_memory"]
    assert len(rules) == 1
    monkeypatch.setattr(fakes, "REBOOT_RULES", rules)


@pytest.mark.usefixtures("restarts")
def test_bluevm_lgsetup_crash_after_the_lines(hosts):
    # The computer crashed when only the lines were written. The restart has
    # made the file from them, so it goes with them.
    host = hosts(_qemus_file)
    start = host.tree()
    assert start.pop(SHM)
    host.env.faults = fakes.FaultPlan().at("fsync-dir", path=CONF, crash=True)
    fakes.run_cli(host.env, RUN, expect_crash=True)
    crashed = Host(fakes.recover(host.env.faults.frozen))
    [txid] = fakes.txid_dirs(crashed.env.root)
    assert crashed.record(txid)["steps"][2]["status"] == "pending"
    # Without a restart the step has no part in it
    plan = crashed.plan("rollback", txid)
    assert (_changes(plan)[-1], plan["notes"]) == ((SHM_ID, "ensure"), [])
    assert plan["changes"][-1]["summary"] == "Already undone: " + SHM
    [change] = crashed.plan("rollback", txid, "--abandon")["changes"]
    assert "sudo rm -f " + SHM not in [line.strip() for line in change["details"]]
    crashed.build.simulate_reboot(crashed.env.clock())
    assert crashed.prepared()
    crashed.shm.grow(4096)
    plan = crashed.plan("rollback", txid)
    assert _changes(plan) == [(CONF_ID, "remove"), (DIR_ID, "remove"), (SHM_ID, "remove")]
    [change] = crashed.plan("rollback", txid, "--abandon")["changes"]
    assert "sudo rm -f " + SHM in [line.strip() for line in change["details"]]
    crashed.undo(txid)
    changed = [path for path, value in crashed.tree().items() if start.get(path) != value]
    assert [path for path in changed if path.startswith(("/dev", "/etc", "/usr"))] == []


def _killed(host, argv, point, path):
    """The host that a crash of ``argv`` leaves at ``point`` of ``path``"""
    host.env.faults = fakes.FaultPlan().at(point, path=path, crash=True)
    fakes.run_cli(host.env, argv, expect_crash=True)
    root = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(host.env.root)), "root")
    os.rename(host.env.faults.frozen, root)
    return Host(fakes.recover(root))


def test_bluevm_lgsetup_crash_of_the_rollback_too(hosts):
    # The change ended before it came to the shared memory file, and its
    # rollback while it made that again. What is there now is not the file
    # from before the change, and only root can open it.
    host = _killed(hosts(_other_lines), RUN, "fsync-dir", CONF)
    [txid] = fakes.txid_dirs(host.env.root)
    host = _killed(host, ("rollback", txid, "--yes"), "runner:before", "*systemd-tmpfiles*")
    assert host.mode(SHM) == 0o600
    host.undo(txid)
    assert (host.read(CONF), host.mode(SHM), host.facts().label) == (OLDER, 0o640, LABEL)


@pytest.mark.usefixtures("restarts")
@pytest.mark.parametrize("run", ["apply", "rollback"])
@pytest.mark.parametrize(
    ("prepare", "wanted"),
    [
        (None, {"none"}),
        (_qemus_file, {"none", "earlier"}),
        (_without_lines, {"none", "earlier"}),
        (_upgraded, {"older lines", "earlier"}),
        (_other_lines, {"older lines", "earlier"}),
    ],
)
@pytest.mark.parametrize("restart", [False, True])
def test_bluevm_lgsetup_crash_then_rollback(hosts, prepare, wanted, run, restart):
    # The shared memory file after a crash at any point and the rollback, at
    # once or after the restart that a crash of the computer means. None is
    # left that root made and did not finish, or that has no lines.
    host = hosts(prepare)
    start, earlier = host.tree(), host.facts()
    make, argv = _copies(host), RUN
    txid = host.apply()
    if run == "rollback":
        make, argv = _copies(host), ("rollback", txid, "--yes")
    points = _without_bookkeeping(fakes.run_points(make, argv), txid)
    found = set()
    for point, root in fakes.crash_copies(make, argv, points):
        crashed = Host(fakes.recover(root))
        if restart:
            crashed.build.simulate_reboot(crashed.env.clock())
            lines = crashed.read(CONF)
            assert os.path.exists(crashed.path(SHM)) == (lines is not None), point
            if lines is not None:
                assert crashed.facts().mode == (0o660 if lines == TEXT else 0o640), point
        state = fakes.record_state(root, txid)
        if state in (*txn.OPEN_STATES, "applied"):
            if state == "applied" and fakes.journal_states(crashed.env)[txid] != state:
                # The first one only says that the change is finished (S10-02)
                crashed.run("rollback", txid, "--yes", wanted=hostcli.EXIT_PLAN_CHANGED)
            crashed.run("rollback", txid, "--yes")
        tree = crashed.tree()
        assert tree.get(CONF) == start.get(CONF), point
        assert (DIR in tree) == (DIR in start), point
        if not os.path.exists(crashed.path(SHM)):
            found.add("none")
        elif crashed.read(SHM):
            assert crashed.read(SHM) == MARKER * 100, point
            assert crashed.facts() == earlier, point
            found.add("earlier")
        else:
            assert crashed.facts().mode == 0o640, point
            assert crashed.facts().label == LABEL, point
            found.add("older lines")
        shutil.rmtree(os.path.dirname(root))
    if restart or run == "rollback":
        # /dev/shm is empty after a restart, and the change took it away
        wanted = wanted - {"earlier"}
    assert found == wanted


####################
# The name service #
####################


def test_bluevm_lgsetup_user_by_name(monkeypatch):
    # The lines name the user qemu; its ids are numbers of this computer
    def getpwnam(name):
        if name != "qemu":
            raise KeyError(name)
        return pwd.struct_passwd(("qemu", "x", 107, 108, "", "/", "/sbin/nologin"))

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(hostrun, "_nss_tripwire", lambda: None)
    assert hostrun.SystemNSS.user_by_name("qemu") == (107, 108)
    assert hostrun.SystemNSS.user_by_name("nobody-else") is None
